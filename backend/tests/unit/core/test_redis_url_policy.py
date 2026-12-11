"""Peer verification for shared and caller-supplied Redis TLS URLs."""

import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import pytest
import redis
import redis.asyncio as aioredis
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from src.core.config import Settings
from src.core.redis_url_policy import verified_rediss_url

pytestmark = pytest.mark.unit


def _settings_redis_url(raw: str) -> str:
    """Isolate the Redis policy check from the runner's database settings."""
    return cast(
        str,
        Settings.model_validate(
            {
                "ENVIRONMENT": "test",
                "DATABASE_URL": "postgresql://test:test@localhost:5432/test",
                "SUPABASE_DB_URL": "",
                "REDIS_URL": raw,
            }
        ).REDIS_URL,
    )


def test_settings_and_caller_urls_remove_insecure_overrides() -> None:
    original = (
        "rediss://user:secret@localhost:6379/0?ssl_cert_reqs=none&"
        "ssl_check_hostname=false&ssl_ca_certs=%2Fetc%2Fredis%2Fca.pem&socket_timeout=3"
    )
    expected = {
        "ssl_cert_reqs": ["required"],
        "ssl_check_hostname": ["true"],
        "ssl_ca_certs": ["/etc/redis/ca.pem"],
        "socket_timeout": ["3"],
    }
    for url in (
        verified_rediss_url(original),
        _settings_redis_url(original),
    ):
        assert urlsplit(url).netloc == "user:secret@localhost:6379"
        assert parse_qs(urlsplit(url).query) == expected
        assert verified_rediss_url(url) == url
        for client in (redis.from_url(url), aioredis.from_url(url)):
            pool = getattr(client, "connection_pool")
            assert pool.connection_kwargs["ssl_cert_reqs"] == "required"
            assert pool.connection_kwargs["ssl_check_hostname"] is True

    assert verified_rediss_url("redis://localhost:6379/0?ssl_cert_reqs=none") == (
        "redis://localhost:6379/0?ssl_cert_reqs=none"
    )


@pytest.fixture(scope="module")
def tls_certificates(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path]:
    root = tmp_path_factory.mktemp("redis-peer")
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Redis test CA")])
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path, cert_path, key_path = (
        root / "ca.pem",
        root / "server.pem",
        root / "key.pem",
    )
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@contextmanager
def _tls_server(cert_path: Path, key_path: Path) -> Iterator[int]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)

        def accept_once() -> None:
            try:
                with listener.accept()[0] as client:
                    with context.wrap_socket(client, server_side=True):
                        pass
            except (OSError, ssl.SSLError):
                pass

        thread = threading.Thread(target=accept_once, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            thread.join(timeout=4)
            assert not thread.is_alive()


@pytest.mark.parametrize(
    ("host", "trust_ca", "should_connect"),
    [
        ("localhost", False, False),
        ("127.0.0.1", True, False),
        ("localhost", True, True),
    ],
)
def test_shared_url_enforces_real_certificate_and_hostname_checks(
    tls_certificates: tuple[Path, Path, Path],
    host: str,
    trust_ca: bool,
    should_connect: bool,
) -> None:
    ca_path, cert_path, key_path = tls_certificates
    with _tls_server(cert_path, key_path) as port:
        raw = f"rediss://{host}:{port}/0?ssl_cert_reqs=none&ssl_check_hostname=false"
        if trust_ca:
            raw += f"&ssl_ca_certs={ca_path}"
        url = _settings_redis_url(raw)
        connection = redis.from_url(url).connection_pool.make_connection()
        try:
            if should_connect:
                with connection._connect():
                    pass
            else:
                with pytest.raises(ssl.SSLCertVerificationError):
                    connection._connect()
        finally:
            connection.disconnect()
