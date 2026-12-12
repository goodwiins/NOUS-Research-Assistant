"""Bound classify request bytes before FastAPI parses a UUID list."""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.middleware.responses import error_response

MAX_EVIDENCE_CLASSIFY_BODY_BYTES = 4096
_CLASSIFY_PATH = "/api/v1/evidence/classify"


class EvidenceClassifyBodyLimitMiddleware:
    """Read at most one small classify body, including chunked requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") != _CLASSIFY_PATH
        ):
            await self.app(scope, receive, send)
            return

        async def reject() -> None:
            response = error_response(
                413, "Classification request body too large", "request_too_large"
            )
            await response(scope, receive, send)

        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    if int(value) > MAX_EVIDENCE_CLASSIFY_BODY_BYTES:
                        await reject()
                        return
                except ValueError:
                    pass  # Count streamed bytes even if this header is malformed.
                break

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > MAX_EVIDENCE_CLASSIFY_BODY_BYTES:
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
