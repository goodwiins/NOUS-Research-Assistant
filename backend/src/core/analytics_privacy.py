"""Response policy for organization-wide search analytics."""

import hashlib
import hmac
from typing import Any, Dict, List

from src.core.config import settings
from src.core.dependencies import is_platform_operator
from src.models.user import User, UserRole

REDACTED_QUALITY_ALERT_MESSAGE = "Quality threshold violation"


def caller_bound_session_id(organization_id: str, user_id: str, token: str) -> str:
    """Map an untrusted public token into a stable, caller-owned namespace."""
    material = "\0".join(
        ("behavior-session:v1", str(organization_id), str(user_id), token)
    ).encode("utf-8")
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"), material, hashlib.sha256
    ).hexdigest()


def can_read_raw_search_queries(user: User) -> bool:
    """Only analytics roles and allowlisted operators may read coworkers' query text."""
    return user.role in {
        UserRole.ANALYST,
        UserRole.CONTENT_MANAGER,
        UserRole.ADMIN,
    } or is_platform_operator(user)


def scope_quality_alerts(
    user: User, alerts: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Hide alert messages, which embed query text, without changing cached rows."""
    if can_read_raw_search_queries(user):
        return alerts
    return [
        (
            {**alert, "message": REDACTED_QUALITY_ALERT_MESSAGE}
            if "message" in alert
            else alert.copy()
        )
        for alert in alerts
    ]
