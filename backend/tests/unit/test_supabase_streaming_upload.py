"""The pinned Storage3/HTTPX path must stream uploads without a full read."""

import io
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Iterable, cast

import httpx
import pytest
from storage3 import SyncStorageClient

from src.core.supabase_client import StorageHelper

pytestmark = pytest.mark.unit


class _BoundedReader(io.BufferedReader):
    def __init__(self, path: Path):
        super().__init__(io.FileIO(path, "rb"))
        self.read_sizes: list[int] = []

    def read(self, size: int | None = -1) -> bytes:
        assert size is not None and 0 < size <= 64 * 1024
        self.read_sizes.append(size)
        return super().read(size)


class _OtherReader(io.BytesIO):
    def __init__(self, size: int):
        super().__init__(b"Z" * size)
        self.read_sizes: list[int] = []

    def read(self, size: int | None = -1) -> bytes:
        assert size is not None and 0 < size <= 1024 * 1024
        self.read_sizes.append(size)
        return super().read(size)


def _storage_helper(observed: list[tuple[str, int]]) -> StorageHelper:
    lock = Lock()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["content-type"].startswith("multipart/form-data")
        total = 0
        payload_bytes = 0
        for chunk in cast(Iterable[bytes], request.stream):
            total += len(chunk)
            payload_bytes += chunk.count(b"Z")
        assert total > payload_bytes
        with lock:
            observed.append((request.url.path, payload_bytes))
        return httpx.Response(200, json={"Key": request.url.path})

    transport = httpx.MockTransport(handle)
    client = httpx.Client(transport=transport)
    storage = SyncStorageClient(
        "https://storage.example/", headers={}, http_client=client
    )
    return StorageHelper(client=SimpleNamespace(storage=storage))  # type: ignore[arg-type]


def test_concurrent_supabase_uploads_stream_through_pinned_sdk(tmp_path: Path) -> None:
    path = tmp_path / "large.bin"
    with path.open("wb") as output:
        for _ in range(8):
            output.write(b"Z" * 1024 * 1024)

    observed: list[tuple[str, int]] = []
    helper = _storage_helper(observed)

    def upload(index: int) -> tuple[str, list[int]]:
        key = f"org-{index}/document.bin"
        # The caller owns the reader; Storage3 may leave it open on Linux.
        with _BoundedReader(path) as reader:
            result = helper.upload_fileobj(
                reader, "documents", key, "application/octet-stream"
            )
            read_sizes = list(reader.read_sizes)
        assert reader.closed
        return result, read_sizes

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(upload, range(4)))

    assert [result for result, _ in results] == [
        f"documents/org-{i}/document.bin" for i in range(4)
    ]
    assert all(read_sizes for _, read_sizes in results)
    assert len(observed) == 4
    assert all(payload_bytes == path.stat().st_size for _, payload_bytes in observed)


def test_nonbuffered_supabase_reader_uses_bounded_disk_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    observed: list[tuple[str, int]] = []
    helper = _storage_helper(observed)
    reader = _OtherReader(3 * 1024 * 1024)

    assert (
        helper.upload_fileobj(
            reader, "documents", "org/document.bin", "application/octet-stream"
        )
        == "documents/org/document.bin"
    )

    assert reader.read_sizes and max(reader.read_sizes) == 1024 * 1024
    assert observed[0][1] == 3 * 1024 * 1024
    assert not list(tmp_path.glob("supabase_upload_*"))
