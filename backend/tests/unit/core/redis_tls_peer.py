"""A single Redis TLS handshake over connected sockets, without a TCP listener."""

import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from redis.connection import Connection


@contextmanager
def redis_tls_peer(cert_path: Path, key_path: Path) -> Iterator[None]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    client, peer = socket.socketpair()

    def handshake() -> None:
        try:
            with context.wrap_socket(peer, server_side=True):
                pass
        except ssl.SSLError:
            # The negative cases abort the handshake on certificate rejection.
            pass

    with client, peer:
        client.settimeout(3)
        peer.settimeout(3)
        server = threading.Thread(target=handshake, daemon=True)
        server.start()
        try:
            # SSLConnection still configures and verifies TLS for the URL's
            # hostname. Hand its base class a connected socket for the dial.
            with patch.object(Connection, "_connect", return_value=client):
                yield
        finally:
            client.close()
            server.join(timeout=4)
            assert not server.is_alive()
