"""Run the dashboard against disposable state, a stubbed host and a loopback socket."""

from __future__ import annotations

import json
import runpy
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

DASH = Path(__file__).resolve().parents[3] / "deployment/nous-home/dashboard"
SERVER = runpy.run_path(str(DASH / "server.py"))
snapshot = SERVER["snapshot"]
stamp = "2026-12-23T20:"
T = 1798056000


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(time, "time", lambda: T + 90)
    (tmp_path / "logs").mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "deployed_sha").write_text("a" * 40 + "\n")
    (state / "nous_home.prom").write_text(
        f"nous_home_check_last_timestamp_seconds {T}\nnous_home_check_last_success 1\n"
        'nous_home_service_healthy{service="backend"} 1\n'
        'nous_home_service_healthy{service="redis"} 0\n'
        f'nous_home_repair_last_timestamp_seconds{{service="backend"}} {T}\n'
        'nous_home_repairs_total{service="backend",action="recreate",result="requested"} 2\n'
        'nous_home_repairs_total{service="backend",action="restart",result="failed"} 1\n'
        'nous_home_deploys_total{result="failure"} 1\n'
        f"nous_home_deploy_last_timestamp_seconds {T+5}\n"
        "nous_home_deploy_last_duration_seconds 37\n"
        "nous_home_deploy_last_success 0\n"
    )
    return tmp_path


def log(root: Path, *lines: str) -> None:
    (root / "logs/deployer.log").write_text(
        "".join(
            f"{stamp}{i // 60:02d}:{i % 60:02d}Z [monitor] {line}\n"
            for i, line in enumerate(lines)
        )
    )


def test_show_only_observed_state(root: Path) -> None:
    state = root / "state"
    (state / "last_backup").write_text("20261223T200000Z\n")
    (state / "last_restore_check").write_text(
        "2026-12-23T20:00:00Z offbox 20261222T062443Z failed, cleanup incomplete"
    )
    doc = snapshot(root)
    assert doc["sha"] == "a" * 40 and doc["check"] == "ok"
    assert not doc["history_available"]
    assert doc["backup"]["local"] == T and doc["backup"]["offsite"] is None
    assert doc["backup"]["restore_ok"] is False
    assert doc["deploy"]["ok"] is False and doc["deploy"]["failure"] == 1
    services = {entry["name"]: entry for entry in doc["services"]}
    assert len(services) == 7
    assert services["backend"]["healthy"] is True
    assert services["backend"]["attempts"] == 3
    assert services["backend"]["outcome"] == "unknown"
    assert services["redis"]["healthy"] is False
    assert services["postgres"]["healthy"] is None


def test_log_and_confirmations(root: Path) -> None:
    log(
        root,
        "backend recreate requested",
        "redis restart failed",
        "backend healthy again",
        "Could not check Compose services",
        "Compose checks resumed",
        "Deploy aaaaaaaaaaaa failure, previous release restored",
        "Rollback  success, commit unknown",
    )
    doc = snapshot(root)
    assert doc["history_available"]
    assert doc["services"][0]["outcome"] == "confirmed"
    rollback, deploy, resumed, gap, recovered, failed, repair = doc["events"]
    assert rollback["sha"] is None and rollback["kind"] == "rollback"
    assert deploy["duration"] == 37 and deploy["rollback"] == "restored"
    assert resumed["result"] == "resumed" and gap["result"] == "unavailable"
    assert recovered["kind"] == "recovered"
    assert failed["result"] == "failed" and failed["confirmed_at"] is None
    assert repair["confirmed_at"] == T + 2


@pytest.mark.parametrize(
    "middle",
    [
        "backend restart failed",
        "backend recreate requested",
        "Deploy aaaaaaaaaaaa success",
    ],
)
def test_do_not_credit_an_old_attempt(root: Path, middle: str) -> None:
    log(root, "backend restart requested", middle, "backend healthy again")
    assert snapshot(root)["events"][-1]["confirmed_at"] is None


def test_no_fresh_verdict_when_monitoring_unavailable(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: T + 301)
    assert snapshot(root)["check"] == "stale"
    state = root / "state"
    (state / "nous_home.prom").write_text("nous_home_check_last_success 0\n")
    assert snapshot(root)["check"] == "failed"
    (state / "nous_home.prom").write_text("not metrics")
    assert snapshot(root)["check"] == "unknown"
    (state / "backing-up").touch()
    assert snapshot(root)["check"] == "maintenance"
    (state / "paused").touch()
    assert snapshot(root)["check"] == "paused"


def test_keep_history_bounded_and_drop_non_events(root: Path) -> None:
    log(
        root,
        *(["redis healthy again"] * 90),
        "example-private",
        "Deploy example-private success",
    )
    (root / "state/deployed_sha").write_text("example-private")
    doc = snapshot(root)
    assert len(doc["events"]) == 80
    assert "example-private" not in json.dumps(doc)


def test_loopback_read_only(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(snapshot.__globals__, "sample_host", lambda _: {"cpu": 12})
    with SERVER["Dashboard"](root, 0) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def request(
                path: str, method: str = "GET", **headers: str
            ) -> tuple[int, Any, bytes]:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    conn.request(method, path, headers=headers)
                    resp = conn.getresponse()
                    return resp.status, resp.headers, resp.read()
                finally:
                    conn.close()

            status, headers, body = request("/api/status")
            assert status == 200 and json.loads(body)["host"]["cpu"] == 12
            assert headers["Cache-Control"] == "no-store"
            assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
            assert request("/api/status", Host="example.invalid")[0] == 403
            assert request("/api/status", **{"Sec-Fetch-Site": "cross-site"})[0] == 403
            assert request("/api/status", "POST")[0] == 501
            for path in ("/server.py", "/logs/deployer.log", "/../state/deployed_sha"):
                assert request(path)[0] == 404
            for path in ("/", "/dashboard.js", "/dashboard.css"):
                assert request(path)[0] == 200
        finally:
            server.shutdown()
            thread.join(3)


def test_durations_need_a_matching_start(root: Path) -> None:
    (root / "logs/deployer.log").write_text(
        "2026-12-23T19:58:00Z [deploy] deploying bbbbbbbbbbbb\n"
        "2026-12-23T19:59:00Z [monitor] Deploy cccccccccccc success\n"
        "2026-12-23T19:59:05Z [deploy] deploying bbbbbbbbbbbb\n"
        "2026-12-23T19:59:55Z [monitor] Deploy bbbbbbbbbbbb success\n"
        "2026-12-23T20:00:00Z [deploy] deploying aaaaaaaaaaaa\n"
        "2026-12-23T20:00:05Z [monitor] Deploy aaaaaaaaaaaa failure\n"
    )
    assert [event["duration"] for event in snapshot(root)["events"]] == [37, 50, None]


def test_serve_listener_requires_its_own_host_and_owner(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(snapshot.__globals__, "sample_host", lambda _: {})
    host = "mini.example.ts.net:9443"
    login = "owner@example.org"
    with pytest.raises(ValueError):
        SERVER["Dashboard"](root, 0, serve=(host, ""))
    with SERVER["Dashboard"](root, 0, serve=(host, login)) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path in ["/", "/dashboard.js", "/dashboard.css", "/api/status"]:
                for authority, who, expected in [
                    (host, None, 403),
                    (host, "other@example.org", 403),
                    ("localhost", login, 403),
                    (host, login, 200),
                ]:
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                    headers = {"Host": authority}
                    if who:
                        headers["Tailscale-User-Login"] = who
                    try:
                        conn.request("GET", path, headers=headers)
                        assert conn.getresponse().status == expected
                    finally:
                        conn.close()
        finally:
            server.shutdown()
            thread.join(3)
