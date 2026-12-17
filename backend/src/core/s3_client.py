"""S3-compatible object storage client for Spaces and AWS S3."""

import os
import tempfile
from contextlib import suppress
from typing import Any, List, Optional

import structlog

from src.core.config import settings

logger = structlog.get_logger(__name__)

_s3_client = None


class S3DownloadLimitExceeded(ValueError):
    """An S3 object exceeded its caller's maximum download size."""


def missing_s3_credentials() -> list[str]:
    """Only custom S3 endpoints need explicit keys; AWS uses the IAM chain."""
    if not settings.S3_ENDPOINT_URL:
        return []
    return [
        name
        for name in ("S3_ACCESS_KEY", "S3_SECRET_KEY")
        if not getattr(settings, name)
    ]


def get_s3_client():
    """Get or create the boto3 S3 client singleton."""
    global _s3_client
    if _s3_client is not None:
        return _s3_client

    if missing_s3_credentials():
        logger.warning(
            "s3_not_configured",
            msg="S3_ACCESS_KEY or S3_SECRET_KEY not set for custom endpoint",
        )
        return None

    try:
        import boto3
        from botocore.config import Config

        client_kwargs: dict[str, Any] = {
            "region_name": settings.S3_REGION,
            "config": Config(
                retries={"max_attempts": 3, "mode": "adaptive"},
                connect_timeout=10,
                read_timeout=30,
            ),
        }
        if settings.S3_ENDPOINT_URL:
            client_kwargs.update(
                endpoint_url=settings.S3_ENDPOINT_URL,
                aws_access_key_id=settings.S3_ACCESS_KEY,
                aws_secret_access_key=settings.S3_SECRET_KEY,
            )
        _s3_client = boto3.client("s3", **client_kwargs)
        logger.info(
            "s3_client_initialized",
            endpoint=settings.S3_ENDPOINT_URL,
            bucket=settings.S3_BUCKET_NAME,
        )
        return _s3_client
    except Exception as exc:
        logger.error("s3_client_init_failed", error=str(exc))
        return None


class S3StorageHelper:
    """Helper class for S3-compatible storage operations."""

    def __init__(self, client=None):
        self.client = client or get_s3_client()
        if self.client is None:
            raise RuntimeError(
                "S3 client not available. "
                "Check custom-endpoint keys or the AWS IAM role."
            )
        self.bucket = settings.S3_BUCKET_NAME
        self._put_acl_kwargs = {"ACL": "private"} if settings.S3_ENDPOINT_URL else {}
        self._log = logger.bind(component="s3_storage_helper")

    def upload_file(
        self,
        key: str,
        file_data: bytes,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Upload a file to S3/Spaces. Returns the object key."""
        self._log.info(
            "s3_upload_start",
            key=key,
            content_type=content_type,
            size_bytes=len(file_data),
        )
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=file_data,
                ContentType=content_type,
                **self._put_acl_kwargs,
            )
            self._log.info("s3_upload_complete", key=key)
            return key
        except Exception as exc:
            self._log.error("s3_upload_failed", key=key, error=str(exc))
            raise

    def upload_fileobj(
        self,
        fileobj,
        key: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Stream an object to S3/Spaces without buffering it in memory."""
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=fileobj,
                ContentType=content_type,
                **self._put_acl_kwargs,
            )
            return key
        except Exception as exc:
            self._log.error("s3_upload_failed", key=key, error=str(exc))
            raise

    def download_file(self, key: str) -> bytes:
        """Download a file from S3/Spaces. Returns file bytes."""
        self._log.debug("s3_download_start", key=key)
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            data = response["Body"].read()
            self._log.debug("s3_download_complete", key=key, size_bytes=len(data))
            return data
        except Exception as exc:
            self._log.error("s3_download_failed", key=key, error=str(exc))
            raise

    def delete_file(self, key: str) -> bool:
        """Delete a file from S3/Spaces. Returns True on success."""
        self._log.info("s3_delete_start", key=key)
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
            self._log.info("s3_delete_complete", key=key)
            return True
        except Exception as exc:
            self._log.error("s3_delete_failed", key=key, error=str(exc))
            return False

    def object_exists(self, key: str) -> bool:
        """Check whether an object exists (HEAD request).

        Returns False only on a definitive 404/NoSuchKey. Any other error
        (auth, network, 5xx) propagates — treating an outage as "missing"
        would turn a broken backend into user-facing 404s.
        """
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            http_status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("404", "NoSuchKey", "NotFound") or http_status == 404:
                return False
            self._log.error("s3_head_failed", key=key, error=str(exc))
            raise

    def list_objects(self, prefix: str) -> List[str]:
        """List every object key under ``prefix`` (transparently paginated).

        Returns an empty list when nothing matches. Raises on a hard API/network
        error so callers can decide whether to treat listing as best-effort
        (the delete path swallows + logs; the reconcile job surfaces it).
        """
        self._log.debug("s3_list_start", prefix=prefix)
        keys: List[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj.get("Key")
                if key:
                    keys.append(key)
        self._log.debug("s3_list_complete", prefix=prefix, count=len(keys))
        return keys

    def create_signed_url(self, key: str, expires_in: int = 900) -> str:
        """Create a presigned URL for temporary file access.

        Args:
            key: Object key within the bucket.
            expires_in: URL validity in seconds (default 15 minutes).

        Returns:
            Presigned URL string.
        """
        self._log.debug("s3_signed_url_start", key=key, expires_in=expires_in)
        try:
            url = self.client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=expires_in,
            )
            self._log.debug("s3_signed_url_complete", key=key)
            return url
        except Exception as exc:
            self._log.error("s3_signed_url_failed", key=key, error=str(exc))
            raise

    def get_cdn_url(self, key: str) -> Optional[str]:
        """Get CDN URL for a file if CDN endpoint is configured."""
        if settings.S3_CDN_ENDPOINT:
            return f"{settings.S3_CDN_ENDPOINT.rstrip('/')}/{key}"
        return None

    def download_to_tempfile(
        self, key: str, suffix: str = "", max_bytes: Optional[int] = None
    ) -> str:
        """Download a file from S3/Spaces to a temporary file on disk.

        The caller is responsible for cleaning up the temp file.

        Args:
            key: Object key within the bucket.
            suffix: Optional file extension suffix (e.g. '.pdf').
            max_bytes: Optional cap on bytes read from the object.

        Returns:
            Absolute path to the temporary file.
        """
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")

        temp_dir = settings.S3_STORAGE_TEMP_DIR
        os.makedirs(temp_dir, exist_ok=True)
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        temp_path = None
        size_bytes = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", suffix=suffix, dir=temp_dir, delete=False
            ) as output:
                temp_path = output.name
                while True:
                    read_size = 64 * 1024
                    if max_bytes is not None:
                        read_size = min(read_size, max_bytes - size_bytes + 1)
                    chunk = body.read(read_size)
                    if not chunk:
                        break
                    size_bytes += len(chunk)
                    if max_bytes is not None and size_bytes > max_bytes:
                        raise S3DownloadLimitExceeded(
                            "S3 object exceeds download limit"
                        )
                    output.write(chunk)
        except BaseException:
            if temp_path is not None:
                with suppress(FileNotFoundError):
                    os.remove(temp_path)
            raise
        finally:
            with suppress(Exception):
                body.close()

        self._log.info(
            "s3_download_to_tempfile",
            key=key,
            temp_path=temp_path,
            size_bytes=size_bytes,
        )
        return temp_path

    def check_health(self) -> bool:
        """Check if S3/Spaces is reachable."""
        try:
            self.client.head_bucket(Bucket=self.bucket)
            return True
        except Exception as exc:
            self._log.error("s3_health_check_failed", error=str(exc))
            return False
