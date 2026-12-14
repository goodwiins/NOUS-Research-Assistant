"""S3 client selection preserves Spaces while supporting EKS IAM credentials."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.core import s3_client
from src.models.document import DocumentType
from src.services.documents.storage_utils import local_file_for_document
from src.services.documents.text_ingestion_budget import (
    MAX_TEXT_INGESTION_BYTES,
    TextIngestionLimitExceeded,
)

pytestmark = pytest.mark.unit


class _TrackingBody:
    def __init__(self, data: bytes, *, fail_after_first_read: bool = False) -> None:
        self._source = BytesIO(data)
        self.fail_after_first_read = fail_after_first_read
        self.read_sizes: list[int] = []
        self.closed = False

    def read(self, size: int) -> bytes:
        if self.fail_after_first_read and self.read_sizes:
            raise OSError("stream interrupted")
        self.read_sizes.append(size)
        return self._source.read(size)

    def close(self) -> None:
        self.closed = True
        self._source.close()


def _download_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: _TrackingBody
) -> s3_client.S3StorageHelper:
    monkeypatch.setattr(s3_client.settings, "S3_STORAGE_TEMP_DIR", str(tmp_path))
    client = MagicMock()
    client.get_object.return_value = {"Body": body}
    return s3_client.S3StorageHelper(client=client)


def test_explicit_keys_required_only_for_custom_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(s3_client.settings, "S3_ENDPOINT_URL", None)
    monkeypatch.setattr(s3_client.settings, "S3_ACCESS_KEY", None)
    monkeypatch.setattr(s3_client.settings, "S3_SECRET_KEY", None)
    assert s3_client.missing_s3_credentials() == []

    monkeypatch.setattr(s3_client.settings, "S3_ENDPOINT_URL", "https://spaces.example")
    assert s3_client.missing_s3_credentials() == ["S3_ACCESS_KEY", "S3_SECRET_KEY"]


def test_aws_s3_uses_iam_and_omits_acls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(s3_client, "_s3_client", None)
    monkeypatch.setattr(s3_client.settings, "S3_ENDPOINT_URL", None)
    monkeypatch.setattr(s3_client.settings, "S3_ACCESS_KEY", "unused-spaces-key")
    monkeypatch.setattr(s3_client.settings, "S3_SECRET_KEY", "unused-spaces-secret")
    monkeypatch.setattr(s3_client.settings, "S3_REGION", "us-east-1")
    monkeypatch.setattr(s3_client.settings, "S3_BUCKET_NAME", "aws-bucket")
    client = MagicMock()

    with patch("boto3.client", return_value=client) as create_client:
        helper = s3_client.S3StorageHelper()

    assert create_client.call_args.args == ("s3",)
    assert create_client.call_args.kwargs["region_name"] == "us-east-1"
    assert "endpoint_url" not in create_client.call_args.kwargs
    assert "aws_access_key_id" not in create_client.call_args.kwargs
    assert "aws_secret_access_key" not in create_client.call_args.kwargs

    fileobj = BytesIO(b"data")
    helper.upload_file("one", b"data", "text/plain")
    helper.upload_fileobj(fileobj, "two", "text/plain")
    assert client.put_object.call_count == 2
    assert all("ACL" not in call.kwargs for call in client.put_object.call_args_list)


def test_spaces_keeps_explicit_credentials_and_private_acl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(s3_client, "_s3_client", None)
    monkeypatch.setattr(
        s3_client.settings, "S3_ENDPOINT_URL", "https://nyc3.digitaloceanspaces.com"
    )
    monkeypatch.setattr(s3_client.settings, "S3_ACCESS_KEY", "test-key")
    monkeypatch.setattr(s3_client.settings, "S3_SECRET_KEY", "test-secret")
    monkeypatch.setattr(s3_client.settings, "S3_BUCKET_NAME", "spaces-bucket")
    client = MagicMock()

    with patch("boto3.client", return_value=client) as create_client:
        helper = s3_client.S3StorageHelper()

    assert create_client.call_args.kwargs["endpoint_url"] == (
        "https://nyc3.digitaloceanspaces.com"
    )
    assert create_client.call_args.kwargs["aws_access_key_id"] == "test-key"
    assert create_client.call_args.kwargs["aws_secret_access_key"] == "test-secret"

    helper.upload_file("one", b"data", "text/plain")
    assert client.put_object.call_args.kwargs["ACL"] == "private"


def test_s3_temp_download_accepts_exact_text_limit_and_closes_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"x" * MAX_TEXT_INGESTION_BYTES
    body = _TrackingBody(payload)
    helper = _download_helper(monkeypatch, tmp_path, body)

    path = Path(
        helper.download_to_tempfile("text.txt", max_bytes=MAX_TEXT_INGESTION_BYTES)
    )

    assert path.read_bytes() == payload
    assert body.closed
    assert body.read_sizes
    assert max(body.read_sizes) <= 64 * 1024
    path.unlink()


def test_s3_temp_download_rejects_over_limit_and_removes_partial_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = _TrackingBody(b"x" * (MAX_TEXT_INGESTION_BYTES + 1))
    helper = _download_helper(monkeypatch, tmp_path, body)

    with pytest.raises(s3_client.S3DownloadLimitExceeded):
        helper.download_to_tempfile("text.txt", max_bytes=MAX_TEXT_INGESTION_BYTES)

    assert body.closed
    assert not list(tmp_path.iterdir())
    assert max(body.read_sizes) <= 64 * 1024


def test_s3_temp_download_closes_body_and_removes_partial_on_stream_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = _TrackingBody(b"x" * (128 * 1024), fail_after_first_read=True)
    helper = _download_helper(monkeypatch, tmp_path, body)

    with pytest.raises(OSError, match="stream interrupted"):
        helper.download_to_tempfile("text.txt", max_bytes=MAX_TEXT_INGESTION_BYTES)

    assert body.closed
    assert not list(tmp_path.iterdir())


def test_s3_text_download_limit_propagates_as_safe_processing_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = _TrackingBody(b"x" * (MAX_TEXT_INGESTION_BYTES + 1))
    helper = _download_helper(monkeypatch, tmp_path, body)
    monkeypatch.setattr(s3_client, "S3StorageHelper", lambda: helper)
    document = SimpleNamespace(
        id="text-document",
        filename="text.txt",
        document_type=DocumentType.TEXT,
        storage_backend="s3",
        storage_path="text.txt",
    )

    with pytest.raises(TextIngestionLimitExceeded, match="size limit"):
        with local_file_for_document(document):
            pytest.fail("oversized text must not reach the worker")

    assert body.closed
    assert not list(tmp_path.iterdir())


def test_s3_pdf_download_is_uncapped_and_context_cleans_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"p" * (MAX_TEXT_INGESTION_BYTES + 1)
    body = _TrackingBody(payload)
    helper = _download_helper(monkeypatch, tmp_path, body)
    monkeypatch.setattr(s3_client, "S3StorageHelper", lambda: helper)
    document = SimpleNamespace(
        id="pdf-document",
        filename="paper.pdf",
        document_type=DocumentType.PDF,
        storage_backend="s3",
        storage_path="paper.pdf",
    )

    with local_file_for_document(document) as path:
        assert Path(path).read_bytes() == payload
    assert body.closed
    assert not list(tmp_path.iterdir())
    assert max(body.read_sizes) <= 64 * 1024
