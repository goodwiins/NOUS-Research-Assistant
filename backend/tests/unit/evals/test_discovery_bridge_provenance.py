"""Raw HTTP cannot become real MCP traffic by choosing Node's User-Agent."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
SERVER = ROOT / "evals/harness-mcp-discovery-v1/environment/mock_nous/server.py"


def test_gateway_attests_only_its_private_bridge_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "discovery_provenance_gateway", SERVER
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    token = tmp_path / "private-token"
    token.write_text("synthetic-private-bridge-token-" + "X" * 48)
    monkeypatch.setattr(module, "TOKEN_FILE", token)

    # Exercise the actual HTTP handler and parser over connected sockets.
    # Each request has its own connection, without a listening port.
    def get(path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        client, peer = socket.socketpair()
        with (
            client,
            peer,
            HTTPServer(
                ("127.0.0.1", 0), module.Handler, bind_and_activate=False
            ) as server,
            ThreadPoolExecutor(max_workers=1) as worker,
        ):
            client.settimeout(5)
            peer.settimeout(5)
            handled = worker.submit(server.finish_request, peer, ("127.0.0.1", 0))
            connection = HTTPConnection("localhost")
            connection.sock = client
            try:
                connection.request(
                    "GET", path, headers={**headers, "Connection": "close"}
                )
                with connection.getresponse() as response:
                    result = response.status, response.read()
            finally:
                connection.close()
            handled.result(timeout=5)
            return result

    for bearer, expected in [("agent-chosen", 401), (token.read_text(), 200)]:
        status, _ = get(
            "/api/v1/integrations/tools",
            {
                "Authorization": "Bearer " + bearer,
                "X-NOUS-Integration-Grant": "nous_ig_" + "A" * 43,
                "User-Agent": "node",
            },
        )
        assert status == expected
    status, body = get("/events", {})
    assert status == 200
    events = json.loads(body)
    assert [event["bridge_authenticated"] for event in events] == [False, True]
    assert all(event["user_agent"] == "node" for event in events)
    assert token.read_text() not in json.dumps(events)
