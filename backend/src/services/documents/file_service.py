"""
File handling and storage service
"""

import asyncio
import hashlib
import logging
import mimetypes
import os
import time
import uuid
import uuid as uuid_module
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore, Lock
from typing import Any, BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple

import aiofiles
import magic
from fastapi import Depends, HTTPException, UploadFile, status
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import Select, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from src.core.config import settings
from src.core.database import get_db
from src.core.thread_offload import to_thread_finish_on_cancel
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobPriority, JobStatus, JobType, ProcessingJob
from src.models.user import User, UserRole
from src.services.bedrock_sync import mark_deleted as mark_bedrock_deleted
from src.services.documents.spreadsheet_ingestion_budget import (
    MAX_SPREADSHEET_INPUT_BYTES,
    SpreadsheetParserUnavailable,
    extract_bounded_spreadsheet_text,
)
from src.services.documents.text_ingestion_budget import (
    MAX_TEXT_INGESTION_BYTES,
    check_text_file_size,
    read_bounded_text_file,
)
from src.shared.enums import SatelliteSyncStatus

logger = logging.getLogger(__name__)

# Partial unique index on documents(organization_id, checksum_sha256) WHERE live;
# see alembic/versions/uq_documents_org_checksum.py (INDEX_NAME).
_CHECKSUM_UNIQUE_INDEX = "uq_documents_org_checksum_live"


class UploadTransferPermit:
    """Keep one upload slot with its cloud worker after request cancellation.

    The route owns the permit through validation and spooling. Once the
    blocking transfer starts, the worker owns it until transfer and any
    cancellation cleanup finish, even if the request stops waiting.
    """

    def __init__(self, semaphore: BoundedSemaphore) -> None:
        self._semaphore = semaphore
        self._lock = Lock()
        self._owner = "request"

    def hand_to_worker(self) -> None:
        with self._lock:
            if self._owner != "request":
                raise RuntimeError("upload permit is no longer request-owned")
            self._owner = "worker"

    def _release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = "released"
                self._semaphore.release()

    def release_request(self) -> None:
        self._release("request")

    def release_worker(self) -> None:
        self._release("worker")


# Native and alphaXiv uploads use the same process-wide storage-transfer pool.
_UPLOAD_SLOTS = BoundedSemaphore(4)


@contextmanager
def admit_upload_transfer() -> Iterator[UploadTransferPermit]:
    if not _UPLOAD_SLOTS.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many concurrent uploads",
            headers={"Retry-After": "1"},
        )
    permit = UploadTransferPermit(_UPLOAD_SLOTS)
    try:
        yield permit
    finally:
        permit.release_request()


def _duplicate_conflict() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail="Identical file already exists in this organization",
    )


def lock_organization_for_storage_release(organization_id: Any) -> Select[Any]:
    """Organization row lock a storage release takes before any Document lock.

    On PostgreSQL ``with_for_update(key_share=True)`` without ``read=True``
    renders ``FOR NO KEY UPDATE`` (adding ``read=True`` would make it
    ``FOR KEY SHARE``). ``FOR NO KEY UPDATE`` is the row lock the later
    ``Organization.storage_usage_update`` UPDATE needs, so the transaction
    never upgrades its Organization lock. It also conflicts with the
    Organization ``FOR SHARE`` that drafts (``_require_live_editor``) and
    processing (``lock_live_processing_actor``) take before they lock
    Document rows. A delete therefore waits at the Organization row, holding
    no Document lock, until such a transaction ends (GOO-1104).
    ``FOR KEY SHARE`` here would not conflict with ``FOR SHARE``: the delete
    would lock its Document rows and then deadlock on the storage UPDATE.
    ``autoflush=False`` keeps pending ORM changes from flushing row locks
    ahead of this one.
    """
    return (
        select(Organization.id)
        .where(Organization.id == organization_id)
        .with_for_update(key_share=True, of=Organization)
        .execution_options(autoflush=False)
    )


_ACTIVE_CONTENT_MIME_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        # Executables: no supported document type is a binary program.
        "application/x-dosexec",
        "application/x-msdownload",
        "application/x-executable",
        "application/x-sharedlib",
        "application/x-mach-binary",
        "application/x-pie-executable",
        "application/vnd.microsoft.portable-executable",
        # XML deliberately absent: XML-bodied .txt/.md/.csv sniff as
        # text/xml, and downloads already downgrade it to octet-stream + sandbox.
    }
)


class FileValidationError(Exception):
    """File validation related errors.

    ``str(exc)`` is internal only and may contain private data; do not log it.
    ``public_detail`` is a candidate reason:
    the upload endpoint permits only exact members of its authoritative
    ``_SAFE_FILE_VALIDATION_DETAILS`` allowlist (audit I8), otherwise returning
    a generic message. Supplying a string does not make it client-safe.
    """

    def __init__(self, message: str, public_detail: str | None = None) -> None:
        super().__init__(message)
        self.public_detail = public_detail


class FileStorageError(Exception):
    """File storage related errors"""

    pass


@dataclass(frozen=True)
class UploadCancellation:
    job_id: uuid.UUID
    status: JobStatus
    cancelled: bool


class FileService:
    """Service for handling file uploads, validation, and storage"""

    # Map document types to storage bucket names
    TYPE_TO_BUCKET = {
        DocumentType.TEXT: "documents",
        DocumentType.PDF: "documents",
        DocumentType.SPREADSHEET: "documents",
        DocumentType.PRESENTATION: "documents",
        DocumentType.IMAGE: "images",
        DocumentType.AUDIO: "audio",
        DocumentType.VIDEO: "video",
        DocumentType.MULTIMODAL: "documents",
    }

    def __init__(self, db: AsyncSession):
        self.db = db
        self.upload_dir = Path(settings.UPLOAD_DIR)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self._storage_backend = settings.STORAGE_BACKEND  # "local", "s3", or "supabase"
        # Legacy compat: SUPABASE_STORAGE_ENABLED=True overrides to "supabase"
        if settings.SUPABASE_STORAGE_ENABLED and self._storage_backend == "local":
            self._storage_backend = "supabase"
        self._storage_helper = None
        self._s3_helper = None

        # Create subdirectories for different file types
        self.create_subdirectories()

    def create_subdirectories(self):
        """Create subdirectories for different file types"""
        subdirs = ["documents", "images", "audio", "video", "temp", "processed"]

        for subdir in subdirs:
            (self.upload_dir / subdir).mkdir(parents=True, exist_ok=True)

    @property
    def storage_helper(self):
        """Lazy-load StorageHelper only when Supabase Storage is enabled."""
        if self._storage_helper is None and self._storage_backend == "supabase":
            from src.core.supabase_client import StorageHelper

            self._storage_helper = StorageHelper()
        return self._storage_helper

    @property
    def s3_helper(self):
        """Lazy-load S3StorageHelper only when S3 backend is active."""
        if self._s3_helper is None and self._storage_backend == "s3":
            from src.core.s3_client import S3StorageHelper

            self._s3_helper = S3StorageHelper()
        return self._s3_helper

    def generate_storage_key(
        self,
        document_type: DocumentType,
        organization_id: str,
        doc_id: str,
        ext: str,
    ) -> tuple[str, str]:
        """Generate a Supabase Storage key for a file.

        Returns (bucket, key) tuple.
        """
        bucket = self.TYPE_TO_BUCKET.get(document_type, "documents")
        key = (
            f"{organization_id}/{doc_id}/{int(time.time())}_{uuid.uuid4().hex[:8]}{ext}"
        )
        return bucket, key

    async def save_file_to_storage(
        self, file: UploadFile, bucket: str, key: str, mime_type: str
    ) -> str:
        """Upload file content to Supabase Storage. Returns the full storage key."""
        spool_path, _ = await self._spool_and_hash(file)
        try:
            return await self._upload_off_loop(
                lambda stored_key: (
                    "supabase",
                    stored_key,
                    f"supabase://{stored_key}",
                ),
                spool_path,
                self.storage_helper.upload_fileobj,
                bucket,
                key,
                mime_type,
            )
        finally:
            Path(spool_path).unlink(missing_ok=True)

    @staticmethod
    def calculate_file_hash_from_bytes(data: bytes) -> str:
        """Calculate SHA-256 hash from raw bytes."""
        return hashlib.sha256(data).hexdigest()

    async def _assert_not_duplicate(self, file_hash: str, organization_id: str) -> None:
        """R2-L13: reject a live duplicate before any storage/quota work.

        Org-scoped; matches the ``checksum_sha256`` column and the
        ``document_metadata.file_hash`` key that pre-column rows carry. This is
        the fast path; two racing uploads can both pass it, and the partial
        unique index ``uq_documents_org_checksum_live`` rejects the loser's
        insert, which ``upload_file`` also maps to 409.
        """
        from sqlalchemy import or_

        result = await self.db.execute(
            select(Document.id)
            .where(
                Document.organization_id == organization_id,
                Document.is_deleted.isnot(True),
                or_(
                    Document.checksum_sha256 == file_hash,
                    Document.document_metadata["file_hash"].as_string() == file_hash,
                ),
            )
            .limit(1)
        )
        if result.first() is not None:
            raise _duplicate_conflict()

    async def _spool_and_hash(self, file: UploadFile) -> tuple[str, str]:
        """Stream the upload to a temp spool while hashing (R2-L12).

        Returns (spool_path, sha256_hex). Caller owns cleanup of the file.
        Avoids materializing up to max-file-size bytes in memory.
        """
        import tempfile

        fd, spool_path = tempfile.mkstemp(prefix="upload_", suffix=".bin")
        hash_sha = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as out:
                while chunk := await file.read(1024 * 1024):
                    out.write(chunk)
                    hash_sha.update(chunk)
        except (Exception, asyncio.CancelledError):
            try:
                os.unlink(spool_path)
            except OSError:
                pass
            raise
        finally:
            # Best-effort rewind; minimal test doubles may not implement it.
            try:
                await file.seek(0)
            except Exception:
                pass
        return spool_path, hash_sha.hexdigest()

    def get_file_type(self, filename: str, content: bytes = None) -> DocumentType:
        """Determine document type based on file extension and content"""
        # CSV often sniffs as text/plain. Keep spreadsheet extensions on the
        # bounded extraction path even when MIME detection is generic.
        if Path(filename).suffix.lower() in {".xlsx", ".csv"}:
            return DocumentType.SPREADSHEET

        # Get MIME type
        mime_type, _ = mimetypes.guess_type(filename)

        # Use python-magic for more accurate detection if content is available
        if content:
            try:
                mime_type = magic.from_buffer(content, mime=True)
            except (OSError, ValueError):
                logger.debug("Magic MIME detection failed")

        # Map MIME types to document types
        if mime_type:
            if mime_type.startswith("text/"):
                return DocumentType.TEXT
            elif mime_type.startswith("image/"):
                return DocumentType.IMAGE
            elif mime_type.startswith("audio/"):
                return DocumentType.AUDIO
            elif mime_type.startswith("video/"):
                return DocumentType.VIDEO
            elif mime_type == "application/pdf":
                return DocumentType.PDF
            elif mime_type in [
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.ms-excel",
            ]:
                return DocumentType.SPREADSHEET
            elif mime_type in [
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "application/vnd.ms-powerpoint",
            ]:
                return DocumentType.PRESENTATION
            elif mime_type in [
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/msword",
            ]:
                return DocumentType.TEXT

        # Fallback to extension-based detection
        ext = Path(filename).suffix.lower()

        if ext in [".txt", ".md", ".rst", ".log"]:
            return DocumentType.TEXT
        elif ext in [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".webp"]:
            return DocumentType.IMAGE
        elif ext in [".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a"]:
            return DocumentType.AUDIO
        elif ext in [".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm"]:
            return DocumentType.VIDEO
        elif ext == ".pdf":
            return DocumentType.PDF
        elif ext in [".xlsx", ".xls", ".csv"]:
            return DocumentType.SPREADSHEET
        elif ext in [".pptx", ".ppt"]:
            return DocumentType.PRESENTATION
        elif ext in [".docx", ".doc"]:
            return DocumentType.TEXT

        return DocumentType.MULTIMODAL  # Default for unknown types

    def validate_file(
        self, file: UploadFile, user: User, organization: Organization
    ) -> Dict[str, Any]:
        """Validate uploaded file"""
        # Check file size
        if hasattr(file, "size") and file.size:
            file_size = file.size
        else:
            # Read content to get size if not available
            file.file.seek(0, 2)  # Seek to end
            file_size = file.file.tell()
            file.file.seek(0)  # Reset position

        if file_size > organization.max_file_size_bytes:
            raise FileValidationError(
                f"File size ({file_size} bytes) exceeds maximum allowed size "
                f"({organization.max_file_size_bytes} bytes)",
                public_detail="File exceeds the maximum allowed size",
            )

        # Check storage quota
        if not organization.can_upload_file(file_size):
            raise FileValidationError(
                f"Insufficient storage quota. Available: "
                f"{organization.storage_available_gb:.2f}GB",
                public_detail="Insufficient storage quota",
            )

        # Check file extension
        allowed_extensions = [
            ".txt",
            ".md",
            ".pdf",
            ".docx",
            ".doc",
            ".xlsx",
            ".xls",
            ".csv",
            ".pptx",
            ".ppt",
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".bmp",
            ".tiff",
            ".mp3",
            ".wav",
            ".ogg",
            ".flac",
            ".aac",
            ".m4a",
            ".mp4",
            ".avi",
            ".mkv",
            ".mov",
            ".wmv",
            ".flv",
            ".webm",
        ]

        file_ext = Path(file.filename).suffix.lower()
        if file_ext in (".zip", ".rar", ".7z", ".tar", ".gz"):
            # R2-L11: these were accepted but never extracted — every upload
            # became an empty COMPLETED document. Reject honestly.
            raise FileValidationError(
                f"Archive format '{file_ext}' is not supported; "
                "extract and upload the contained files",
                public_detail=(
                    "Archive uploads are not supported; extract and upload the files"
                ),
            )
        if file_ext not in allowed_extensions:
            raise FileValidationError(
                f"File extension '{file_ext}' is not allowed",
                public_detail="File type is not allowed",
            )
        if file_ext == ".xls":
            raise FileValidationError(
                "Legacy XLS parser is not installed",
                public_detail="Legacy XLS files are unsupported; save as XLSX or CSV",
            )
        if file_ext in {".xlsx", ".csv"} and file_size > MAX_SPREADSHEET_INPUT_BYTES:
            raise FileValidationError(
                "Spreadsheet exceeds processing input limit",
                public_detail="Spreadsheet exceeds the processing size limit",
            )

        # Read content for type detection
        file_content = file.file.read(min(file_size, 8192))  # Read first 8KB
        file.file.seek(0)  # Reset position

        # Determine document type
        document_type = self.get_file_type(file.filename, file_content)
        if document_type == DocumentType.TEXT and file_size > MAX_TEXT_INGESTION_BYTES:
            raise FileValidationError(
                f"Text file size ({file_size} bytes) exceeds processing limit "
                f"({MAX_TEXT_INGESTION_BYTES} bytes)",
                public_detail="Document exceeds the text processing size limit",
            )

        # R2-L10: magic-byte sniff wins over the filename guess — the stored
        # mime_type previously trusted the client-controlled extension, so a
        # renamed binary was served with a spoofed Content-Type.
        sniffed = None
        try:
            sniffed = magic.from_buffer(file_content, mime=True)
        except Exception:
            sniffed = None
        # I10: content the browser would execute is never stored, whatever
        # extension it claims (a .png that sniffs as HTML/SVG is XSS bait).
        if sniffed in _ACTIVE_CONTENT_MIME_TYPES:
            raise FileValidationError(f"File content type '{sniffed}' is not allowed")
        guessed = mimetypes.guess_type(file.filename)[0]
        mime_type = sniffed or guessed or "application/octet-stream"

        return {
            "file_size": file_size,
            "document_type": document_type,
            "mime_type": mime_type,
        }

    def generate_file_path(
        self, document_type: DocumentType, organization_id: str
    ) -> str:
        """Generate unique file path for uploaded file"""
        # Validate organization_id is a proper UUID to prevent path traversal
        try:
            uuid_module.UUID(organization_id)
        except (ValueError, AttributeError):
            raise ValueError(f"Invalid organization_id format: {organization_id}")

        timestamp = int(time.time())
        unique_id = str(uuid.uuid4())

        type_dir = {
            DocumentType.TEXT: "documents",
            DocumentType.PDF: "documents",
            DocumentType.SPREADSHEET: "documents",
            DocumentType.PRESENTATION: "documents",
            DocumentType.IMAGE: "images",
            DocumentType.AUDIO: "audio",
            DocumentType.VIDEO: "video",
            DocumentType.MULTIMODAL: "documents",
        }

        directory = type_dir.get(document_type, "documents")
        filename = f"{timestamp}_{unique_id}"

        return str(self.upload_dir / directory / f"{organization_id}" / filename)

    async def save_file(self, file: UploadFile, file_path: str) -> str:
        """Save uploaded file to disk with bounded per-request memory."""
        try:
            # Ensure directory exists
            Path(file_path).parent.mkdir(parents=True, exist_ok=True)

            # Save file asynchronously
            async with aiofiles.open(file_path, "wb") as f:
                while chunk := await file.read(1024 * 1024):
                    await f.write(chunk)

            return file_path

        except asyncio.CancelledError:
            Path(file_path).unlink(missing_ok=True)
            raise
        except Exception as e:
            # Clean up on failure
            if os.path.exists(file_path):
                os.remove(file_path)
            raise FileStorageError(f"Failed to save file: {str(e)}")

    def calculate_file_hash(self, file_path: str) -> str:
        """Calculate SHA-256 hash of file"""
        hash_sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_sha256.update(chunk)
        return hash_sha256.hexdigest()

    async def upload_file(
        self,
        file: UploadFile,
        title: str,
        user: User,
        organization: Organization,
        tags: List[str] = None,
        is_public: bool = False,
        upload_permit: Optional[UploadTransferPermit] = None,
    ) -> Document:
        """Process and store uploaded file"""
        # Track what durably landed so a mid-upload failure can be compensated.
        # The storage object is committed BEFORE the DB rows, and the DB writes
        # span multiple commits — without this, a failure orphans the object,
        # strands a PENDING row, or drifts org storage quota (see the except).
        document = None
        document_id = None
        document_committed = False
        commit_in_flight = False
        quota_committed = False
        processing_job = None
        processing_job_committed = False
        stored_object = None  # (backend, storage_path, file_path) once the object lands
        try:
            # Validate file
            validation_result = self.validate_file(file, user, organization)
            organization_id = organization.id
            original_ext = Path(file.filename).suffix
            mime_type = validation_result["mime_type"] or "application/octet-stream"

            if self._storage_backend == "s3":
                # --- S3/DO Spaces path ---
                doc_id = str(uuid.uuid4())
                bucket_prefix = self.TYPE_TO_BUCKET.get(
                    validation_result["document_type"], "documents"
                )
                s3_key = (
                    f"{bucket_prefix}/{organization.id}/{doc_id}/"
                    f"{int(time.time())}_{uuid.uuid4().hex[:8]}{original_ext}"
                )

                # R2-L12: stream via spool instead of materializing up to
                # max-file-size bytes in memory per upload.
                spool_path, file_hash = await self._spool_and_hash(file)
                try:
                    await self._assert_not_duplicate(file_hash, str(organization.id))
                    # boto3 is blocking: upload from a worker thread (GOO-643).
                    await self._upload_off_loop(
                        lambda _result: (
                            "s3",
                            s3_key,
                            f"s3://{settings.S3_BUCKET_NAME}/{s3_key}",
                        ),
                        spool_path,
                        self.s3_helper.upload_fileobj,
                        s3_key,
                        mime_type,
                        upload_permit=upload_permit,
                    )
                finally:
                    try:
                        os.unlink(spool_path)
                    except OSError:
                        pass

                document = Document(
                    id=doc_id,
                    title=title,
                    filename=file.filename,
                    file_path=f"s3://{settings.S3_BUCKET_NAME}/{s3_key}",
                    file_size_bytes=validation_result["file_size"],
                    mime_type=mime_type,
                    document_type=validation_result["document_type"],
                    processing_status=ProcessingStatus.PENDING,
                    is_public=is_public,
                    tags=tags or [],
                    organization_id=organization.id,
                    uploaded_by_user_id=user.id,
                    storage_path=s3_key,
                    storage_backend="s3",
                )

            elif self._storage_backend == "supabase":
                # --- Supabase Storage path ---
                doc_id = str(uuid.uuid4())
                bucket, key = self.generate_storage_key(
                    validation_result["document_type"],
                    str(organization.id),
                    doc_id,
                    original_ext,
                )

                # R2-L12: streamed spool (see s3 branch)
                spool_path, file_hash = await self._spool_and_hash(file)
                try:
                    await self._assert_not_duplicate(file_hash, str(organization.id))
                    storage_key = await self._upload_off_loop(
                        lambda stored_key: (
                            "supabase",
                            stored_key,
                            f"supabase://{stored_key}",
                        ),
                        spool_path,
                        self.storage_helper.upload_fileobj,
                        bucket,
                        key,
                        mime_type,
                        upload_permit=upload_permit,
                    )
                finally:
                    try:
                        os.unlink(spool_path)
                    except OSError:
                        pass

                document = Document(
                    id=doc_id,
                    title=title,
                    filename=file.filename,
                    file_path=f"supabase://{storage_key}",
                    file_size_bytes=validation_result["file_size"],
                    mime_type=mime_type,
                    document_type=validation_result["document_type"],
                    processing_status=ProcessingStatus.PENDING,
                    is_public=is_public,
                    tags=tags or [],
                    organization_id=organization.id,
                    uploaded_by_user_id=user.id,
                    storage_path=storage_key,
                    storage_backend="supabase",
                )

            else:
                # --- Local filesystem path (default) ---
                file_path = self.generate_file_path(
                    validation_result["document_type"], str(organization.id)
                )
                file_path_with_ext = f"{file_path}{original_ext}"
                saved_path = await self.save_file(file, file_path_with_ext)
                try:
                    file_hash = await asyncio.to_thread(
                        self.calculate_file_hash, saved_path
                    )
                    await self._assert_not_duplicate(file_hash, str(organization.id))
                except (Exception, asyncio.CancelledError):
                    # Nothing references the saved file yet; don't orphan it.
                    Path(saved_path).unlink(missing_ok=True)
                    raise

                document = Document(
                    title=title,
                    filename=file.filename,
                    file_path=saved_path,
                    file_size_bytes=validation_result["file_size"],
                    mime_type=mime_type,
                    document_type=validation_result["document_type"],
                    processing_status=ProcessingStatus.PENDING,
                    is_public=is_public,
                    tags=tags or [],
                    organization_id=organization.id,
                    uploaded_by_user_id=user.id,
                    storage_backend="local",
                )

            # Capture the storage identity as plain values now, before any commit
            # or rollback can expire the ORM instance. The rollback path must be
            # able to delete the object without reading the (possibly expired)
            # instance — a sync attribute read on an expired instance raises
            # MissingGreenlet inside an async session.
            stored_object = (
                document.storage_backend,
                document.storage_path,
                document.file_path,
            )

            document.checksum_sha256 = file_hash
            document_id = document.id

            # Add file hash as metadata
            document.add_metadata("file_hash", file_hash)
            document.add_metadata("original_filename", file.filename)

            self.db.add(document)
            try:
                # IN-3: run the INSERT before COMMIT. A statement the database
                # rejects (title over varchar(500), duplicate checksum, any data
                # or constraint error) proves nothing committed, so the stored
                # object is compensated below. Only the bare COMMIT can have an
                # unknown outcome (#1864).
                await self.db.flush()
                commit_in_flight = True
                await self.db.commit()
            except IntegrityError as exc:
                # A rejected transaction did not commit, unlike a lost reply.
                commit_in_flight = False
                # Lost the dedup race: the outer handler rolls back and deletes
                # the stored object (nothing else is committed yet).
                if _CHECKSUM_UNIQUE_INDEX in str(exc.orig):
                    raise _duplicate_conflict() from exc
                raise
            # The commit is durable even if the subsequent reload fails.
            # Compensation must revoke the row before deleting its object.
            document_committed = True
            commit_in_flight = False
            await self.db.refresh(document)

            # Atomically CLAIM quota — conditional UPDATE fails (rowcount 0)
            # when a concurrent upload consumed the remaining headroom after
            # our stale pre-check passed (R2-M7).
            claim = await self.db.execute(
                Organization.storage_quota_claim(
                    organization.id, validation_result["file_size"]
                )
            )
            if claim.rowcount == 0:
                raise FileValidationError(
                    "Insufficient storage quota (concurrent-upload race lost)",
                    public_detail="Insufficient storage quota",
                )
            commit_in_flight = True
            await self.db.commit()
            quota_committed = True
            commit_in_flight = False

            # Create processing job for document ingestion
            processing_job = ProcessingJob(
                job_type=JobType.DOCUMENT_INGESTION,
                status=JobStatus.PENDING,
                priority=JobPriority.NORMAL,
                document_id=document.id,
                organization_id=organization.id,
                created_by_user_id=user.id,
                parameters={
                    "document_id": str(document.id),
                    "file_path": document.effective_file_path,
                    "document_type": document.document_type.value,
                    "mime_type": document.mime_type,
                    "storage_backend": document.storage_backend,
                },
                config={"max_retries": 3, "timeout_seconds": 300},
                total_steps=5,
                queue_name="document_processing",
            )

            self.db.add(processing_job)
            await self.db.flush()  # IN-3: a rejected INSERT is a definite failure
            commit_in_flight = True
            await self.db.commit()
            processing_job_committed = True
            commit_in_flight = False
            await self.db.refresh(processing_job)

            # Queue the job for processing
            from src.tasks.enqueue import record_dispatched_task_id
            from src.tasks.processing_tasks import process_document_ingestion

            dispatched = process_document_ingestion.delay(str(processing_job.id))
            # GOO-463: a stamped id tells the reconciler the message landed.
            await record_dispatched_task_id(
                self.db, processing_job.id, getattr(dispatched, "id", None)
            )

            return document

        except (Exception, asyncio.CancelledError) as e:
            await self.db.rollback()
            if isinstance(e, IntegrityError):
                commit_in_flight = False
            if commit_in_flight:
                # A failed or cancelled commit can have landed without a reply.
                # Rolling back the session cannot undo an already durable write.
                # Preserve backing storage until its durable outcome is known.
                logger.warning(
                    "upload commit outcome unknown for document %s; preserving storage",
                    document_id,
                    extra={"error_type": type(e).__name__},
                )
                if isinstance(e, asyncio.CancelledError):
                    raise
                raise FileStorageError(f"Failed to upload file: {str(e)}") from e
            # Compensate whatever durably landed before the failure. First reverse
            # the DB (soft-delete the row + revert quota + drop the stray job in one
            # commit); only if that succeeds do we delete the storage object. If the
            # DB reversal itself fails (e.g. the connection is still bad), the row
            # stays live, so we keep the object as a sweepable orphan rather than
            # orphan a live row from its backing file. `reversal_ok` starts True when
            # nothing was committed (no live row to protect).
            reversal_ok = not document_committed
            if document_committed and document is not None:
                try:
                    if quota_committed:
                        # Organization FOR NO KEY UPDATE before the Document and
                        # Job writes below; see the helper for the lock order.
                        await self.db.execute(
                            lock_organization_for_storage_release(organization_id)
                        )
                    # A committed job may survive reload, enqueue, or cancellation
                    # failure; drop it before deleting the document's object.
                    if processing_job_committed and processing_job is not None:
                        await self.db.delete(processing_job)
                    document.soft_delete()
                    if quota_committed:
                        await self.db.execute(
                            Organization.storage_usage_update(
                                organization_id, -validation_result["file_size"]
                            )
                        )
                    await self.db.commit()
                    reversal_ok = True
                except Exception as cleanup_error:
                    await self.db.rollback()
                    logger.warning(
                        "upload rollback: failed to reverse committed row/quota for "
                        "document %s; leaving storage object as a sweepable orphan",
                        document_id,
                        extra={"error_type": type(cleanup_error).__name__},
                    )
            # Delete by captured primitives (never the possibly-expired instance).
            if reversal_ok and stored_object is not None:
                backend, storage_path, obj_file_path = stored_object
                try:
                    await asyncio.to_thread(
                        self._delete_stored_object, backend, storage_path, obj_file_path
                    )
                except Exception as cleanup_error:
                    logger.warning(
                        "upload rollback: orphaned storage object for document %s "
                        "(recoverable by a later sweep)",
                        document_id,
                        extra={"error_type": type(cleanup_error).__name__},
                    )
            if isinstance(
                e, (FileValidationError, HTTPException, asyncio.CancelledError)
            ):
                raise
            raise FileStorageError(f"Failed to upload file: {str(e)}")

    def extract_text_content(self, document: Document) -> str:
        """Extract text content from document.

        Uses local_file_for_document to transparently handle Supabase-backed files.
        """
        from src.services.documents.storage_utils import local_file_for_document

        try:
            if document.document_type == DocumentType.TEXT:
                check_text_file_size(document.file_size_bytes)
            with local_file_for_document(document) as file_path:
                return self._extract_text_from_path(file_path, document)
        except Exception:
            # Re-raise instead of returning an "Error extracting text: ..."
            # string — callers stored that string as document.content_text and
            # marked the document COMPLETED/indexed, indexing an error message
            # as the document's content. The processing pipeline (and agent
            # tools) catch this and fail the document / return a clean error.
            logger.warning(
                "Text extraction failed for document %s",
                getattr(document, "id", "?"),
            )
            raise

    @staticmethod
    def _extract_text_from_path(file_path: str, document: Document) -> str:
        """Extract text from a local file path.

        Static: needs no session/instance state, so callers without a DB
        session (e.g. the DO KB pre-flight guard) can use it directly.
        """
        try:
            if document.document_type == DocumentType.TEXT:
                # Simple text file
                return read_bounded_text_file(file_path)

            elif document.document_type == DocumentType.PDF:
                # PDF file
                text = []
                with open(file_path, "rb") as file:
                    pdf_reader = PdfReader(file)
                    for page_number, page in enumerate(pdf_reader.pages, start=1):
                        # `or ""` so a single page that yields None doesn't
                        # TypeError the whole join (losing every other page).
                        page_text = page.extract_text() or ""
                        text.append(f"[Page {page_number}]\n{page_text}")
                return "\n\n".join(text)

            elif document.document_type in [DocumentType.SPREADSHEET]:
                try:
                    return extract_bounded_spreadsheet_text(file_path)
                except SpreadsheetParserUnavailable:
                    logger.warning("Read-only spreadsheet parser is unavailable")
                    # Preserve the existing capability-gap behavior.
                    return ""
                except Exception:
                    # A real parse or budget failure must not be indexed as
                    # empty searchable content.
                    logger.error("Spreadsheet extraction failed")
                    raise

            elif document.document_type == DocumentType.PRESENTATION:
                # PowerPoint file (basic extraction)
                try:
                    from pptx import Presentation

                    prs = Presentation(file_path)
                    text = []
                    for slide in prs.slides:
                        for shape in slide.shapes:
                            if hasattr(shape, "text"):
                                text.append(shape.text)
                    return "\n".join(text)
                except ImportError:
                    # python-pptx not installed: a capability gap, not a bad
                    # file. Empty (like the missing-pandas case) — don't fail the
                    # document over a missing optional dependency.
                    logger.warning(
                        "python-pptx not available, skipping presentation processing"
                    )
                    return ""
                except (ValueError, IOError):
                    # Corrupt/unreadable presentation — raise so the document is
                    # marked FAILED rather than indexed empty + COMPLETED.
                    logger.error("Presentation extraction failed")
                    raise

            elif document.document_type == DocumentType.IMAGE:
                # For images, we could use OCR here (integrate with Tesseract)
                return ""

            else:
                return ""

        except Exception:
            # Genuine extraction failure must fail the document, not be indexed
            # as an "Error extracting text: ..." content string. See
            # extract_text_content above.
            raise

    def extract_metadata(self, document: Document) -> Dict[str, Any]:
        """Extract metadata from document.

        Uses local_file_for_document to transparently handle Supabase-backed files.
        """
        from src.services.documents.storage_utils import local_file_for_document

        with local_file_for_document(document) as file_path:
            return self._extract_metadata_from_path(file_path, document)

    def _extract_metadata_from_path(
        self, file_path: str, document: Document
    ) -> Dict[str, Any]:
        """Extract metadata from a local file path."""
        metadata = {}

        try:
            if document.document_type == DocumentType.IMAGE:
                # Image metadata
                with Image.open(file_path) as img:
                    metadata.update(
                        {
                            "width": img.width,
                            "height": img.height,
                            "format": img.format,
                            "mode": img.mode,
                        }
                    )

            elif document.document_type == DocumentType.PDF:
                # PDF metadata
                with open(file_path, "rb") as file:
                    pdf_reader = PdfReader(file)
                    if pdf_reader.metadata:
                        metadata.update(
                            {
                                "title": pdf_reader.metadata.get("/Title", ""),
                                "author": pdf_reader.metadata.get("/Author", ""),
                                "subject": pdf_reader.metadata.get("/Subject", ""),
                                "creator": pdf_reader.metadata.get("/Creator", ""),
                                "producer": pdf_reader.metadata.get("/Producer", ""),
                                "creation_date": str(
                                    pdf_reader.metadata.get("/CreationDate", "")
                                ),
                                "modification_date": str(
                                    pdf_reader.metadata.get("/ModDate", "")
                                ),
                            }
                        )
                    metadata["page_count"] = len(pdf_reader.pages)

            elif document.document_type in [
                DocumentType.SPREADSHEET,
                DocumentType.PRESENTATION,
            ]:
                # Excel/PowerPoint metadata (basic)
                file_stat = os.stat(file_path)
                metadata.update(
                    {
                        "size": file_stat.st_size,
                        "created": file_stat.st_ctime,
                        "modified": file_stat.st_mtime,
                    }
                )

        except Exception as e:
            metadata["extraction_error"] = str(e)

        return metadata

    def _delete_stored_object(
        self,
        storage_backend: Optional[str],
        storage_path: Optional[str],
        file_path: Optional[str],
    ) -> None:
        """Delete a stored object by its raw identity (backend / key / path).

        Takes plain values rather than a Document so it can run in the upload
        rollback path, where the ORM instance may be expired — a sync attribute
        read on an expired instance raises MissingGreenlet in an async session.
        """
        if storage_backend == "s3" and storage_path:
            from src.core.s3_client import S3StorageHelper

            S3StorageHelper().delete_file(storage_path)
        elif storage_backend == "supabase" and storage_path:
            from src.core.supabase_client import parse_storage_key

            bucket, key = parse_storage_key(storage_path)
            self.storage_helper.delete_file(bucket, key)
        elif file_path and os.path.exists(file_path):
            os.remove(file_path)

    async def _upload_off_loop(
        self,
        identity: Callable[[Any], Tuple[str, Optional[str], Optional[str]]],
        spool_path: str,
        upload: Any,
        *args: Any,
        upload_permit: Optional[UploadTransferPermit] = None,
    ) -> Any:
        """Run a blocking ``upload_fileobj`` in a worker thread.

        Cancelling the request cannot stop the thread, so on cancellation wait
        for it to finish and delete whatever it stored (``identity`` maps the
        upload result to ``_delete_stored_object`` arguments) before
        re-raising. Without that the object lands after the rollback ran and
        nothing references it. Waiting also keeps the spool file in place
        until the thread is done reading it.
        """

        def _delete_landed(result: Any) -> None:
            try:
                self._delete_stored_object(*identity(result))
            finally:
                if upload_permit is not None:
                    upload_permit.release_worker()

        def _transfer() -> Any:
            try:
                return self._upload_spool(spool_path, upload, *args)
            except BaseException:
                if upload_permit is not None:
                    upload_permit.release_worker()
                raise

        # Waits through any number of cancellations (a second one used to
        # skip the delete, GOO-693) and logs a failed delete: the object is
        # then recoverable by a later sweep.
        if upload_permit is not None:
            upload_permit.hand_to_worker()
        try:
            result = await to_thread_finish_on_cancel(
                _transfer, on_cancel=_delete_landed
            )
        except asyncio.CancelledError:
            # An abandoned transfer or cleanup owns the slot until its worker
            # exits. The request's context manager must not release it here.
            raise
        except Exception:
            if upload_permit is not None:
                upload_permit.release_worker()
            raise
        if upload_permit is not None:
            upload_permit.release_worker()
        return result

    @staticmethod
    def _upload_spool(spool_path: str, upload: Any, *args: Any) -> Any:
        """Open the spooled upload and hand it to a blocking ``upload_fileobj``."""
        with open(spool_path, "rb") as fh:
            return upload(fh, *args)

    def delete_physical_file(self, document: Document) -> None:
        """Delete every stored object a document owns.

        Three object classes accumulate for one document:

        1. the original upload (``storage_path``), honoring ``storage_backend``
           (s3 / supabase / local disk);
        2. the canonical DO-KB text mirror ``documents/{org}/{doc}.txt``; and
        3. figure PNG crops under ``figures/{org}/{doc}/``.

        Classes 2 and 3 are always written to S3/Spaces by the KB-ingest and
        figure-extraction services (they upload via ``S3StorageHelper`` directly,
        independent of the document's ``storage_backend``), so they are removed
        from S3 whenever a client is available. Deleting only ``storage_path``
        left them behind as retained user content after delete (audit finding
        D6). Auxiliary cleanup is best-effort and never raises; the original
        delete keeps its raise-on-failure contract so callers still log it as a
        recoverable orphan.
        """
        original_error: Optional[Exception] = None
        try:
            self._delete_stored_object(
                document.storage_backend, document.storage_path, document.file_path
            )
        except Exception as exc:  # re-raised below, AFTER aux cleanup runs
            original_error = exc

        # Run the derived-object cleanup regardless of the original delete's
        # outcome, and never let it mask or replace the original error.
        self._delete_auxiliary_objects(document)

        if original_error is not None:
            raise original_error

    @staticmethod
    def _s3_helper_or_none():
        """An ``S3StorageHelper`` when S3/Spaces is configured, else ``None``.

        The canonical text mirror and figure crops live on S3 regardless of the
        document's ``storage_backend``, so their cleanup targets S3 whenever it
        is available — NOT ``self.s3_helper``, which is ``None`` unless the
        service's own backend is s3. A missing S3 config is not an error (those
        object classes were never created without S3), so this returns ``None``
        instead of raising (``S3StorageHelper.__init__`` raises ``RuntimeError``
        when unconfigured).
        """
        try:
            from src.core.s3_client import S3StorageHelper

            return S3StorageHelper()
        except Exception:
            return None

    def _delete_auxiliary_objects(self, document: Document) -> None:
        """Best-effort delete of a document's canonical KB text mirror + figure
        PNG crops from S3/Spaces.

        Every key is derived strictly from the document row (its org id + id),
        so this can only ever touch objects that belong to THIS document — never
        an object a live document references. Never raises: each storage error
        is logged and swallowed (an undeleted auxiliary object is a sweepable
        orphan, surfaced by ``storage_reconcile``).
        """
        helper = self._s3_helper_or_none()
        if helper is None:
            return  # No S3 → these object classes never existed.

        # Key derivations live in the dependency-light ``object_keys`` module, so
        # this hot path derives them WITHOUT importing the heavy KB-ingest /
        # figure-extraction (PDF/ML) packages, and can't drift from the writers.
        from src.services.documents.object_keys import (
            canonical_text_key,
            figure_object_prefix,
        )

        doc_id = getattr(document, "id", "?")

        # (2) Canonical DO-KB text mirror: documents/{org}/{doc}.txt.
        try:
            helper.delete_file(canonical_text_key(document))
        except Exception:
            logger.warning(
                "Failed to delete canonical KB text object for document %s "
                "(orphan, recoverable by storage_reconcile)",
                doc_id,
                exc_info=True,
            )

        # (3) Figure PNG crops: figures/{org}/{doc}/... — list the doc-scoped
        #     prefix (it embeds the doc UUID, so it matches ONLY this document's
        #     figures) and delete each object.
        try:
            for key in helper.list_objects(figure_object_prefix(document)):
                helper.delete_file(key)
        except Exception:
            logger.warning(
                "Failed to enumerate/delete figure objects for document %s "
                "(orphan, recoverable by storage_reconcile)",
                doc_id,
                exc_info=True,
            )

    async def cancel_upload_job(
        self, task_id: str, user: User
    ) -> Optional[UploadCancellation]:
        """Cancel a current task attempt, retaining its document and quota.

        Refresh and lock Document -> ProcessingJob before checking ownership
        and status. Completion, deletion or a newer dispatch may have happened
        since the request began. Commit before best-effort broker revocation.
        The returned snapshot remains readable even in an expiring session.
        """
        organization_id, user_id = user.organization_id, user.id
        if organization_id is None:
            raise HTTPException(status_code=404, detail="Upload not found")
        try:
            with self.db.no_autoflush:
                candidate = (
                    await self.db.execute(
                        select(ProcessingJob.id, ProcessingJob.document_id).where(
                            ProcessingJob.celery_task_id == task_id,
                            ProcessingJob.organization_id == organization_id,
                            ProcessingJob.is_deleted == False,
                        )
                    )
                ).first()
                if candidate is None:
                    await self.db.commit()
                    return None

                document = None
                if candidate.document_id is not None:
                    document = (
                        await self.db.execute(
                            select(Document)
                            .where(
                                Document.id == candidate.document_id,
                                Document.organization_id == organization_id,
                            )
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    if document is None or document.is_deleted:
                        raise HTTPException(status_code=404, detail="Upload not found")

                job = (
                    await self.db.execute(
                        select(ProcessingJob)
                        .where(
                            ProcessingJob.id == candidate.id,
                            ProcessingJob.organization_id == organization_id,
                            ProcessingJob.celery_task_id == task_id,
                            ProcessingJob.is_deleted == False,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if job is None or job.document_id != candidate.document_id:
                    await self.db.commit()
                    return None
                if job.created_by_user_id != user_id:
                    raise HTTPException(
                        status_code=403, detail="You can only cancel your own uploads"
                    )
                if job.is_finished:
                    outcome = UploadCancellation(job.id, job.status, False)
                    await self.db.commit()
                    return outcome

                job.cancel_job()
                job.error_message = "Upload cancelled by user"
                if document is not None and document.processing_status in (
                    ProcessingStatus.PENDING,
                    ProcessingStatus.PROCESSING,
                    ProcessingStatus.RETRYING,
                ):
                    # An older job must not terminate another valid ingestion.
                    other_attempt = (
                        await self.db.execute(
                            select(ProcessingJob.id).where(
                                ProcessingJob.document_id == document.id,
                                ProcessingJob.organization_id == organization_id,
                                ProcessingJob.id != job.id,
                                ProcessingJob.is_deleted == False,
                                ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                                ProcessingJob.status.in_(
                                    (
                                        JobStatus.PENDING,
                                        JobStatus.QUEUED,
                                        JobStatus.RUNNING,
                                        JobStatus.RETRYING,
                                    )
                                ),
                            )
                        )
                    ).first()
                    if other_attempt is None:
                        document.update_processing_status(
                            ProcessingStatus.FAILED, "Upload cancelled by user"
                        )
                outcome = UploadCancellation(job.id, job.status, True)
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        self._revoke_tasks([task_id])
        return outcome

    @staticmethod
    def _revoke_tasks(task_ids: List[str]) -> None:
        for task_id in task_ids:
            try:
                from src.tasks.processing_tasks import current_app

                current_app.control.revoke(task_id, terminate=True)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to revoke Celery task %s after committed cancellation",
                    task_id,
                    exc_info=True,
                )

    async def soft_delete_documents(
        self,
        organization_id: Any,
        document_ids: List[Any],
        *,
        cascade: bool = True,
        user: Optional[User] = None,
    ) -> List[Document]:
        """Soft-delete live documents, cancel their unfinished jobs and release
        their quota, in one committed transaction.

        Rows are locked Organization (FOR NO KEY UPDATE) -> Document ->
        ProcessingJob and re-read, matching the Organization-first order of
        drafts and processing. A concurrent
        delete of the same document waits, then finds it already deleted and
        releases nothing twice. ``cascade`` additionally soft-deletes the
        documents' entities and jobs; unfinished jobs are cancelled either way.
        Celery revocation runs after the commit and is best effort: the
        committed state plus the claim-time check in ``replay_guard`` are what
        stop the worker. Returns the documents this call deleted. Physical and
        satellite cleanup stay with the caller.
        """
        from datetime import datetime

        from src.models.entity import Entity

        try:
            if user is not None and user.organization_id != organization_id:
                raise HTTPException(status_code=404, detail="Document not found")
            # Drafts and processing hold Organization FOR SHARE before their
            # Document locks. Take Organization FOR NO KEY UPDATE (the lock the
            # storage UPDATE below needs, and one that conflicts with FOR SHARE)
            # before any Document lock, so deletion waits here holding no
            # Document row instead of deadlocking on the storage UPDATE.
            await self.db.execute(
                lock_organization_for_storage_release(organization_id)
            )
            documents = list(
                (
                    await self.db.execute(
                        select(Document)
                        .where(
                            Document.id.in_(document_ids),
                            Document.organization_id == organization_id,
                            Document.is_deleted == False,
                        )
                        .order_by(Document.id)
                        .with_for_update()
                        .execution_options(populate_existing=True, autoflush=False)
                    )
                )
                .scalars()
                .all()
            )
            if not documents:
                await self.db.commit()
                return []
            if user is not None and not user.has_permission(UserRole.ADMIN):
                if any(d.uploaded_by_user_id != user.id for d in documents):
                    raise HTTPException(
                        status_code=403,
                        detail="Can only delete your own documents or require admin role",
                    )
            locked_ids = [d.id for d in documents]

            jobs = (
                (
                    await self.db.execute(
                        select(ProcessingJob)
                        .where(
                            ProcessingJob.document_id.in_(locked_ids),
                            ProcessingJob.organization_id == organization_id,
                            ProcessingJob.is_deleted == False,
                        )
                        .order_by(ProcessingJob.id)
                        .with_for_update()
                        .execution_options(populate_existing=True, autoflush=False)
                    )
                )
                .scalars()
                .all()
            )
            task_ids = []
            for job in jobs:
                if not job.is_finished:
                    job.cancel_job()
                    job.error_message = "Document deleted"
                    if job.celery_task_id:
                        task_ids.append(job.celery_task_id)
                if cascade:
                    job.soft_delete()

            if cascade:
                await self.db.execute(
                    update(Entity)
                    .where(
                        Entity.document_id.in_(locked_ids),
                        Entity.organization_id == organization_id,
                        Entity.is_deleted == False,
                    )
                    .values(is_deleted=True, deleted_at=datetime.utcnow())
                )
            for document in documents:
                # Record the user's cascade choice before any remote cleanup.
                # A process loss or provider outage must leave retry intent,
                # while a non-cascading delete must retain the graph.
                document.document_metadata = {
                    **(document.document_metadata or {}),
                    "graph_cleanup_requested": cascade,
                }
                if cascade:
                    document.neo4j_index_status = SatelliteSyncStatus.PENDING.value
                # Bedrock KB: queue vector removal in this same transaction (no
                # remote call, so a KB outage cannot block the delete); the
                # queue tick deletes the S3 objects, then runs an ingestion job.
                mark_bedrock_deleted(document)
                document.soft_delete()
            await self.db.execute(
                Organization.storage_usage_update(
                    organization_id,
                    -sum(d.file_size_bytes or 0 for d in documents),
                )
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        self._revoke_tasks(task_ids)
        return documents

    async def delete_file(self, document: Document, user: User) -> bool:
        """Delete file and update storage.

        Mirrors the cascade of ``documents.delete_document``: this is the second
        live delete surface for the same rows, and previously it soft-deleted
        only the Document + quota — leaving the document's Entity rows live in
        Postgres and its subgraph / DO KB data source orphaned forever (a
        deleted doc that still surfaces in retrieval and graph results). Reap
        all satellites the same way.
        """
        # Check permissions first — outside the try so a 403 propagates as-is
        # instead of being wrapped into a FileStorageError.
        if document.uploaded_by_user_id != user.id and not user.has_permission(
            UserRole.ADMIN
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Can only delete your own files or require admin role",
            )

        # Capture ids before soft_delete / commit for the post-commit satellite
        # cleanup (the ORM object's attributes stay readable, but be explicit).
        document_id = str(document.id)
        organization_id = str(document.organization_id)

        # Make the DB the source of truth FIRST: soft-delete the record + its
        # Entity rows + processing jobs and revert quota, then commit. Only after
        # that succeeds do we remove the physical object. Deleting the object
        # before the commit meant a commit failure rolled back the row while the
        # storage object was already irreversibly gone — a live row pointing at a
        # missing file (every later download / content / reprocess 403/404, quota
        # still counted). With this order a failure leaves at worst a sweepable
        # orphan object, never a live row whose backing file is gone.
        try:
            deleted = await self.soft_delete_documents(
                document.organization_id, [document.id], user=user
            )
        except HTTPException:
            raise
        except Exception as e:
            raise FileStorageError(f"Failed to delete file: {str(e)}")
        if not deleted:
            # A concurrent delete won; its commit already released the quota.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
            )

        # Best-effort physical delete AFTER the commit. A failure here must NOT
        # roll back the committed soft-delete — log it as a recoverable orphan.
        try:
            # Blocking boto3/disk calls: worker thread (GOO-643 IS-1).
            await asyncio.to_thread(self.delete_physical_file, document)
        except Exception as delete_error:
            logger.warning(
                "Soft-deleted document %s but failed to remove its storage "
                "object (orphan, recoverable by a later sweep): %s",
                document.id,
                delete_error,
                exc_info=True,
            )

        # Reap the DO KB data source + Neo4j subgraph (best-effort, post-commit,
        # never blocks the delete) — same as documents.delete_document.
        await self._cleanup_satellites_on_delete(document, document_id, organization_id)

        return True

    async def _cleanup_satellites_on_delete(
        self, document: Document, document_id: str, organization_id: str
    ) -> None:
        """Best-effort removal of a deleted document's DO KB data source and
        Neo4j subgraph. Each step is failure-isolated: a KB/Neo4j outage during
        delete must never fail or block the user's delete (the Postgres rows are
        already gone). Failures are logged as recoverable drift."""
        # DO KB: unsync so the deleted doc stops surfacing in retrieval and stops
        # leaking storage. unsync_document_from_kb no-ops when DO_KB is off or the
        # doc has no data source, and never raises.
        try:
            if document.do_kb_data_source_uuid:
                from src.services.do_kb import unsync_document_from_kb

                await unsync_document_from_kb(self.db, document)
        except Exception:  # noqa: BLE001
            logger.warning(
                "do_kb cleanup on file delete failed",
                extra={"document_id": document_id},
                exc_info=True,
            )

        # Neo4j: reap this document's relationships then its now-orphaned entity
        # nodes (shared across docs — no blind DETACH DELETE), org-scoped. The KG
        # service is synchronous, so offload to a worker thread.
        await self.cleanup_deleted_document_graph(document_id, organization_id)

    async def lock_document_for_reprocessing(
        self,
        document_id,
        organization_id,
        user,
        *,
        not_found_detail: str = "Document not found",
        forbidden_detail: str = "Can only reprocess your own documents or require admin role",
    ):
        """Serialize reprocessing with claims, stage commits and deletion.

        The caller retains this document lock through its job-creation commit.
        Reject overlapping attempts instead of giving two jobs write authority.
        """
        document = (
            await self.db.execute(
                select(Document)
                .options(
                    load_only(
                        Document.id,
                        Document.organization_id,
                        Document.uploaded_by_user_id,
                        Document.processing_status,
                        Document.file_path,
                        Document.document_type,
                        Document.mime_type,
                        raiseload=True,
                    )
                )
                .where(
                    Document.id == document_id,
                    Document.organization_id == organization_id,
                    Document.is_deleted == False,
                )
                .with_for_update()
                .execution_options(populate_existing=True, autoflush=False)
            )
        ).scalar_one_or_none()
        if document is None:
            raise HTTPException(status_code=404, detail=not_found_detail)
        if document.uploaded_by_user_id != user.id and not user.has_permission(
            UserRole.ADMIN
        ):
            raise HTTPException(
                status_code=403,
                detail=forbidden_detail,
            )
        from src.models.processing import JobStatus, JobType, ProcessingJob

        active = (
            await self.db.execute(
                select(ProcessingJob.id)
                .where(
                    ProcessingJob.document_id == document.id,
                    ProcessingJob.organization_id == organization_id,
                    ProcessingJob.is_deleted == False,
                    ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                    ProcessingJob.status.in_(
                        (
                            JobStatus.PENDING,
                            JobStatus.QUEUED,
                            JobStatus.RUNNING,
                            JobStatus.RETRYING,
                        )
                    ),
                )
                .execution_options(autoflush=False)
                .limit(1)
            )
        ).first()
        if active is not None:
            raise HTTPException(
                status_code=409, detail="Document processing is already active"
            )
        return document

    async def cleanup_deleted_document_graph(
        self, document_id: str, organization_id: str
    ) -> bool:
        """Remove a deleted document's graph and persist its retryable outcome.

        No database lock is held during the provider call. Only the satellite
        status of the current, scoped, deleted row is updated afterwards.
        """
        import asyncio

        from src.services.knowledge_graph.knowledge_graph_service import (
            KnowledgeGraphService,
        )

        # Cleanup owns a separate transaction: rollback releases its read before
        # the provider call without expiring the request's response objects or
        # committing unrelated pending work in its session.
        async with AsyncSession(
            bind=self.db.bind, expire_on_commit=False
        ) as cleanup_db:
            try:
                document = (
                    (
                        await cleanup_db.execute(
                            select(Document)
                            .where(
                                Document.id == document_id,
                                Document.organization_id == organization_id,
                                Document.is_deleted == True,
                            )
                            .execution_options(populate_existing=True, autoflush=False)
                        )
                    )
                    .scalars()
                    .first()
                )
                if (
                    document is None
                    or (document.document_metadata or {}).get("graph_cleanup_requested")
                    is False
                ):
                    await cleanup_db.rollback()
                    return True
                await cleanup_db.rollback()
                cleanup_ok = True
                from datetime import datetime, timezone

                started = datetime.now(timezone.utc)
                try:
                    await asyncio.to_thread(
                        lambda: KnowledgeGraphService().delete_document_graph(
                            document_id, organization_id
                        )
                    )
                except Exception:  # noqa: BLE001
                    cleanup_ok = False
                    logger.warning(
                        "knowledge-graph cleanup on delete failed",
                        extra={"document_id": document_id},
                        exc_info=True,
                    )
                from src.services.documents.satellite_state import (
                    pending_writes,
                    retire_settled_writes,
                )

                current = (
                    await cleanup_db.execute(
                        select(Document)
                        .where(
                            Document.id == document_id,
                            Document.organization_id == organization_id,
                            Document.is_deleted == True,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True, autoflush=False)
                    )
                ).scalar_one_or_none()
                if (
                    current is not None
                    and (current.document_metadata or {}).get("graph_cleanup_requested")
                    is not False
                ):
                    if cleanup_ok:
                        retire_settled_writes(current, "graph", started)
                    current.neo4j_index_status = (
                        SatelliteSyncStatus.FAILED.value
                        if not cleanup_ok
                        else (
                            SatelliteSyncStatus.PENDING.value
                            if pending_writes(current, "graph")
                            else SatelliteSyncStatus.COMPLETED.value
                        )
                    )
                await cleanup_db.commit()
                return cleanup_ok
            except Exception:  # noqa: BLE001
                await cleanup_db.rollback()
                logger.warning(
                    "Could not record deleted-document graph cleanup outcome",
                    extra={"document_id": document_id},
                    exc_info=True,
                )
                return False

    async def get_file_stats(self, organization_id: str) -> Dict[str, Any]:
        """Get file statistics for organization"""
        from sqlalchemy import func

        # Total files by type
        files_by_type_stmt = (
            select(
                Document.document_type,
                func.count(Document.id).label("count"),
                func.sum(Document.file_size_bytes).label("total_size"),
            )
            .where(
                Document.organization_id == organization_id,
                Document.is_deleted == False,
            )
            .group_by(Document.document_type)
        )
        files_by_type_result = await self.db.execute(files_by_type_stmt)
        files_by_type = files_by_type_result.all()

        # Processing status distribution
        processing_stats_stmt = (
            select(Document.processing_status, func.count(Document.id).label("count"))
            .where(
                Document.organization_id == organization_id,
                Document.is_deleted == False,
            )
            .group_by(Document.processing_status)
        )
        processing_stats_result = await self.db.execute(processing_stats_stmt)
        processing_stats = processing_stats_result.all()

        return {
            "files_by_type": [
                {
                    "type": stat.document_type.value,
                    "count": stat.count,
                    "total_size_mb": (
                        stat.total_size / (1024 * 1024) if stat.total_size else 0
                    ),
                }
                for stat in files_by_type
            ],
            "processing_stats": [
                {"status": stat.processing_status.value, "count": stat.count}
                for stat in processing_stats
            ],
        }


def get_file_service(db: AsyncSession = Depends(get_db)) -> FileService:
    """Get file service instance"""
    return FileService(db)
