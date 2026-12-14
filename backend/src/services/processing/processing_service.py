"""
Multimodal processing pipeline service
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import get_db
from src.core.processing_error_policy import public_processing_error
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.entity import Entity, EntityType, ExtractionMethod
from src.models.processing import JobPriority, JobStatus, JobType, ProcessingJob
from src.services.documents.spreadsheet_ingestion_budget import (
    SpreadsheetExtractionError,
    SpreadsheetParserUnavailable,
    extract_bounded_spreadsheet_text,
)
from src.services.documents.text_ingestion_budget import (
    check_text_file_size,
    read_bounded_text_file,
)
from src.services.processing.audio_processing_service import AudioProcessingService
from src.services.processing.entity_extraction_service import EntityExtractionService
from src.services.processing.image_processing_service import ImageProcessingService
from src.services.processing.video_processing_service import VideoProcessingService

logger = logging.getLogger(__name__)

# NOTE: this module deliberately has NO module-level Celery app. It used to
# build its own Celery("rag_processing") here, and because Celery() defaults
# to set_as_current=True, importing this service mid-way through a task
# module's import stole `current_app` — every `@current_app.task` decorator
# and `current_app.conf.beat_schedule.update(...)` that ran afterwards landed
# on the duplicate app instead of the real one. Task execution survived
# (Celery's global pending-task registry binds tasks to every app on
# finalize) but the beat entries did not: cleanup-old-jobs and
# cleanup-old-evaluations lived only on the duplicate app's conf, which no
# beat process reads, so those schedules silently never ran. The shared app
# is imported lazily inside queue_processing_job (module-level would cycle
# through src.tasks.__init__ → processing_tasks → this module).

# job_type -> (registered task name, queue) for the document pipeline stages.
_PIPELINE_TASK_ROUTES: Dict[JobType, Tuple[str, str]] = {
    JobType.DOCUMENT_INGESTION: ("process_document_ingestion", "document_processing"),
    JobType.TEXT_EXTRACTION: ("extract_text_content", "text_processing"),
    JobType.EMBEDDING_GENERATION: ("generate_embeddings", "vector_processing"),
    JobType.ENTITY_EXTRACTION: ("extract_entities", "entity_processing"),
    JobType.GRAPH_INDEXING: ("index_in_graph", "graph_processing"),
}

# Knowledge-graph jobs reuse pipeline job types but belong to their own tasks,
# keyed by parameters["operation"] exactly as their origin sites dispatch them
# (api/search/knowledge_graph.py, api/research/projects.py; the lost-job
# reconciler in src/tasks/reconcile_jobs.py re-drives the extraction one the
# same way). The generic ``extract_entities`` task reads
# parameters["document_id"] and cannot run a KG extraction job.
_KG_MERGE_OPERATION = "entity_merge"
_KG_EXTRACTION_OPERATION = "document_entity_extraction"
_KG_TASK_ROUTES: Dict[str, Tuple[str, str]] = {
    _KG_MERGE_OPERATION: ("kg_merge_entities_job", "graph_processing"),
    _KG_EXTRACTION_OPERATION: ("kg_extract_entities_job", "entity_processing"),
}


def resolve_task_route(job: ProcessingJob) -> Optional[Tuple[str, str]]:
    """Return the (task name, queue) a job must be published to, or None.

    The route derives from the job type and, for job types shared with the
    knowledge graph, from ``parameters["operation"]``: a BATCH_PROCESSING job is
    only routable as a KG entity merge, and an ENTITY_EXTRACTION job goes to the
    KG extraction task when its origin site tagged it (or when it carries only
    ``document_ids``, which the generic task cannot read).
    """
    parameters = job.parameters or {}
    operation = parameters.get("operation")
    if job.job_type == JobType.BATCH_PROCESSING:
        if operation == _KG_MERGE_OPERATION:
            return _KG_TASK_ROUTES[_KG_MERGE_OPERATION]
        return None
    if job.job_type == JobType.ENTITY_EXTRACTION:
        kg_shaped = "document_ids" in parameters and "document_id" not in parameters
        if operation == _KG_EXTRACTION_OPERATION or kg_shaped:
            return _KG_TASK_ROUTES[_KG_EXTRACTION_OPERATION]
    return _PIPELINE_TASK_ROUTES.get(job.job_type)


class ProcessingPipeline:
    """Main processing pipeline for multimodal documents"""

    def __init__(self, db: AsyncSession):
        # NOTE: db-touching methods (process_document, queue_processing_job,
        # get_processing_status, retry_failed_jobs) require an AsyncSession.
        # Celery tasks construct this class with a sync Session but only call
        # the extraction methods, which never touch self.db.
        # Import lazily to avoid circular import through src.services.documents.__init__
        from src.services.documents.file_service import FileService

        self.db = db
        self.file_service = FileService(db)

    # The extractors are built on first use, not in __init__. Building
    # EntityExtractionService loads spaCy and AudioProcessingService tries to
    # load Whisper; the API routes (process/status/retry, via
    # get_processing_service) never call an extractor, so eager construction
    # loaded both models on the event loop for every request (GOO-642/IS2B-1).
    @cached_property
    def entity_extractor(self) -> EntityExtractionService:
        return EntityExtractionService()

    @cached_property
    def image_processor(self) -> ImageProcessingService:
        return ImageProcessingService()

    @cached_property
    def audio_processor(self) -> AudioProcessingService:
        return AudioProcessingService()

    @cached_property
    def video_processor(self) -> VideoProcessingService:
        return VideoProcessingService()

    async def process_document(
        self,
        document_id: str,
        user_id: str,
        organization_id: Optional[str] = None,
        is_admin: bool = False,
        trigger_batch_capability_hash: Optional[str] = None,
    ) -> ProcessingJob:
        """Start processing for a document.

        ``organization_id`` scopes the lookup to the caller's tenant — without
        it any authenticated user could start (and create a job against)
        another org's document by id.
        """
        conditions = [Document.id == document_id, Document.is_deleted == False]
        if organization_id is not None:
            conditions.append(Document.organization_id == organization_id)
        stmt = select(Document).where(*conditions).with_for_update()
        result = await self.db.execute(stmt)
        document = result.scalar_one_or_none()

        if not document:
            raise ValueError(f"Document {document_id} not found")

        if str(document.uploaded_by_user_id) != user_id and not is_admin:
            raise ValueError(f"Document {document_id} not found")

        if trigger_batch_capability_hash is not None:
            # The Document row lock serializes starts for this document. The
            # binding is committed with the job, so a lost response or failed
            # Redis bind can recover its original job without another publish.
            previous = await self.db.scalar(
                select(ProcessingJob)
                .where(
                    ProcessingJob.document_id == document.id,
                    ProcessingJob.organization_id == document.organization_id,
                    ProcessingJob.is_deleted == False,
                    ProcessingJob.parameters[
                        "trigger_batch_capability_hash"
                    ].as_string()
                    == trigger_batch_capability_hash,
                )
                .order_by(ProcessingJob.created_at.desc())
                .limit(1)
            )
            if previous is not None:
                await self.db.commit()
                return previous

        if document.processing_status not in [
            ProcessingStatus.PENDING,
            ProcessingStatus.FAILED,
        ]:
            raise ValueError(f"Document {document_id} is not in a processable state")

        if document.processing_status == ProcessingStatus.PROCESSING:
            raise ValueError(f"Document {document_id} is already being processed")

        # The document row lock serializes starts across distinct Trigger
        # capabilities and direct requests. A queued job may exist while the
        # document still says PENDING or FAILED, before a worker claims it.
        active_job_id = await self.db.scalar(
            select(ProcessingJob.id)
            .where(
                ProcessingJob.document_id == document.id,
                ProcessingJob.organization_id == document.organization_id,
                ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                ProcessingJob.is_deleted == False,
                ProcessingJob.status.in_(
                    (
                        JobStatus.PENDING,
                        JobStatus.QUEUED,
                        JobStatus.RUNNING,
                        JobStatus.RETRYING,
                    )
                ),
            )
            .limit(1)
        )
        if active_job_id is not None:
            raise ValueError(f"Document {document_id} already has an active job")

        # Create processing job
        job = ProcessingJob(
            job_type=JobType.DOCUMENT_INGESTION,
            priority=JobPriority.NORMAL,
            status=JobStatus.PENDING,
            document_id=document_id,
            organization_id=document.organization_id,
            created_by_user_id=user_id,
            parameters={
                "document_id": document_id,
                "document_type": document.document_type.value,
                "file_path": document.file_path,
                **(
                    {"trigger_batch_capability_hash": trigger_batch_capability_hash}
                    if trigger_batch_capability_hash is not None
                    else {}
                ),
            },
        )

        self.db.add(job)
        await self.db.commit()
        await self.db.refresh(job)

        # Queue the job
        await self.queue_processing_job(job.id)

        return job

    async def queue_processing_job(self, job_id: str) -> bool:
        """Reserve a fresh attempt durably before publishing it to the broker.

        A reservation identifies an attempt, not proof of delivery. If the
        producer dies before sending, the stuck-job sweeper fails the queued
        row. Publication must never write QUEUED over a worker's newer state.
        Callers commit input rows first; expected no-ops complete the read-only
        transaction so the request's expire_on_commit=False objects stay usable.

        Returns True only when the task was handed to the broker. A job with no
        task to run (see ``resolve_task_route``) is marked FAILED with the
        reason rather than left PENDING/RETRYING for the stuck-job sweeper.
        """
        # Lazy: see module-level NOTE — a top-level import cycles through
        # src.tasks.__init__ back into this module.
        from src.tasks.celery_app import celery_app

        try:
            result = await self.db.execute(
                select(ProcessingJob)
                .where(ProcessingJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True, autoflush=False)
            )
            job = result.scalar_one_or_none()
            if job is None:
                logger.error("Job %s not found", job_id)
                await self.db.commit()
                return False
            if (
                job.is_deleted
                or job.status not in (JobStatus.PENDING, JobStatus.RETRYING)
                or (job.status == JobStatus.PENDING and job.celery_task_id is not None)
            ):
                await self.db.commit()
                return False

            route = resolve_task_route(job)
            if route is None:
                operation = (job.parameters or {}).get("operation")
                job_type = job.job_type.value if job.job_type else None
                logger.error(
                    "Job %s has no Celery task for job_type=%s operation=%r",
                    job_id,
                    job_type,
                    operation,
                )
                job.fail_job(
                    f"No Celery task routes job_type={job_type} "
                    f"operation={operation!r}; the job cannot be dispatched",
                    error_type="UnroutableJob",
                )
                await self.db.commit()
                return False

            task_name, queue = route
            task_id = str(uuid.uuid4())
            document_id, organization_id = job.document_id, job.organization_id
            job.celery_task_id = task_id
            job.queue_job(queue)
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        try:
            # No database lock or trailing lifecycle write spans publication.
            celery_app.send_task(task_name, args=[job_id], queue=queue, task_id=task_id)
            logger.info("Published job %s with task ID %s", job_id, task_id)
            return True
        except Exception as e:
            logger.error("Failed to queue job %s: %s", job_id, e)
            # A broker can accept the message and still raise. Reload rather
            # than trusting the reservation's now-stale identity-map object.
            # Document -> ProcessingJob matches lifecycle mutation lock order.
            try:
                document = None
                if document_id:
                    doc_result = await self.db.execute(
                        select(Document)
                        .where(
                            Document.id == document_id,
                            Document.organization_id == organization_id,
                            Document.is_deleted == False,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True, autoflush=False)
                    )
                    document = doc_result.scalar_one_or_none()
                result = await self.db.execute(
                    select(ProcessingJob)
                    .where(
                        ProcessingJob.id == job_id,
                        ProcessingJob.organization_id == organization_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True, autoflush=False)
                )
                job = result.scalar_one_or_none()
                if (
                    job is None
                    or job.is_deleted
                    or job.status != JobStatus.QUEUED
                    or job.celery_task_id != task_id
                ):
                    await self.db.commit()
                    return False
                job.fail_job(f"Failed to queue job: {e}")
                if document and document.processing_status in (
                    ProcessingStatus.PENDING,
                    ProcessingStatus.RETRYING,
                ):
                    active_attempt = await self.db.execute(
                        select(ProcessingJob.id)
                        .where(
                            ProcessingJob.document_id == document_id,
                            ProcessingJob.organization_id == organization_id,
                            ProcessingJob.id != job_id,
                            ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
                            ProcessingJob.is_deleted == False,
                            ProcessingJob.status.in_(
                                (
                                    JobStatus.PENDING,
                                    JobStatus.QUEUED,
                                    JobStatus.RUNNING,
                                    JobStatus.RETRYING,
                                )
                            ),
                        )
                        .limit(1)
                        .execution_options(autoflush=False)
                    )
                    if active_attempt.scalar_one_or_none() is None:
                        document.processing_status = ProcessingStatus.FAILED
                        document.processing_error = f"Failed to queue: {e}"
                await self.db.commit()
                return False
            except Exception:
                await self.db.rollback()
                raise

    async def process_text_extraction(self, document: Document) -> Dict[str, Any]:
        """Extract text content from document"""
        from src.services.documents.storage_utils import local_file_for_document

        try:
            # The stored size is written by the upload path; reject before
            # cloud download. S3 TEXT also enforces the cap while streaming.
            if document.document_type == DocumentType.TEXT:
                check_text_file_size(document.file_size_bytes)

            with local_file_for_document(document) as file_path:
                if document.document_type == DocumentType.TEXT:
                    text = self._extract_text_from_text_file(file_path)
                elif document.document_type == DocumentType.PDF:
                    text = self._extract_text_from_pdf(file_path)
                elif document.document_type == DocumentType.SPREADSHEET:
                    text = self._extract_text_from_spreadsheet(file_path)
                elif document.document_type == DocumentType.PRESENTATION:
                    text = self._extract_text_from_presentation(file_path)
                elif document.document_type == DocumentType.IMAGE:
                    text = await self._extract_text_from_image(document)
                elif document.document_type == DocumentType.AUDIO:
                    text = await self._extract_text_from_audio(document)
                elif document.document_type == DocumentType.VIDEO:
                    text = await self._extract_text_from_video(document)
                else:
                    text = ""

            # Generate summary using AI
            summary = await self._generate_text_summary(text) if text else ""

            # Assess text quality
            quality_assessment = (
                self._assess_text_quality(text)
                if text
                else {
                    "quality_score": 0.0,
                    "is_readable": False,
                    "language": "unknown",
                    "word_count": 0,
                    "sentence_count": 0,
                    "has_meaningful_content": False,
                }
            )

            return {
                "text_content": text,
                "summary": summary,
                "word_count": len(text.split()) if text else 0,
                "character_count": len(text) if text else 0,
                "quality_score": quality_assessment["quality_score"],
                "language": quality_assessment["language"],
                "is_readable": quality_assessment["is_readable"],
                "has_meaningful_content": quality_assessment["has_meaningful_content"],
            }

        except SpreadsheetExtractionError:
            # A rejected workbook must fail ingestion, not complete as empty
            # searchable content after a parser or budget failure.
            raise
        except Exception as e:
            logger.error(f"Text extraction failed for document {document.id}: {str(e)}")
            raise

    def _extract_text_from_text_file(self, file_path: str) -> str:
        """Extract text from plain text file"""
        return read_bounded_text_file(file_path, allow_latin1=True)

    def _extract_text_from_pdf(self, file_path: str) -> str:
        """Extract text from PDF file with OCR fallback"""
        try:
            import io

            import fitz  # PyMuPDF
            import pytesseract
            from PIL import Image

            from src.services.processing import pdf_lock

            # PyMuPDF is not thread-safe: every fitz call holds the
            # process-wide lock (GOO-695). OCR runs outside it, so a slow
            # page does not stall every other PDF path.
            def _ocr(img_data: bytes) -> str:
                return pytesseract.image_to_string(Image.open(io.BytesIO(img_data)))

            # First attempt: Extract text directly
            text = []
            try:
                with pdf_lock.PYMUPDF_LOCK:
                    doc = fitz.open(file_path)
                    page_count = len(doc)
                try:
                    for page_num in range(page_count):
                        with pdf_lock.PYMUPDF_LOCK:
                            page = doc.load_page(page_num)
                            page_text = page.get_text()
                            # If no text found, render the page for OCR
                            img_data = (
                                None
                                if page_text.strip()
                                else page.get_pixmap().tobytes("png")
                            )

                        if img_data is None:
                            cleaned = self._clean_extracted_text(page_text)
                            text.append(f"[Page {page_num + 1}]\n{cleaned}")
                        else:
                            ocr_text = _ocr(img_data)
                            if ocr_text.strip():
                                cleaned = self._clean_extracted_text(ocr_text)
                                text.append(f"[Page {page_num + 1}]\n{cleaned}")
                finally:
                    with pdf_lock.PYMUPDF_LOCK:
                        doc.close()

            except Exception as pdf_error:
                logger.warning(
                    f"Direct PDF extraction failed, trying OCR: {str(pdf_error)}"
                )
                # Fallback: Convert all pages to images and OCR them
                with pdf_lock.PYMUPDF_LOCK:
                    doc = fitz.open(file_path)
                    page_count = len(doc)
                try:
                    for page_num in range(page_count):
                        with pdf_lock.PYMUPDF_LOCK:
                            page = doc.load_page(page_num)
                            img_data = page.get_pixmap().tobytes("png")
                        ocr_text = _ocr(img_data)
                        if ocr_text.strip():
                            cleaned = self._clean_extracted_text(ocr_text)
                            text.append(f"[Page {page_num + 1}]\n{cleaned}")
                finally:
                    with pdf_lock.PYMUPDF_LOCK:
                        doc.close()

            extracted_text = "\n\n".join(text)

            # Post-process and clean the text
            if extracted_text:
                logger.info(
                    f"Successfully extracted {len(extracted_text)} characters from PDF"
                )

            return extracted_text

        except Exception as e:
            logger.error(f"PDF extraction failed completely: {str(e)}")
            return ""

    def _clean_extracted_text(self, text: str) -> str:
        """Clean and preprocess extracted text"""
        try:
            import re

            # Remove excessive whitespace
            text = re.sub(r"\s+", " ", text)

            # Remove common PDF artifacts
            text = re.sub(r"\f", "\n", text)  # Form feeds
            text = re.sub(
                r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", "", text
            )  # Control characters

            # Fix common OCR errors
            text = re.sub(r"\|", "I", text)  # Vertical bars to I
            # Normalize line breaks
            text = re.sub(
                r"\n\s*\n", "\n\n", text
            )  # Multiple empty lines to double newline
            text = re.sub(r"\n{3,}", "\n\n", text)  # More than 2 newlines to 2

            # Strip leading/trailing whitespace
            text = text.strip()

            return text

        except Exception as e:
            logger.warning(f"Text cleaning failed: {str(e)}")
            return text

    def _assess_text_quality(self, text: str) -> Dict[str, Any]:
        """Assess the quality of extracted text"""
        try:
            import re

            if not text or len(text.strip()) < 10:
                return {
                    "quality_score": 0.0,
                    "word_count": 0,
                    "character_count": 0,
                    "has_meaningful_text": False,
                    "language": "unknown",
                    "language_detected": "unknown",
                    "is_readable": False,
                    "has_meaningful_content": False,
                    "sentence_count": 0,
                }

            # Basic metrics
            word_count = len(text.split())
            char_count = len(text)

            # Check for meaningful content (not just random characters)
            meaningful_words = 0
            common_words = [
                "the",
                "and",
                "or",
                "but",
                "in",
                "on",
                "at",
                "to",
                "for",
                "of",
                "with",
                "by",
            ]
            words = text.lower().split()

            for word in words:
                if len(word) > 2 and word in common_words:
                    meaningful_words += 1

            # Simple language detection (character patterns)
            has_english_chars = bool(re.search(r"[a-zA-Z]", text))
            has_numbers = bool(re.search(r"\d", text))
            has_punctuation = bool(re.search(r"[.,!?;:]", text))

            # Calculate quality score
            quality_score = 0.0
            if word_count > 0:
                quality_score += 0.3  # Has words
            if meaningful_words > 0:
                quality_score += 0.3  # Has meaningful words
            if has_english_chars:
                quality_score += 0.2  # Has English characters
            if has_punctuation:
                quality_score += 0.1  # Has punctuation
            if has_numbers:
                quality_score += 0.1  # Has numbers

            # Detect if it's likely English
            language = (
                "english" if has_english_chars and meaningful_words > 0 else "unknown"
            )

            return {
                "quality_score": min(1.0, quality_score),
                "word_count": word_count,
                "character_count": char_count,
                "has_meaningful_text": meaningful_words > 0,
                "language": language,
                "language_detected": language,  # Keep for backward compatibility
                "is_readable": meaningful_words > 0,
                "has_meaningful_content": meaningful_words > 0,
                "sentence_count": len(text.split(".")) if text else 0,
            }

        except Exception as e:
            logger.warning(f"Text quality assessment failed: {str(e)}")
            return {
                "quality_score": 0.0,
                "word_count": 0,
                "character_count": 0,
                "has_meaningful_text": False,
                "language": "unknown",
                "language_detected": "unknown",
                "is_readable": False,
                "has_meaningful_content": False,
                "sentence_count": 0,
            }

    def _extract_text_from_spreadsheet(self, file_path: str) -> str:
        """Extract text from spreadsheet file"""
        try:
            return extract_bounded_spreadsheet_text(file_path)
        except SpreadsheetParserUnavailable:
            logger.warning("Read-only spreadsheet parser is unavailable")
            return ""

    def _extract_text_from_presentation(self, file_path: str) -> str:
        """Extract text from presentation file"""
        try:
            from pptx import Presentation

            prs = Presentation(file_path)
            text = []
            for slide in prs.slides:
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        text.append(shape.text)
            return "\n".join(text)
        except Exception as e:
            logger.error(f"Presentation extraction failed: {str(e)}")
            return ""

    async def _extract_text_from_image(self, document: Document) -> str:
        """Extract text from image using enhanced image processing"""
        try:
            # Use the enhanced image processing service
            image_results = self.image_processor.process_image(document.file_path)

            # Store image analysis results in document metadata
            document.add_metadata("image_analysis", image_results["image_analysis"])
            document.add_metadata("color_analysis", image_results["color_analysis"])
            document.add_metadata("face_analysis", image_results["face_analysis"])
            document.add_metadata("image_quality", image_results["quality_score"])

            # Return extracted text for further processing
            return image_results["ocr_text"]

        except Exception as e:
            logger.error(
                f"Enhanced image processing failed for document {document.id}: {str(e)}"
            )
            return ""

    async def _extract_text_from_audio(self, document: Document) -> str:
        """Extract text from audio using enhanced speech recognition"""
        try:
            # Use the enhanced audio processing service
            audio_results = self.audio_processor.process_audio(document.file_path)

            # Store audio analysis results in document metadata
            document.add_metadata("audio_metadata", audio_results["metadata"])
            document.add_metadata("audio_quality", audio_results["quality_analysis"])
            document.add_metadata(
                "transcription_info",
                {
                    "language": audio_results["transcription"]["language"],
                    "confidence": audio_results["transcription"]["confidence"],
                    "word_count": audio_results["transcription"]["word_count"],
                },
            )

            # Return extracted text for further processing
            return audio_results["transcription"]["text"]

        except Exception as e:
            logger.error(
                f"Enhanced audio processing failed for document {document.id}: {str(e)}"
            )
            return ""

    async def _extract_text_from_video(self, document: Document) -> str:
        """Extract text from video using enhanced video processing"""
        try:
            # Use the enhanced video processing service
            video_results = self.video_processor.process_video(document.file_path)

            # Store video analysis results in document metadata
            document.add_metadata("video_metadata", video_results["metadata"])
            document.add_metadata("video_quality", video_results["quality_analysis"])
            document.add_metadata("video_content", video_results["content_analysis"])

            # Store audio transcription results if available
            if video_results.get("audio_transcription"):
                transcription = video_results["audio_transcription"]
                document.add_metadata(
                    "audio_transcription",
                    {
                        "text": transcription.get("text", ""),
                        "language": transcription.get("language", "unknown"),
                        "confidence": transcription.get("confidence", 0.0),
                        "word_count": transcription.get("word_count", 0),
                    },
                )

            # Store keyframe information if available
            if video_results.get("keyframes"):
                document.add_metadata(
                    "video_keyframes",
                    {
                        "count": len(video_results["keyframes"]),
                        "analysis": video_results["keyframes"],
                    },
                )

            # Return extracted audio text for further processing
            if video_results.get("audio_transcription", {}).get("text"):
                return video_results["audio_transcription"]["text"]

            return ""

        except Exception as e:
            logger.error(
                f"Enhanced video processing failed for document {document.id}: {str(e)}"
            )
            return ""

    async def _generate_text_summary(self, text: str) -> str:
        """Generate summary of text using AI"""
        try:
            # This would integrate with OpenAI or another LLM
            # For now, return a simple summary
            if len(text) < 100:
                return text

            # Simple extractive summary (first few sentences)
            sentences = text.split(".")
            summary_sentences = sentences[:3]  # First 3 sentences
            return ". ".join(summary_sentences).strip() + "."

        except Exception as e:
            logger.error(f"Summary generation failed: {str(e)}")
            return ""

    async def process_entity_extraction(
        self, document: Document, text: str
    ) -> Optional[List[Entity]]:
        """Extract entities from text using enhanced entity extraction service.

        Returns ``None`` when extraction errored, so the caller keeps the
        document's existing entities instead of replacing them with nothing.
        A failure to build the extractor (spaCy load) is not caught: it fails
        the task, as it did when the extractor was built in ``__init__``.
        """
        extractor = self.entity_extractor
        try:
            entities = extractor.extract_entities_from_text(document, text)

            # Get statistics about extracted entities
            stats = extractor.get_entity_statistics(entities)
            logger.info(f"Entity extraction stats for document {document.id}: {stats}")

            return entities

        except Exception as e:
            logger.error(
                f"Entity extraction failed for document {document.id}: {str(e)}"
            )
            return None

    async def process_embedding_generation(self, document: Document, text: str) -> str:
        """Generate embeddings for document text using Azure OpenAI"""
        try:
            from src.services.infrastructure.azure_openai_service import (
                azure_openai_service,
            )

            # Check if Azure OpenAI embedding service is available
            if not azure_openai_service.is_embedding_available():
                logger.error("Azure OpenAI embedding service is not available")
                return None

            # Split text into chunks (Azure OpenAI has token limits)
            # Split text into chunks (Azure OpenAI has token limits)
            chunk_size = 8000  # characters (roughly ~2000 tokens)
            overlap = 1600  # 20% overlap

            chunks = []
            if len(text) <= chunk_size:
                chunks = [text]
            else:
                stride = chunk_size - overlap
                for i in range(0, len(text), stride):
                    chunk = text[i : i + chunk_size]
                    if chunk.strip():
                        chunks.append(chunk)

            # Generate embeddings for each chunk using Azure OpenAI
            embeddings = []
            chunk_texts = []
            for chunk in chunks:
                if chunk.strip():
                    try:
                        # Get embedding from Azure OpenAI
                        chunk_embeddings = await azure_openai_service.get_embeddings(
                            [chunk]
                        )
                        if chunk_embeddings and len(chunk_embeddings) > 0:
                            embeddings.append(chunk_embeddings[0])
                            chunk_texts.append(chunk)
                    except Exception as e:
                        logger.error(f"Failed to get embedding for chunk: {str(e)}")
                        continue

            # DEPRECATED: Qdrant was the vector store here, but it has been
            # dropped in favor of DO KB (DigitalOcean Knowledge Base). Documents
            # now reach retrieval via sync_document_to_kb, called from the
            # ingestion tasks (see tasks/processing_tasks.py). This method no
            # longer persists embeddings anywhere; the Qdrant write was removed
            # so it cannot fail against the absent backend. Kept as a no-op to
            # avoid breaking remaining callers.
            if embeddings:
                logger.debug(
                    "process_embedding_generation is a no-op for document %s; "
                    "DO KB sync owns indexing now",
                    document.id,
                )
            else:
                logger.warning(f"No embeddings generated for document {document.id}")
            return None

        except Exception as e:
            logger.error(
                f"Embedding generation failed for document {document.id}: {str(e)}"
            )
            return None

    async def get_processing_status(self, document_id: str) -> Dict[str, Any]:
        """Get processing status for a document"""
        doc_result = await self.db.execute(
            select(Document).where(Document.id == document_id)
        )
        document = doc_result.scalar_one_or_none()

        if not document:
            return {"error": "Document not found"}

        # Get processing jobs
        jobs_result = await self.db.execute(
            select(ProcessingJob)
            .where(ProcessingJob.document_id == document_id)
            .order_by(ProcessingJob.created_at.desc())
        )
        jobs = jobs_result.scalars().all()

        return {
            "document_id": document_id,
            "processing_status": document.processing_status.value,
            "is_embedded": document.is_embedded,
            "is_indexed": document.is_indexed,
            "processing_error": public_processing_error(document.processing_error),
            "jobs": [job.to_dict() for job in jobs],
        }

    async def retry_failed_jobs(self, organization_id: str = None) -> int:
        """Retry failed processing jobs; returns how many were re-dispatched."""
        stmt = select(ProcessingJob).where(
            ProcessingJob.status == JobStatus.FAILED,
            ProcessingJob.retry_count < ProcessingJob.max_retries,
        )

        if organization_id:
            stmt = stmt.where(ProcessingJob.organization_id == organization_id)

        failed_jobs = (await self.db.execute(stmt)).scalars().all()
        retried_count = 0

        for job in failed_jobs:
            if job.can_retry:
                job.retry_job()
                await self.db.commit()
                if await self.queue_processing_job(job.id):
                    retried_count += 1

        return retried_count


def get_processing_service(db: AsyncSession = Depends(get_db)) -> ProcessingPipeline:
    """Get processing service instance"""
    return ProcessingPipeline(db)
