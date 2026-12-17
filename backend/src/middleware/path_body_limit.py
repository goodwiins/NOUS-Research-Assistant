"""Bound selected JSON bodies before FastAPI parses them."""

from collections.abc import Mapping

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.middleware.responses import error_response

MAX_TRIGGER_BATCH_BODY_BYTES = 4 * 1024
MAX_DIRECT_PROCESSING_BODY_BYTES = 8 * 1024
DASHBOARD_WIDGETS_PATH = "/api/v1/analytics/performance/widgets"
MAX_DASHBOARD_WIDGET_BODY_BYTES = 32 * 1024
PROCESSING_BODY_LIMITS: dict[str, int] = {
    "/api/v1/processing/trigger-batch-admission": MAX_TRIGGER_BATCH_BODY_BYTES,
    "/api/v1/processing/trigger-batch-completion": MAX_TRIGGER_BATCH_BODY_BYTES,
    "/api/v1/processing/batch": MAX_DIRECT_PROCESSING_BODY_BYTES,
    "/api/v1/processing/retry": MAX_DIRECT_PROCESSING_BODY_BYTES,
}

# Six enum categories and the two scalar criteria fit well below this cap.
# Bound the actual JSON bytes before FastAPI builds a request model from them.
MAX_RECOMMENDATION_GENERATE_BODY_BYTES = 4 * 1024
RECOMMENDATION_BODY_LIMITS: dict[str, int] = {
    "/api/v1/analytics/recommendations/generate": MAX_RECOMMENDATION_GENERATE_BODY_BYTES,
}


class PathBodyLimitMiddleware:
    """Enforce exact-path byte caps for content-length and streamed requests."""

    def __init__(self, app: ASGIApp, *, limits: Mapping[str, int], detail: str) -> None:
        self.app = app
        self.limits = dict(limits)
        self.detail = detail

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        max_bytes = self.limits.get(scope.get("path", ""))
        if max_bytes is None:
            await self.app(scope, receive, send)
            return

        async def reject() -> None:
            response = error_response(413, self.detail, "request_too_large")
            await response(scope, receive, send)

        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    if int(value) > max_bytes:
                        await reject()
                        return
                except ValueError:
                    pass  # The streamed byte count still enforces the limit.
                break

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > max_bytes:
                await reject()
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break

        body = b"".join(chunks)
        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)
