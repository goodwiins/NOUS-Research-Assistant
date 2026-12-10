"""The arXiv PDF fetch must not trust links supplied by the Atom feed."""

from pathlib import Path
from typing import Any, AsyncIterator, cast
from unittest.mock import MagicMock

import pytest
from yarl import URL

from src.services.arxiv.arxiv_service import ArXivIngestionService, IngestionError


class _Response:
    def __init__(self, url: str, *, location: str | None = None) -> None:
        self.url = URL(url)
        self.status = 302 if location else 200
        self.headers = {"Location": location} if location else {}
        self.content = self

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def raise_for_status(self) -> None:
        return None

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield b"%PDF-1.4\n"


def _service(tmp_path: Path, responses: list[_Response]) -> Any:
    service = cast(Any, ArXivIngestionService.__new__(ArXivIngestionService))
    service.download_dir = tmp_path
    service.MAX_RETRIES = 1
    service.session = MagicMock()
    service.session.get = MagicMock(side_effect=responses)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "feed_href",
    [
        "http://127.0.0.1/private.pdf",
        "http://10.0.0.1/private.pdf",
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "https://arxiv.org@127.0.0.1/private.pdf",
    ],
)
async def test_feed_href_never_becomes_pdf_destination(
    tmp_path: Path, feed_href: str
) -> None:
    canonical = "https://arxiv.org/pdf/1706.03762v5"
    service = _service(tmp_path, [_Response(canonical)])

    assert await service.download_paper_pdf("1706.03762v5", feed_href) == b"%PDF-1.4\n"
    assert service.session.get.call_args.args[0] == canonical


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "//10.0.0.1/private.pdf",
        "https://arxiv.org@127.0.0.1/private.pdf",
        "https://arxiv.org:8443/pdf/1706.03762v5",
    ],
)
async def test_redirect_to_private_destination_is_rejected(
    tmp_path: Path, location: str
) -> None:
    canonical = "https://arxiv.org/pdf/1706.03762v5"
    service = _service(tmp_path, [_Response(canonical, location=location)])

    with pytest.raises(IngestionError):
        await service.download_paper_pdf("1706.03762v5")
    assert service.session.get.call_count == 1


@pytest.mark.asyncio
async def test_canonical_same_host_redirect_is_accepted(tmp_path: Path) -> None:
    canonical = "https://arxiv.org/pdf/math/0309136v1"
    service = _service(
        tmp_path,
        [
            _Response(canonical, location="/pdf/math/0309136v1.pdf"),
            _Response(canonical + ".pdf"),
        ],
    )

    assert await service.download_paper_pdf("math/0309136v1") == b"%PDF-1.4\n"
    assert service.session.get.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("paper_id", ["1706.03762V5", "math.GT/0309136v1"])
async def test_valid_arxiv_id_forms_are_accepted(tmp_path: Path, paper_id: str) -> None:
    canonical = f"https://arxiv.org/pdf/{paper_id}"
    service = _service(tmp_path, [_Response(canonical)])

    assert await service.download_paper_pdf(paper_id) == b"%PDF-1.4\n"
    assert service.session.get.call_args.args[0] == canonical


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paper_id",
    ["..\\@127.0.0.1", "../metadata", "a" * 100_000, "2401.12345v0"],
)
async def test_invalid_paper_id_is_rejected_before_request(
    tmp_path: Path, paper_id: str
) -> None:
    service = _service(tmp_path, [])
    with pytest.raises(IngestionError):
        await service.download_paper_pdf(paper_id)
    service.session.get.assert_not_called()
