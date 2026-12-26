"""The CI compose file passes the Supabase build args to the frontend image."""

from pathlib import Path

import yaml  # type: ignore[import-untyped]  # local venvs may lack types-PyYAML

REPO_ROOT = Path(__file__).resolve().parents[4]
CI_COMPOSE = REPO_ROOT / "config" / "docker-compose" / "docker-compose.ci.yml"


def test_ci_compose_frontend_build_passes_supabase_build_args() -> None:
    compose = yaml.safe_load(CI_COMPOSE.read_text(encoding="utf-8"))
    args = compose["services"]["frontend"]["build"]["args"]

    assert args.get("NEXT_PUBLIC_SUPABASE_URL")
    assert args.get("NEXT_PUBLIC_SUPABASE_ANON_KEY")
