"""GOO-353: two-account chat reads and export revocation checks.

Matrix: docs/engineering/data-isolation-matrix.md (rows W*, X*). Workspace
access is membership/owner/public based, not organization based, so the
same-organization colleague C is a nonmember until invited.

``xfail(strict=True)`` rows are confirmed leaks owned by the named fix issue.
"""

import functools
import io
import os
import zipfile
from typing import Any

import pytest
from httpx import AsyncClient, Response
from pypdf import PdfReader
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import ChatMessage, Conversation, MessageRole, Thread, Workspace
from tests.integration.two_account.conftest import (
    B_PRIVATE_CHAT_KEYS,
    Clients,
    add_member,
    assert_no_canary,
    canary,
    sid,
    soft_delete,
)

pytestmark = pytest.mark.integration


def chat_routes(key: str) -> list:
    """Every read route that can return ``key``'s workspace chain content."""
    ws, cv, th, msg = (sid(f"{key}-{x}") for x in ("ws", "conv", "thread", "msg"))
    nested = f"/api/v2/workspaces/{ws}/conversations/{cv}"
    return [
        f"/api/v2/workspaces/{ws}",
        f"/api/v2/workspaces/{ws}/conversations",
        f"/api/v2/workspaces/{ws}/threads",
        nested,
        f"{nested}/threads",
        f"{nested}/threads/{th}/messages",
        f"/api/v2/conversations/{cv}",
        f"/api/v2/conversations/{cv}/threads",
        # include_messages=true 500s today for any thread with messages
        # (MissingGreenlet lazy-loading citations in _format_message_response);
        # assert_denied still hits the default form, which denies before that.
        f"/api/v2/threads/{th}?include_messages=false",
        f"/api/v2/threads/{th}/messages",
        f"/api/v2/threads/{th}/messages/{msg}",
        f"/api/v2/threads/{th}/context",
        f"/api/v2/messages/{msg}",
    ]


def agent_history_route(key: str) -> str:
    """Agent history: membership-scoped like the chat reads (owner, member or
    public workspace); a public-only reader gets the activity-only tool trace."""
    return f"/api/v1/agent/threads/{sid(f'{key}-thread')}/messages"


def denied_only_routes(key: str) -> list:
    """Checked only on denial: agent history (its 200 shape is asserted per
    viewer below), plus the thread detail with messages (see note in
    chat_routes)."""
    return [agent_history_route(key), f"/api/v2/threads/{sid(f'{key}-thread')}"]


async def assert_denied(client: AsyncClient, key: str, *leak_keys: str) -> None:
    for route in chat_routes(key) + denied_only_routes(key):
        r = await client.get(route)
        assert r.status_code == 404, route
        assert_no_canary(r.content, *(leak_keys or B_PRIVATE_CHAT_KEYS))
    listing = await client.get("/api/v2/workspaces")
    assert_no_canary(listing.content, f"{key}-ws")


async def assert_allowed(client: AsyncClient, key: str) -> None:
    for route in chat_routes(key):
        r = await client.get(route)
        assert r.status_code == 200, route
    r = await client.get(f"/api/v2/threads/{sid(f'{key}-thread')}/messages")
    assert canary(f"{key}-msg") in r.text


# --- W1-W4: who can read B's chat chain ----------------------------------


async def test_owner_reads_own_private_chain(clients: Clients) -> None:
    await assert_allowed(clients("B"), "b")
    r = await clients("B").get(agent_history_route("b"))
    assert canary("b-msg") in r.text


async def test_cross_org_stranger_is_denied(clients: Clients) -> None:
    await assert_denied(clients("A"), "b")


async def test_same_org_nonmember_is_denied(clients: Clients) -> None:
    """Organization co-location does not grant workspace access."""
    await assert_denied(clients("C"), "b")


async def test_invited_member_reads_chain(
    clients: Clients, test_db: AsyncSession
) -> None:
    await add_member(test_db, "b", "C")
    await assert_allowed(clients("C"), "b")


async def test_public_workspace_is_readable_cross_org(clients: Clients) -> None:
    """Documented: a public workspace is visible to any authenticated user."""
    await assert_allowed(clients("A"), "b-pub")


async def add_tool_trace(test_db: AsyncSession, key: str) -> None:
    """An ASSISTANT turn on ``key``'s thread whose tool trace holds canaries."""
    test_db.add(
        ChatMessage(
            id=sid(f"{key}-tool-msg"),
            thread_id=sid(f"{key}-thread"),
            user_id=sid("user-b"),
            role=MessageRole.ASSISTANT,
            content="tool turn",
            tool_executions=[
                {
                    "tool_name": "search_documents",
                    "status": "completed",
                    "args": {"query": canary(f"{key}-tool-args")},
                    "result": canary(f"{key}-tool-result"),
                    "error": "tool error",
                }
            ],
        )
    )
    await test_db.commit()


def tool_trace(body: dict, key: str) -> dict:
    (msg,) = [m for m in body["messages"] if m["id"] == str(sid(f"{key}-tool-msg"))]
    (entry,) = msg["tool_executions"]
    return entry


async def test_invited_member_reads_agent_history_trusted(
    clients: Clients, test_db: AsyncSession
) -> None:
    """W4: a member gets agent history with the trusted tool-trace projection."""
    await add_member(test_db, "b", "C")
    await add_tool_trace(test_db, "b")
    r = await clients("C").get(agent_history_route("b"))
    assert r.status_code == 200
    assert canary("b-msg") in r.text
    entry = tool_trace(r.json(), "b")
    assert {"args", "result", "error"} <= entry.keys()
    assert isinstance(entry["args"], dict)
    assert entry["result"] == canary("b-tool-result")
    assert entry["error"] == "tool error"


async def test_public_reader_gets_activity_only_agent_history(
    clients: Clients, test_db: AsyncSession
) -> None:
    """W5: a public-only reader gets agent history without args/result/error."""
    await add_tool_trace(test_db, "b-pub")
    r = await clients("A").get(agent_history_route("b-pub"))
    assert r.status_code == 200
    assert canary("b-pub-msg") in r.text
    entry = tool_trace(r.json(), "b-pub")
    assert entry["tool_name"] == "search_documents"
    assert entry["status"] == "completed"
    # The response DTO serializes omitted trace fields as null.
    assert [entry.get(k) for k in ("args", "result", "error")] == [None] * 3
    assert_no_canary(r.content, "b-pub-tool-args", "b-pub-tool-result")


# --- W5: deleted ancestors revoke every descendant ------------------------


@pytest.mark.parametrize(
    "model,key",
    [(Workspace, "b-ws"), (Conversation, "b-conv"), (Thread, "b-thread")],
)
async def test_deleted_ancestor_revokes_member(
    clients: Clients, test_db: AsyncSession, model: Any, key: str
) -> None:
    await add_member(test_db, "b", "C")
    await soft_delete(test_db, model, key)
    c = clients("C")
    for route in (
        f"/api/v2/threads/{sid('b-thread')}",
        f"/api/v2/threads/{sid('b-thread')}/messages/{sid('b-msg')}",
        f"/api/v2/messages/{sid('b-msg')}",
        f"/api/v2/threads/{sid('b-thread')}/context",
    ):
        r = await c.get(route)
        assert r.status_code == 404, route
        assert_no_canary(r.content, "b-msg")


async def test_deleted_ancestor_blocks_owner_export(
    clients: Clients, test_db: AsyncSession
) -> None:
    await soft_delete(test_db, Conversation, "b-conv")
    r = await clients("B").post(
        f"/api/v1/export/thread/{sid('b-thread')}", params={"format": "markdown"}
    )
    assert r.status_code == 404
    assert_no_canary(r.content, "b-msg")


# --- W6 + X*: membership removal revokes reads and exports ----------------

AFTER = "b-after-removal-msg"


async def join_and_start_thread(clients: Clients, test_db: AsyncSession) -> AsyncClient:
    """A joins B's private workspace and starts a thread there."""
    await add_member(test_db, "b", "A")
    test_db.add(
        Thread(
            id=sid("a-in-b-thread"),
            title="A thread inside B's workspace",
            conversation_id=sid("b-conv"),
            created_by_id=sid("user-a"),
            message_count=1,
        )
    )
    await test_db.commit()
    test_db.add(
        ChatMessage(
            id=sid("a-in-b-msg"),
            thread_id=sid("a-in-b-thread"),
            user_id=sid("user-a"),
            role=MessageRole.USER,
            content=canary("a-in-b-msg"),
        )
    )
    await test_db.commit()

    a = clients("A")
    before = await a.get(f"/api/v2/threads/{sid('a-in-b-thread')}/messages")
    assert canary("a-in-b-msg") in before.text  # member access really existed
    return a


async def remove_a_and_append(clients: Clients, test_db: AsyncSession) -> None:
    """B removes A, then appends a B-only message to A's thread."""
    r = await clients("B").delete(
        f"/api/v2/workspaces/{sid('b-ws')}/members/{sid('user-a')}"
    )
    assert r.status_code in (200, 204), r.text

    test_db.add(
        ChatMessage(
            id=sid(AFTER),
            thread_id=sid("a-in-b-thread"),
            user_id=sid("user-b"),
            role=MessageRole.ASSISTANT,
            content=canary(AFTER),
        )
    )
    await test_db.commit()


@pytest.fixture
async def removed_member(clients: Clients, test_db: AsyncSession) -> AsyncClient:
    """A joins B's private workspace, starts a thread, is removed, then B
    appends a B-only message to that thread."""
    a = await join_and_start_thread(clients, test_db)
    await remove_a_and_append(clients, test_db)
    return a


async def test_removed_member_loses_reads(removed_member: AsyncClient) -> None:
    await assert_denied(removed_member, "b")
    th = sid("a-in-b-thread")
    for route in (f"/api/v2/threads/{th}", f"/api/v2/threads/{th}/messages"):
        r = await removed_member.get(route)
        assert_no_canary(r.content, AFTER, "b-msg")


@pytest.mark.parametrize("fmt", ["markdown", "json", "html"])
async def test_creator_can_export_own_thread(clients: Clients, fmt: str) -> None:
    """Positive control: the export path does return content to its owner."""
    r = await clients("B").post(
        f"/api/v1/export/thread/{sid('b-thread')}", params={"format": fmt}
    )
    assert r.status_code == 200
    assert canary("b-msg") in r.text

    assert r.headers["x-export-format"] == fmt
    expected_type = {
        "markdown": "text/markdown",
        "json": "application/json",
        "html": "text/html",
    }[fmt]
    assert r.headers["content-type"].startswith(expected_type)
    if fmt == "json":
        assert isinstance(r.json(), dict)
    elif fmt == "html":
        assert "<html" in r.text.lower()
    else:
        assert r.text.startswith("# ")


EXPORT_FORMATS = ["markdown", "json", "html"]  # pdf: X4 section below


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
async def test_removed_member_single_export(
    removed_member: AsyncClient, fmt: str
) -> None:
    r = await removed_member.post(
        f"/api/v1/export/thread/{sid('a-in-b-thread')}", params={"format": fmt}
    )
    assert_no_canary(r.content, AFTER)
    assert r.status_code == 404


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
async def test_removed_member_stream_export(
    removed_member: AsyncClient, fmt: str
) -> None:
    r = await removed_member.post(
        f"/api/v1/export/thread/{sid('a-in-b-thread')}/stream?format={fmt}"
    )
    assert_no_canary(r.content, AFTER)
    assert r.status_code == 404


async def test_removed_member_preview(removed_member: AsyncClient) -> None:
    r = await removed_member.post(f"/api/v1/export/preview/{sid('a-in-b-thread')}")
    assert r.status_code == 404


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
async def test_removed_member_batch_zip(removed_member: AsyncClient, fmt: str) -> None:
    """Batch packs authorized threads; the revoked one must be absent."""
    r = await removed_member.post(
        "/api/v1/export/batch",
        json={
            "thread_ids": [str(sid("a-in-b-thread")), str(sid("a-thread"))],
            "format": fmt,
            "as_zip": True,
        },
    )
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        body = b"".join(zf.read(n) for n in zf.namelist())
    assert canary("a-msg").encode() in body  # own thread still exported
    assert_no_canary(body, AFTER)


async def test_removed_member_batch_single(removed_member: AsyncClient) -> None:
    r = await removed_member.post(
        "/api/v1/export/batch",
        json={"thread_ids": [str(sid("a-in-b-thread"))], "as_zip": False},
    )
    assert_no_canary(r.content, AFTER)


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
async def test_stranger_export_is_denied(clients: Clients, fmt: str) -> None:
    """Single, stream and batch: B's thread never reaches cross-org A."""
    a, th = clients("A"), str(sid("b-thread"))
    responses = [
        await a.post(f"/api/v1/export/thread/{th}", params={"format": fmt}),
        await a.post(f"/api/v1/export/thread/{th}/stream?format={fmt}"),
        await a.post(
            "/api/v1/export/batch",
            json={"thread_ids": [th, str(sid("a-thread"))], "format": fmt},
        ),
    ]
    assert responses[0].status_code == 404
    assert responses[1].status_code == 404
    with zipfile.ZipFile(io.BytesIO(responses[2].content)) as zf:
        body = b"".join(zf.read(n) for n in zf.namelist())
    for r in responses[:2]:
        assert_no_canary(r.content, *B_PRIVATE_CHAT_KEYS)
    assert_no_canary(body, *B_PRIVATE_CHAT_KEYS)


# --- X4: PDF single-thread export (GOO-400) -------------------------------
#
# Needs WeasyPrint and its native pango libraries. The Integration Tests CI
# job installs both and sets PDF_EXPORT_TEST_REQUIRE_RENDERER=1, so there a
# missing renderer FAILS these tests instead of skipping them. Anywhere else
# they skip with the probe's reason (macOS with Homebrew pango also needs
# DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib). PDF text streams are
# compressed, so content is read back through pypdf, never from raw bytes.
#
# Mutation checks, in ``ExportService._load_thread``
# (backend/src/services/research/export_service.py): dropping the GOO-348
# ``user_can_access_workspace`` re-check fails the member-removal case, and
# dropping the conversation/workspace ``is_deleted`` re-check fails the
# Conversation soft-delete case.

REQUIRE_PDF_RENDERER = "PDF_EXPORT_TEST_REQUIRE_RENDERER"


@functools.lru_cache(maxsize=1)
def pdf_renderer_problem() -> str | None:
    try:
        from weasyprint import HTML

        probe = HTML(string="<p>probe</p>").write_pdf()
    except Exception as exc:  # ImportError, or OSError when pango is missing
        return f"WeasyPrint cannot render a PDF here ({type(exc).__name__})"
    if not isinstance(probe, bytes) or not probe.startswith(b"%PDF-"):
        return "WeasyPrint returned no PDF signature"
    return None


def require_pdf_renderer() -> None:
    problem = pdf_renderer_problem()
    if problem is None:
        return
    if os.getenv(REQUIRE_PDF_RENDERER) == "1":
        pytest.fail(f"{problem}, but {REQUIRE_PDF_RENDERER}=1 requires it")
    pytest.skip(
        f"X4 PDF export not run: {problem}. Needs weasyprint==70.0 plus pango "
        f"(CI: libpango-1.0-0 libpangoft2-1.0-0); {REQUIRE_PDF_RENDERER}=1 "
        "turns this skip into a failure"
    )


async def export_pdf(
    client: AsyncClient, thread_key: str, *, stream: bool = False
) -> Response:
    route = f"/api/v1/export/thread/{sid(thread_key)}" + ("/stream" if stream else "")
    return await client.post(route, params={"format": "pdf"})


def assert_pdf_with(r: Response, *keys: str) -> None:
    assert r.status_code == 200, r.status_code
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.content.startswith(b"%PDF-")
    pages = PdfReader(io.BytesIO(r.content)).pages
    text = "".join(page.extract_text() or "" for page in pages)
    missing = [k for k in keys if canary(k) not in text]
    assert not missing, f"missing from the PDF text: {missing}"


def assert_no_pdf(r: Response, *keys: str) -> None:
    assert r.status_code == 404, r.status_code
    assert not r.content.startswith(b"%PDF")
    assert_no_canary(r.content, *keys)


SINGLE_AND_STREAM = pytest.mark.parametrize(
    "stream", [False, True], ids=["single", "stream"]
)


@SINGLE_AND_STREAM
async def test_pdf_export_owner_gets_pdf(clients: Clients, stream: bool) -> None:
    """Positive control: real PDF bytes that hold the owner's message."""
    require_pdf_renderer()
    r = await export_pdf(clients("B"), "b-thread", stream=stream)
    assert_pdf_with(r, "b-msg")


@SINGLE_AND_STREAM
async def test_pdf_export_stranger_is_denied(clients: Clients, stream: bool) -> None:
    require_pdf_renderer()
    r = await export_pdf(clients("A"), "b-thread", stream=stream)
    assert_no_pdf(r, *B_PRIVATE_CHAT_KEYS)


async def test_pdf_export_revoked_by_member_removal(
    clients: Clients, test_db: AsyncSession
) -> None:
    """A creates a thread in ``b`` as a member and can export it as a PDF.
    After B removes A, neither export route returns a PDF."""
    require_pdf_renderer()
    a = await join_and_start_thread(clients, test_db)
    assert_pdf_with(await export_pdf(a, "a-in-b-thread"), "a-in-b-msg")

    await remove_a_and_append(clients, test_db)
    for stream in (False, True):
        r = await export_pdf(a, "a-in-b-thread", stream=stream)
        assert_no_pdf(r, AFTER, "a-in-b-msg")


@pytest.mark.parametrize(
    "model,key",
    [(Workspace, "b-ws"), (Conversation, "b-conv"), (Thread, "b-thread")],
)
async def test_pdf_export_revoked_by_soft_delete(
    clients: Clients, test_db: AsyncSession, model: Any, key: str
) -> None:
    """The owner's PDF export stops once an ancestor (or the thread) is
    soft-deleted, although no delete cascades to the thread row."""
    require_pdf_renderer()
    b = clients("B")
    assert_pdf_with(await export_pdf(b, "b-thread"), "b-msg")

    await soft_delete(test_db, model, key)
    for stream in (False, True):
        r = await export_pdf(b, "b-thread", stream=stream)
        assert_no_pdf(r, *B_PRIVATE_CHAT_KEYS)
