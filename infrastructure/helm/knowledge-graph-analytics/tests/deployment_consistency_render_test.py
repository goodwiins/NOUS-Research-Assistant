"""Read-only AWS rollout assertions. Requires Helm and PyYAML."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator

import yaml

CHART = Path(__file__).resolve().parents[1]
OVERLAYS = ("dev", "staging", "production", "aws")


def helm_template(*extra: str, overlay: str = "aws") -> list[str]:
    return [
        "helm",
        "template",
        "nous-dev-aws",
        str(CHART),
        "-f",
        str(CHART / "values.yaml"),
        "-f",
        str(CHART / f"values-{overlay}.yaml"),
        *extra,
    ]


def render(*extra: str, overlay: str = "aws") -> list[dict[str, Any]]:
    output = subprocess.check_output(helm_template(*extra, overlay=overlay), text=True)
    return [doc for doc in yaml.safe_load_all(output) if doc]


def wait_for_postgres(docs: list[dict[str, Any]]) -> dict[str, Any]:
    backend = next(
        d
        for d in docs
        if d["kind"] == "Deployment"
        and d["metadata"]["labels"].get("app.kubernetes.io/component") == "backend"
    )
    init = backend["spec"]["template"]["spec"]["initContainers"]
    return next(c for c in init if c["name"] == "wait-for-postgres")


def pod_specs(
    docs: list[dict[str, Any]],
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    for doc in docs:
        if doc["kind"] in ("Deployment", "Job"):
            yield doc, doc["spec"]["template"]["spec"]
        elif doc["kind"] == "CronJob":
            yield doc, doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]


class DeploymentConsistency(unittest.TestCase):
    def test_migration_completes_before_all_new_consumers(self) -> None:
        application_path = CHART.parents[1] / "argocd/applications/aws-dev.yaml"
        application = yaml.safe_load(application_path.read_text())
        self.assertNotIn(
            "ApplyOutOfSyncOnly=true",
            application["spec"]["syncPolicy"]["syncOptions"],
            "release retries must check the health of an already-applied migration Job",
        )
        docs = render()
        jobs = [
            d
            for d in docs
            if d["kind"] == "Job"
            and d["metadata"]["labels"].get("app.kubernetes.io/component")
            == "migrations"
        ]
        self.assertEqual(len(jobs), 1, "AWS needs one migration writer")
        job = jobs[0]
        wave = int(job["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"])
        self.assertEqual(wave, 1, "secrets and service accounts must sync first")
        self.assertNotIn("argocd.argoproj.io/hook", job["metadata"]["annotations"])
        self.assertNotIn("ttlSecondsAfterFinished", job["spec"])
        self.assertEqual(job["spec"]["backoffLimit"], 2)
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 600)
        migration = job["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(migration["command"], ["alembic", "upgrade", "heads"])
        migration_env = migration.get("env") or []
        self.assertLessEqual(
            {e["name"] for e in migration_env}, {"DATABASE_URL", "SUPABASE_DB_URL"}
        )
        self.assertIn({"name": "SUPABASE_DB_URL", "value": ""}, migration_env)
        consumers = []
        for doc, pod in pod_specs(docs):
            component = doc["metadata"]["labels"].get("app.kubernetes.io/component")
            if component not in (
                "backend",
                "celery-worker",
                "celery-beat",
                "synthetic-traffic",
            ):
                continue
            consumers.append(component)
            self.assertGreater(
                int(doc["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]),
                wave,
            )
            self.assertNotIn(
                "run-migrations", [c["name"] for c in pod.get("initContainers", [])]
            )
            self.assertEqual(pod["containers"][0]["image"], migration["image"])
            self.assertEqual(pod["containers"][0]["envFrom"], migration["envFrom"])
        self.assertCountEqual(
            consumers, ["backend", "celery-worker", "celery-beat", "synthetic-traffic"]
        )

    def test_job_identity_changes_with_image_and_config(self) -> None:
        def migration_job(*extra: str) -> dict[str, Any]:
            return next(d for d in render(*extra) if d["kind"] == "Job")

        def name(*extra: str) -> str:
            return str(migration_job(*extra)["metadata"]["name"])

        aws_env = yaml.safe_load((CHART / "values-aws.yaml").read_text())["backend"][
            "env"
        ]

        def with_env(entry_name: str, value: str) -> dict[str, Any]:
            """Render with one backend.env entry edited.

            ``--set backend.env[N]`` replaces the whole list, so the override is
            the full AWS list in an extra values file.
            """
            env = [dict(e) for e in aws_env]
            matches = [e for e in env if e["name"] == entry_name]
            self.assertEqual(len(matches), 1, entry_name)
            self.assertNotEqual(matches[0]["value"], value)
            matches[0]["value"] = value
            with tempfile.NamedTemporaryFile(
                "w", suffix=".yaml", encoding="utf-8"
            ) as override:
                yaml.safe_dump({"backend": {"env": env}}, override)
                override.flush()
                return migration_job("-f", override.name)

        original = name()
        self.assertEqual(original, name())
        self.assertLessEqual(len(original), 63)
        job = next(d for d in render() if d["kind"] == "Job")
        policy = job["spec"]["template"]["spec"]["containers"][0]["imagePullPolicy"]
        changed_policy = "Always" if policy != "Always" else "IfNotPresent"
        self.assertNotEqual(
            original, name("--set", "backend.image.pullPolicy=" + changed_policy)
        )
        self.assertNotEqual(
            original, name("--set", "backend.image.digest=sha256:" + "a" * 64)
        )
        flag = next(e for e in aws_env if e["name"] == "AGENT_FAST_PATH_ENABLED")
        flipped = with_env(
            "AGENT_FAST_PATH_ENABLED", "false" if flag["value"] == "true" else "true"
        )
        self.assertEqual(original, flipped["metadata"]["name"])
        self.assertEqual(job, flipped, "non-DB flags must not change the Job")
        self.assertNotEqual(
            original,
            with_env("SUPABASE_DB_URL", "postgresql://changed")["metadata"]["name"],
        )

    def test_unique_env_and_synthetic_override_precedence(self) -> None:
        docs = render(
            "--set",
            "syntheticTraffic.env[0].name=ENVIRONMENT",
            "--set",
            "syntheticTraffic.env[0].value=override",
            "--set",
            "syntheticTraffic.env[1].name=PYTHONPATH",
            "--set",
            "syntheticTraffic.env[1].value=/override",
        )
        for doc, pod in pod_specs(docs):
            for container in pod.get("containers", []) + pod.get("initContainers", []):
                names = [e["name"] for e in container.get("env", [])]
                self.assertEqual(
                    len(names),
                    len(set(names)),
                    f"{doc['kind']}/{doc['metadata']['name']}/{container['name']} has duplicate env",
                )
                if container["name"] == "synthetic-traffic":
                    env = {e["name"]: e.get("value") for e in container["env"]}
                    self.assertEqual(env["ENVIRONMENT"], "override")
                    self.assertEqual(env["PYTHONPATH"], "/override")

    def test_platform_operator_ids_come_only_from_the_secret_store(self) -> None:
        """GOO-673: the backend gates host metrics on PLATFORM_OPERATOR_USER_IDS.

        It must be wired from Infisical ``app-secrets`` as an optional key
        (unset, therefore deny-all, until the owner adds real ids there) and
        never carry a literal value: an ``env`` literal, even ``""``, would
        override the ``envFrom`` secret and would publish user ids in git.
        """
        wanted = {"backend", "celery-worker", "celery-beat"}
        seen = set()
        for _doc, pod in pod_specs(render()):
            for container in pod.get("containers", []):
                if container["name"] not in wanted:
                    continue
                entries = [
                    e
                    for e in container.get("env", [])
                    if e["name"] == "PLATFORM_OPERATOR_USER_IDS"
                ]
                self.assertEqual(len(entries), 1, container["name"])
                entry = entries[0]
                self.assertNotIn("value", entry, container["name"])
                self.assertEqual(
                    entry["valueFrom"]["secretKeyRef"],
                    {
                        "name": "app-secrets",
                        "key": "PLATFORM_OPERATOR_USER_IDS",
                        "optional": True,
                    },
                )
                seen.add(container["name"])
        self.assertEqual(seen, wanted)

    def test_backend_image_containers_share_container_security_context(
        self,
    ) -> None:
        """GOO-535: every backend-image container drops privileges like the API.

        Init containers that run the backend image count too. AWS turns the
        legacy ``run-migrations`` init off, so a second render switches it on
        (with the migration Job off, as the two-writer guard demands).
        """
        hardened = {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        }
        wanted = {
            "backend",
            "celery-worker",
            "celery-beat",
            "migrations",
            "synthetic-traffic",
        }
        seen = set()
        init_seen = set()
        renders = (
            (),
            (
                "--set",
                "backend.migrations.enabled=false",
                "--set",
                "backend.initContainers.runMigrations=true",
            ),
        )
        for extra in renders:
            for doc, pod in pod_specs(render(*extra)):
                component = doc["metadata"]["labels"].get("app.kubernetes.io/component")
                if component not in wanted:
                    continue
                backend_image = pod["containers"][0]["image"]
                self.assertEqual(
                    pod["containers"][0].get("securityContext"), hardened, component
                )
                seen.add(component)
                for init in pod.get("initContainers", []):
                    if init["image"] != backend_image:
                        continue
                    self.assertEqual(
                        init.get("securityContext"),
                        hardened,
                        f"{component}/{init['name']}",
                    )
                    init_seen.add(init["name"])
        self.assertEqual(seen, wanted)
        self.assertIn("run-migrations", init_seen)

    def test_worker_readiness_and_beat_liveness_detect_stalls(self) -> None:
        """GOO-535: worker readiness pings its own node; beat liveness watches
        the schedule file instead of a pgrep that PID 1 always satisfies."""
        containers = {
            doc["metadata"]["labels"].get("app.kubernetes.io/component"): pod[
                "containers"
            ][0]
            for doc, pod in pod_specs(render())
            if doc["kind"] == "Deployment"
        }
        worker = containers["celery-worker"]
        readiness = " ".join(worker["readinessProbe"]["exec"]["command"])
        # A hung ping ends before the 45 s probe timeout.
        self.assertTrue(
            worker["readinessProbe"]["exec"]["command"][-1].startswith(
                "timeout 40 celery"
            ),
            readiness,
        )
        self.assertIn("inspect ping -d celery@$HOSTNAME", readiness)
        # Readiness must not import the app (src.tasks loads the whole task
        # graph); it reaches the broker through the container's REDIS_URL.
        self.assertNotIn("src.tasks", readiness)
        self.assertIn('-b "$REDIS_URL"', readiness)
        self.assertIn("--timeout=30", readiness)
        self.assertEqual(
            {
                key: worker["readinessProbe"][key]
                for key in (
                    "initialDelaySeconds",
                    "periodSeconds",
                    "timeoutSeconds",
                    "failureThreshold",
                )
            },
            {
                "initialDelaySeconds": 30,
                "periodSeconds": 60,
                "timeoutSeconds": 45,
                "failureThreshold": 3,
            },
        )
        beat = containers["celery-beat"]
        probe = " ".join(beat["livenessProbe"]["exec"]["command"])
        self.assertNotIn("pgrep", probe)
        self.assertIn("celerybeat-schedule", probe)
        self.assertIn("--schedule=/app/celerybeat-schedule", beat["command"])


class WaitForPostgres(unittest.TestCase):
    """GOO-532: the init container is digest-pinned, has a deadline and sees
    only the database host and port."""

    def test_image_env_and_deadline_per_overlay(self) -> None:
        for overlay in OVERLAYS:
            with self.subTest(overlay=overlay):
                container = wait_for_postgres(render(overlay=overlay))
                self.assertRegex(container["image"], r"@sha256:[a-f0-9]{64}$")
                self.assertNotIn("envFrom", container)
                secret = (
                    "aws-database-credentials"
                    if overlay == "aws"
                    else "database-credentials"
                )
                env = {e["name"]: e for e in container["env"]}
                self.assertEqual(set(env), {"POSTGRES_HOST", "POSTGRES_PORT"})
                for name, entry in env.items():
                    self.assertNotIn("value", entry)
                    ref = entry["valueFrom"]["secretKeyRef"]
                    self.assertEqual(ref["name"], secret)
                    self.assertEqual(ref["key"], name)
                self.assertNotIn(
                    "optional", env["POSTGRES_HOST"]["valueFrom"]["secretKeyRef"]
                )
                self.assertTrue(
                    env["POSTGRES_PORT"]["valueFrom"]["secretKeyRef"]["optional"]
                )
                dumped = yaml.safe_dump(container)
                for leaked in ("POSTGRES_PASSWORD", "POSTGRES_USER", "DATABASE_URL"):
                    self.assertNotIn(leaked, dumped)
                script = container["command"][-1]
                self.assertIn("timeout=300", script)
                self.assertRegex(script, r"\bexit [1-9]")

    def test_rendered_timeout_follows_values(self) -> None:
        container = wait_for_postgres(
            render("--set", "backend.postgresWait.timeoutSeconds=42")
        )
        self.assertIn("timeout=42", container["command"][-1])

    def test_image_without_digest_fails_to_render(self) -> None:
        result = subprocess.run(
            helm_template(
                "--set-string", "backend.postgresWait.image=postgres:15-alpine"
            ),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend.postgresWait.image must be pinned", result.stderr)

    def test_non_positive_timeout_fails_to_render(self) -> None:
        for value in ("0", "-5"):
            with self.subTest(value=value):
                result = subprocess.run(
                    helm_template(
                        "--set", f"backend.postgresWait.timeoutSeconds={value}"
                    ),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "backend.postgresWait.timeoutSeconds must be a positive integer",
                    result.stderr,
                )

    def test_script_gives_up_when_postgres_never_answers(self) -> None:
        container = wait_for_postgres(
            render("--set", "backend.postgresWait.timeoutSeconds=2")
        )
        self.assertEqual(container["command"][:2], ["sh", "-c"])
        script = container["command"][2]
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "pg_isready"
            stub.write_text("#!/bin/sh\nexit 2\n")
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            env = {
                **os.environ,
                "PATH": f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}",
                "POSTGRES_HOST": "db.invalid",
            }
            env.pop("POSTGRES_PORT", None)
            result = subprocess.run(
                ["sh", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(
            re.search(r"db\.invalid:5432 not ready after 2s", result.stderr),
            result.stderr,
        )


if __name__ == "__main__":
    unittest.main()
