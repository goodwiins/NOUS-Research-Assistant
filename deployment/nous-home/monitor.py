"""Local reporting and bounded Compose repairs. deploy.sh holds the deploy lock."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

STORES = ("postgres", "redis", "neo4j", "minio")
APPS = ("backend", "celery-worker", "celery-beat")
COOLDOWN = 900
CHECK_ERRORS = (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError)


def notify(message: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "[monitor]", message)
    if os.environ.get("NOUS_NOTIFY", "1") == "0":
        return
    try:
        subprocess.run(
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                'display notification (item 1 of argv) with title "NOUS home"',
                "-e",
                "end run",
                message,
            ],
            check=True,
            timeout=3,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        print("[monitor] local notification unavailable")


class Metrics:
    """One atomic Prometheus textfile, also persistent across launchd invocations."""

    def __init__(self, state: Path) -> None:
        self.path = state / "nous_home.prom"
        self.values: dict[str, int] = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                name, value = line.rsplit(" ", 1)
                self.values[name] = int(value)

    def add(self, name: str) -> None:
        self.values[name] = self.values.get(name, 0) + 1

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            "".join(f"{key} {n}\n" for key, n in sorted(self.values.items()))
        )
        tmp.replace(self.path)

    def release(
        self, kind: str, sha: str, rc: str, duration: str, rollback: str = ""
    ) -> None:
        result = "success" if rc == "0" else "failure"
        prefix = f"nous_home_{kind}"
        self.add(f'{prefix}s_total{{result="{result}"}}')
        self.values[f"{prefix}_last_success"] = int(rc == "0")
        self.values[f"{prefix}_last_duration_seconds"] = int(duration)
        self.values[f"{prefix}_last_timestamp_seconds"] = int(time.time())
        message = f"{kind.capitalize()} {sha[:12]} {result}"
        if kind == "rollback" and not sha:
            message += ", commit unknown"
        if rollback:
            self.add(f'nous_home_auto_rollbacks_total{{result="{rollback}"}}')
            message += {
                "restored": ", previous release restored",
                "health_only": ", rollback healthy, commit unknown",
                "failed": ", rollback failed",
            }[rollback]
        notify(message)
        self.save()


def run(command: list[str], *, stdin: str | None = None) -> str:
    # Compose config and errors may contain credentials. Never print either.
    return subprocess.run(
        command,
        input=stdin,
        capture_output=True,
        check=True,
        text=True,
        timeout=35,
    ).stdout


def repair_missing(
    docker: list[str],
    compose: list[str],
    config: dict[str, Any],
    service: str,
    image: str,
    sha: str,
    state: Path,
) -> None:
    spec = config["services"][service]
    # Compose can create volumes belonging to dependencies even with --no-deps.
    # Treat every named store as external on every repair, including app repairs.
    volumes = {
        key: {"name": volume["name"], "external": True}
        for key, volume in config.get("volumes", {}).items()
    }
    overlay = {
        "volumes": volumes,
        "services": {service: {"labels": {"io.goodwiinz.recovered": sha}}},
    }
    if service in STORES:
        key = f"{service}_data"
        name = config["volumes"][key]["name"]
        if not any(
            m.get("source") == key and m["type"] == "volume" for m in spec["volumes"]
        ):
            raise ValueError("unexpected data mount")
        run([*docker, "volume", "inspect", name])
    else:
        # A staged database role change must wait for a coordinated deploy.
        digest = hashlib.sha256(
            Path(os.environ["NOUS_ENV_FILE"]).read_bytes()
        ).hexdigest()
        if (state / "verified_release").read_text().strip() != f"{sha} {digest}":
            raise ValueError("deployment configuration changed")
        if spec["image"] != f"{image}:local":
            raise ValueError("unexpected app image")
        env = run(
            [
                *docker,
                "image",
                "inspect",
                "--format",
                "{{json .Config.Env}}",
                spec["image"],
            ]
        )
        if f"GIT_SHA={sha}" not in json.loads(env):
            raise ValueError("unverified local image")
    run(
        [
            *compose,
            "-f",
            "-",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--no-recreate",
            service,
        ],
        stdin=json.dumps(overlay),
    )


def recover(metrics: Metrics, sha: str, image: str, context: str, *args: str) -> None:
    docker = ["docker", "--context", context]
    compose = [*docker, *args]
    rendered = run([*compose, "config", "--format", "json"])
    if re.search("amazonaws|elasticache|digitalocean", rendered, re.I):
        raise ValueError("retired endpoint")
    config = json.loads(rendered)
    output = run([*compose, "ps", "--all", "--no-trunc", "--format", "json"])
    rows = []
    for line in output.splitlines():
        row = json.loads(line)
        if "com.docker.compose.oneoff=true" not in row.get("Labels", "").lower().split(
            ","
        ):
            rows.append(row)
    values = metrics.values
    for service in (*STORES, *APPS):
        if service not in config["services"]:
            continue
        matches = [row for row in rows if row["Service"] == service]
        if len(matches) > 1:
            raise ValueError("ambiguous service")
        row = matches[0] if matches else None
        label = f'{{service="{service}"}}'
        healthy = "nous_home_service_healthy" + label
        last = "nous_home_repair_last_timestamp_seconds" + label
        if row and row["State"] == "running" and row["Health"] in ("", "healthy"):
            if values.get(healthy) == 0:
                notify(f"{service} healthy again")
            values[healthy] = 1
            continue
        values[healthy] = 0
        # Respect intentional stops and pauses. Docker handles process exits.
        unfinished = (
            row
            and row["State"] == "created"
            and f"io.goodwiinz.recovered={sha}" in row.get("Labels", "").split(",")
        )
        if (
            row
            and not unfinished
            and (row["State"] != "running" or row["Health"] != "unhealthy")
        ):
            continue
        now = int(time.time())
        if now - values.get(last, 0) < COOLDOWN:
            continue
        if (metrics.path.parent / "paused").exists():
            continue
        action = "restart" if row and not unfinished else "recreate"
        values[last] = now
        metrics.save()  # claim the cooldown before issuing a Docker command
        try:
            if row and not unfinished:
                run([*docker, "restart", row["ID"]])
            else:
                repair_missing(
                    docker, compose, config, service, image, sha, metrics.path.parent
                )
        except CHECK_ERRORS:
            result = "failed"
        else:
            result = "requested"
        metrics.add(
            f'nous_home_repairs_total{{service="{service}",action="{action}",result="{result}"}}'
        )
        notify(f"{service} {action} {result}")
    values["nous_home_check_last_timestamp_seconds"] = int(time.time())


def main() -> None:
    state, kind, *args = sys.argv[1:]
    metrics = Metrics(Path(state))
    if kind in ("recover", "unavailable"):
        key = "nous_home_check_last_success"
        try:
            if kind == "unavailable":
                raise ValueError("recovery prerequisites failed")
            recover(metrics, *args)
        except CHECK_ERRORS:
            if metrics.values.get(key) != 0:
                notify("Could not check Compose services")
            metrics.values[key] = 0
            metrics.save()
            raise
        if metrics.values.get(key) == 0:
            notify("Compose checks resumed")
        metrics.values[key] = 1
        metrics.save()
    else:
        metrics.release(kind, *args)


if __name__ == "__main__":
    try:
        main()
    except CHECK_ERRORS:
        sys.exit("[monitor] check or reporting failed")
