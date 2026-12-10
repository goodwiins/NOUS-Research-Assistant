"""Guard the local Prometheus Compose exposure and preserved storage wiring."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "monitoring" / "docker-compose.monitoring.yml"


class PrometheusComposeSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        docker = shutil.which("docker")
        if docker is None:
            raise unittest.SkipTest("Docker Compose is required for config rendering")

        version = subprocess.run(
            [docker, "compose", "version"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
            text=True,
        )
        if version.returncode != 0:
            raise unittest.SkipTest("Docker Compose config rendering is unavailable")

        rendered = subprocess.run(
            [
                docker,
                "compose",
                "--env-file",
                os.devnull,
                "-f",
                str(COMPOSE_FILE),
                "config",
                "--format",
                "json",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
            text=True,
        )
        cls.config: dict[str, Any] = json.loads(rendered.stdout)

    def test_prometheus_admin_api_is_disabled_and_host_port_is_loopback_only(
        self,
    ) -> None:
        prometheus = self.config["services"]["prometheus"]
        command = prometheus["command"]
        self.assertFalse(
            any(
                argument == "--web.enable-admin-api"
                or argument == "--web.enable-admin-api=true"
                for argument in command
            )
        )

        self.assertEqual(len(prometheus["ports"]), 1)
        port = prometheus["ports"][0]
        self.assertEqual(port["host_ip"], "127.0.0.1")
        self.assertEqual(port["target"], 9090)
        self.assertEqual(port["published"], "9090")

    def test_prometheus_storage_network_and_healthcheck_are_preserved(self) -> None:
        prometheus = self.config["services"]["prometheus"]
        grafana = self.config["services"]["grafana"]
        prometheus_data = REPO_ROOT / "monitoring" / "data" / "prometheus"

        self.assertTrue(
            any(
                volume["type"] == "bind"
                and volume["target"] == "/prometheus"
                and Path(volume["source"]) == prometheus_data.resolve()
                for volume in prometheus["volumes"]
            )
        )
        self.assertIn("monitoring", prometheus["networks"])
        self.assertIn("monitoring", grafana["networks"])
        self.assertEqual(
            prometheus["healthcheck"]["test"],
            [
                "CMD",
                "wget",
                "--no-verbose",
                "--tries=1",
                "--spider",
                "http://localhost:9090/-/healthy",
            ],
        )
        self.assertEqual(prometheus["healthcheck"]["interval"], "30s")
        self.assertEqual(prometheus["healthcheck"]["timeout"], "10s")
        self.assertEqual(prometheus["healthcheck"]["retries"], 3)


if __name__ == "__main__":
    unittest.main()
