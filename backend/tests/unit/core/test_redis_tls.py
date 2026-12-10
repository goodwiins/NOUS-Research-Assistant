"""Certificate and hostname verification for all rediss:// consumers."""

from __future__ import annotations

import importlib.util
import os
import socket
import ssl
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from celery import Celery
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from src.core.redis_tls import main, redis_tls_options, verified_redis_url

# The observability package eagerly imports optional OTLP exporters. Loading
# the collector file directly exercises its Redis client without that package.
_metrics_path = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "observability"
    / "celery_queue_metrics.py"
)
_metrics_spec = importlib.util.spec_from_file_location(
    "redis_tls_metrics", _metrics_path
)
assert _metrics_spec and _metrics_spec.loader
_metrics = importlib.util.module_from_spec(_metrics_spec)
_metrics_spec.loader.exec_module(_metrics)
_build_redis_client = _metrics._build_redis_client

pytestmark = pytest.mark.unit


def test_rediss_url_overrides_insecure_query_without_losing_ca() -> None:
    url = (
        "rediss://user:password@redis.example:6379/0?"
        "ssl_cert_reqs=none&ssl_check_hostname=false&"
        "ssl_ca_certs=%2Fetc%2Fredis%2Fca.pem&socket_timeout=5"
    )
    secured = verified_redis_url(url)
    parts = urlsplit(secured)

    assert parts.netloc == "user:password@redis.example:6379"
    assert parse_qs(parts.query) == {
        "ssl_cert_reqs": ["required"],
        "ssl_check_hostname": ["true"],
        "ssl_ca_certs": ["/etc/redis/ca.pem"],
        "socket_timeout": ["5"],
    }
    assert verified_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/0"
    assert redis_tls_options("redis://localhost:6379/0") == {}


def test_celery_broker_and_result_backend_enforce_same_policy() -> None:
    original = (
        "rediss://redis.example:6379/0?" "ssl_cert_reqs=none&ssl_check_hostname=false"
    )
    secured = verified_redis_url(original)
    app = Celery("tls_policy_test", broker=secured, backend=secured)
    app.conf.broker_use_ssl = redis_tls_options(secured)
    app.conf.redis_backend_use_ssl = redis_tls_options(secured)

    broker_ssl = app.connection_for_write().ssl
    backend_params = app.backend.connparams
    assert broker_ssl["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert broker_ssl["ssl_check_hostname"] is True
    assert backend_params["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert backend_params["ssl_check_hostname"] is True


def test_lightweight_probe_execs_celery_with_verified_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "REDIS_URL",
        "rediss://user:secret@redis.example:6379/0?ssl_cert_reqs=none&ssl_check_hostname=false",
    )
    monkeypatch.setattr(sys, "argv", ["redis_tls", "inspect", "ping"])
    captured: list[str] = []
    captured_env: dict[str, str] = {}

    def fake_execvpe(command: str, argv: list[str], env: dict[str, str]) -> None:
        assert command == "celery"
        captured.extend(argv)
        captured_env.update(env)

    monkeypatch.setattr(os, "execvpe", fake_execvpe)
    main()

    assert captured == ["celery", "inspect", "ping"]
    assert "secret" not in " ".join(captured)
    assert captured_env["BROKER_URL"].startswith(
        "rediss://user:secret@redis.example:6379/0?"
    )
    assert parse_qs(urlsplit(captured_env["BROKER_URL"]).query) == {
        "ssl_cert_reqs": ["required"],
        "ssl_check_hostname": ["true"],
    }


@pytest.fixture(scope="module")
def tls_certificate(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path]:
    """Issue a localhost server certificate from a test-only private CA."""
    cert_dir = tmp_path_factory.mktemp("redis-tls")
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Redis CA")])
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    ca_cert = (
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
    server_cert = (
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
    ca_path = cert_dir / "ca.pem"
    cert_path = cert_dir / "server.pem"
    key_path = cert_dir / "server-key.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


@contextmanager
def _one_connection_tls_server(cert_path: Path, key_path: Path) -> Iterator[int]:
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
                # An invalid peer certificate makes the client abort handshake.
                pass

        server = threading.Thread(target=accept_once, daemon=True)
        server.start()
        try:
            yield listener.getsockname()[1]
        finally:
            server.join(timeout=4)
            assert not server.is_alive()


@pytest.mark.parametrize(
    ("hostname", "trust_ca", "should_connect"),
    [
        ("localhost", False, False),
        ("127.0.0.1", True, False),
        ("localhost", True, True),
    ],
)
def test_real_tls_handshake_rejects_untrusted_and_wrong_host(
    tls_certificate: tuple[Path, Path, Path],
    hostname: str,
    trust_ca: bool,
    should_connect: bool,
) -> None:
    ca_path, cert_path, key_path = tls_certificate
    with _one_connection_tls_server(cert_path, key_path) as port:
        url = f"rediss://{hostname}:{port}/0"
        if trust_ca:
            url += f"?ssl_ca_certs={ca_path}"
        client = _build_redis_client(url)
        connection = client.connection_pool.make_connection()
        try:
            if should_connect:
                with connection._connect():
                    pass
            else:
                with pytest.raises(ssl.SSLCertVerificationError):
                    connection._connect()
        finally:
            connection.disconnect()
