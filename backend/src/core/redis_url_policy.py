"""Normalize Redis TLS URLs before redis-py parses query options."""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def verified_rediss_url(redis_url: str) -> str:
    """Require certificate and hostname verification for a TLS Redis URL.

    redis-py defaults to certificate verification without hostname checking.
    URL query options override keyword arguments, so remove conflicting values
    before adding the required peer policy. Local ``redis://`` URLs are left as
    configured for the chart-managed in-cluster Redis service.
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
