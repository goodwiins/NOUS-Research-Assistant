"""Read-only view of local NOUS telemetry. No Docker access or deployer imports."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SERVICES = (
    "backend",
    "celery-worker",
    "celery-beat",
    "postgres",
    "redis",
    "neo4j",
    "minio",
)
STATIC = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
}
ROLLBACK = {
    "previous release restored": "restored",
    "rollback healthy, commit unknown": "health_only",
    "rollback failed": "failed",
}
CHECKS = {
    "Could not check Compose services": "unavailable",
    "Compose checks resumed": "resumed",
}
STALE = 300
Record = dict[str, Any]


def read(path: Path, limit: int = 256) -> str:
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        return data.decode("ascii").strip() if len(data) <= limit else ""
    except (OSError, UnicodeError):
        return ""


def timestamp(value: str) -> int | None:
    try:
        fmt = "%Y%m%dT%H%M%SZ" if len(value) == 16 else "%Y-%m-%dT%H:%M:%SZ"
        return int(
            datetime.strptime(value, fmt).replace(tzinfo=timezone.utc).timestamp()
        )
    except (ValueError, OverflowError):
        return None


def backups(state: Path) -> Record:
    restore = read(state / "last_restore_check").split(maxsplit=3)
    at = timestamp(restore[0]) if len(restore) == 4 else None
    return {
        "local": timestamp(read(state / "last_backup")),
        "incomplete": timestamp(read(state / "last_incomplete_backup")),
        "offsite": timestamp(read(state / "last_offbox_backup")),
        "restore_at": at,
        "restore_ok": restore[3] == "passed" if at is not None else None,
    }


def metrics(state: Path) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in read(state / "nous_home.prom", 65536).splitlines():
        key, _, value = line.rpartition(" ")
        if (
            not key.startswith("nous_home_")
            or not re.fullmatch(r"[0-9]{1,15}", value)
            or key in result
        ):
            return {}
        result[key] = int(value)
    return result


def check_status(state: Path, ok: int | None, checked: int | None, now: int) -> str:
    if (state / "paused").exists():
        return "paused"
    if any(
        (state / name).exists()
        for name in ("installing", "backing-up", "backup-stopped-neo4j")
    ):
        return "maintenance"
    if ok == 0:
        return "failed"
    if ok != 1 or not checked or checked > now:
        return "unknown"
    return "stale" if now - checked > STALE else "ok"


def parse_event(line: str) -> Record | None:
    # Only reconstruct monitor.py's known messages. Never return raw log lines.
    stamp, sep, message = line.partition(" [monitor] ")
    if not sep or len(line) > 180:
        return None
    at = timestamp(stamp)
    if at is None:
        return None
    event: Record = dict(
        at=at, service=None, sha=None, duration=None, confirmed_at=None, rollback=None
    )
    if message in CHECKS:
        return dict(event, kind="check", result=CHECKS[message])
    if match := re.fullmatch(
        r"(Deploy|Rollback) ([0-9a-f]{12}|) (success|failure)(?:, (.+))?", message
    ):
        kind, sha, result, suffix = match.groups()
        if not sha and (kind != "Rollback" or suffix != "commit unknown"):
            return None
        event.update(sha=sha or None, rollback=ROLLBACK.get(suffix))
        return dict(event, kind=kind.lower(), result=result)
    name, _, action = message.partition(" ")
    if name not in SERVICES:
        return None
    if action == "healthy again":
        return dict(event, service=name, kind="recovered", result="confirmed")
    if match := re.fullmatch(r"(restart|recreate) (requested|failed)", action):
        return dict(event, service=name, kind=match[1], result=match[2])
    return None


def history(path: Path, deploy: Record) -> tuple[list[Record], bool]:
    # Bounded even when a build emits megabytes. Discard a cut first line.
    try:
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, 2) - 2**21)
            stream.seek(offset)
            if offset:
                stream.readline(2**21)
            lines = stream.read(2**21).decode("utf-8", "replace").splitlines()
    except OSError:
        return [], False
    events: list[Record] = []
    confirmations: dict[str, int] = {}
    # The textfile holds only the newest duration. Match earlier attempts
    # with their start records, never across another deployment.
    finish: Record | None = None
    for line in reversed(lines):
        if finish and " [deploy] deploying " in line:
            stamp, _, sha = line.partition(" [deploy] deploying ")
            start = timestamp(stamp)
            if start and sha == finish["sha"] and start <= finish["at"]:
                finish["duration"] = finish["at"] - start
            finish = None
        if "[monitor]" not in line:
            continue
        event = parse_event(line)
        if not event:
            continue
        kind, name = event["kind"], event["service"]
        if kind == "recovered":
            confirmations[name] = event["at"]
        elif kind in ("restart", "recreate"):
            confirmed = confirmations.pop(name, None)
            if (
                confirmed
                and confirmed >= event["at"]
                and event["result"] == "requested"
            ):
                event["confirmed_at"] = confirmed
        elif kind in ("deploy", "rollback"):
            finish = event if kind == "deploy" else None
            # A new release may have replaced a broken app.
            for app in SERVICES[:3]:
                confirmations.pop(app, None)
            if kind == "deploy" and event["at"] == deploy["last_at"]:
                event["duration"] = deploy["duration"]
                if event["duration"] is not None:
                    finish = None
        events.append(event)
        if len(events) == 80:
            break
    return events, True


def service(name: str, values: dict[str, int], events: list[Record]) -> Record:
    label = f'{{service="{name}"}}'
    last = values.get("nous_home_repair_last_timestamp_seconds" + label)
    total = sum(
        values.get(
            f'nous_home_repairs_total{{service="{name}",action="{action}",result="{result}"}}',
            0,
        )
        for action in ("restart", "recreate")
        for result in ("requested", "failed")
    )
    outcome = "unknown" if last or total else None
    for event in events:
        if event["service"] == name and event["kind"] in ("restart", "recreate"):
            if not last or event["at"] >= last:
                outcome = "confirmed" if event["confirmed_at"] else event["result"]
            break
    return dict(
        name=name,
        healthy={0: False, 1: True}.get(
            values.get("nous_home_service_healthy" + label, -1)
        ),
        attempts=total if values else None,
        last_attempt=last,
        outcome=outcome,
    )


def snapshot(root: Path) -> Record:
    state = root / "state"
    values = metrics(state)
    now = int(time.time())
    checked = values.get("nous_home_check_last_timestamp_seconds")
    sha = read(state / "deployed_sha")
    deploy = dict(
        success=values.get(
            'nous_home_deploys_total{result="success"}', 0 if values else None
        ),
        failure=values.get(
            'nous_home_deploys_total{result="failure"}', 0 if values else None
        ),
        last_at=values.get("nous_home_deploy_last_timestamp_seconds"),
        duration=values.get("nous_home_deploy_last_duration_seconds"),
        ok={0: False, 1: True}.get(values.get("nous_home_deploy_last_success", -1)),
    )
    events, available = history(root / "logs/deployer.log", deploy)
    return dict(
        now=now,
        checked_at=checked,
        check=check_status(
            state, values.get("nous_home_check_last_success"), checked, now
        ),
        sha=sha if re.fullmatch("[0-9a-f]{40}", sha) else None,
        services=[service(name, values, events) for name in SERVICES],
        deploy=deploy,
        events=events,
        history_available=available,
        backup=backups(state),
    )


def sample_host(root: Path) -> Record:
    host: Record = dict(
        cpu=None, memory_total=None, memory_used=None, disk_total=None, disk_used=None
    )
    try:
        disk = shutil.disk_usage(root)
        host.update(disk_total=disk.total, disk_used=disk.total - disk.free)
        total = int(
            subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "hw.memsize"],
                timeout=2,
                stderr=subprocess.DEVNULL,
            )
        )
        # Discard top's first CPU reading. Request aggregate totals only.
        data = subprocess.check_output(
            ["/usr/bin/top", "-l", "2", "-n", "0", "-s", "1"],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C"},
        )
        idle = re.findall(r"([\d.]+)% idle", data)
        unused = re.findall(r"([\d.]+)([KMGT]) unused", data)
        if len(idle) == 2:
            host["cpu"] = round(100 - float(idle[-1]), 1)
        if unused:
            quantity, unit = unused[-1]
            free = int(float(quantity) * 1024 ** ("KMGT".index(unit) + 1))
            host.update(memory_total=total, memory_used=total - free)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return host


class Dashboard(ThreadingHTTPServer):
    def __init__(self, root: Path, port: int, *, serve: tuple[str, str] | None = None):
        if serve is not None and not all(serve):
            raise ValueError("Both Serve host and owner are required")
        self.serve = serve
        self.root = root
        self.sampling = threading.Lock()
        self.updated = float("-inf")
        self.host: Record = {}
        super().__init__(("127.0.0.1", port), Handler)

    def status(self) -> bytes:
        with self.sampling:
            if time.monotonic() - self.updated > 25:
                self.host = sample_host(self.root)
                self.updated = time.monotonic()
        return json.dumps(dict(snapshot(self.root), host=self.host)).encode()


class Handler(BaseHTTPRequestHandler):
    server: Dashboard
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        pass  # Never persist request paths, headers or query strings.

    def do_GET(self) -> None:
        port = self.server.server_port
        hosts = self.headers.get_all("Host")
        if self.server.serve is None:
            allowed = hosts in ([f"127.0.0.1:{port}"], [f"localhost:{port}"])
        else:
            # Dedicated loopback listener behind Tailscale Serve. It strips
            # client identity headers and supplies the authenticated login.
            host, owner = self.server.serve
            allowed = hosts == [host] and self.headers.get_all(
                "Tailscale-User-Login"
            ) == [owner]
        if not allowed:
            self.send_error(403)
            return
        if self.path != "/" and self.headers.get("Sec-Fetch-Site") not in (
            None,
            "same-origin",
            "none",
        ):
            self.send_error(403)
            return
        if self.path == "/api/status":
            body = self.server.status()
            mime = "application/json"
        elif self.path in STATIC:
            file, mime = STATIC[self.path]
            body = Path(__file__).with_name(file).read_bytes()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "nous")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--serve-config",
        type=Path,
        help="Private JSON file specifying the HTTPS host and Tailscale login",
    )
    args = parser.parse_args()
    serve = None
    if args.serve_config is not None:
        config = json.loads(args.serve_config.read_text())
        serve = (config["host"], config["login"])
    with Dashboard(args.root, args.port, serve=serve) as server:
        server.serve_forever()
