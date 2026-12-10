"""Shared TLS policy for Redis connections used by Celery and queue metrics."""

from __future__ import annotations

import os
import ssl
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def verified_redis_url(redis_url: str) -> str:
    """Require peer and hostname verification for every ``rediss://`` URL.

    Redis URL query options override Celery's SSL dictionaries and redis-py's
    keyword arguments, so a URL carrying ``ssl_cert_reqs=none`` must be
    normalized before either client sees it. Other options, including an
    optional ``ssl_ca_certs`` path, are preserved.
    """
    parts = urlsplit(redis_url)
    if parts.scheme.lower() != "rediss":
        return redis_url

    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in {"ssl_cert_reqs", "ssl_check_hostname"}
    ]
    query.extend((("ssl_cert_reqs", "required"), ("ssl_check_hostname", "true")))
    return urlunsplit(parts._replace(query=urlencode(query)))


def redis_tls_options(redis_url: str) -> dict[str, ssl.VerifyMode | bool]:
    """Explicit TLS options for Celery and redis-py clients."""
    if urlsplit(redis_url).scheme.lower() != "rediss":
        return {}
    return {"ssl_cert_reqs": ssl.CERT_REQUIRED, "ssl_check_hostname": True}


def main() -> None:
    """Run the lightweight Celery readiness probe with the same TLS policy."""
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        raise SystemExit("REDIS_URL is required for the Celery readiness probe")
    # Celery's --broker option also accepts BROKER_URL from the environment.
    # Keep credentials out of the child process command line.
    os.execvpe(
        "celery",
        ["celery", *sys.argv[1:]],
        {**os.environ, "BROKER_URL": verified_redis_url(redis_url)},
    )


if __name__ == "__main__":  # pragma: no cover - exercised by the Helm probe
    main()
