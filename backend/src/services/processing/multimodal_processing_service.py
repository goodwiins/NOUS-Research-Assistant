"""
Multimodal Processing Service with async pipeline for OCR, transcription, and AI analysis
"""

import asyncio
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

from sqlalchemy.orm import Session

# OCR and document processing
try:
    import fitz  # PyMuPDF
    import pdfplumber
    import pytesseract

    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False

# Image processing. cv2 is only looked up here and imported on first use by
# ``_load_cv2`` (GOO-1181), so these flags mean "installed". An install that
# fails to import, with any error, makes the steps report "not available".
try:
    import numpy as np
    from PIL import Image

    IMAGE_PROCESSING_AVAILABLE = find_spec("cv2") is not None
except ImportError:
    IMAGE_PROCESSING_AVAILABLE = False

# Audio processing
try:
    import librosa
    import whisper

    AUDIO_PROCESSING_AVAILABLE = True
except ImportError:
    AUDIO_PROCESSING_AVAILABLE = False

# Video processing
try:
    import ffmpeg

    VIDEO_PROCESSING_AVAILABLE = find_spec("cv2") is not None
except ImportError:
    VIDEO_PROCESSING_AVAILABLE = False

# AI processing
try:
    import anthropic
    import openai

    AI_PROCESSING_AVAILABLE = True
except ImportError:
    AI_PROCESSING_AVAILABLE = False

from fastapi import Depends

from src.core.config import settings
from src.core.database import get_db
from src.models.document import Document, DocumentType, ProcessingStatus
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.services.documents.storage_utils import local_file_for_document
from src.services.embedding.embedding_service import EmbeddingService
from src.services.processing import pdf_lock
from src.services.processing.entity_extraction_service import EntityExtractionService
from src.shared.enums import SatelliteSyncStatus

logger = logging.getLogger(__name__)


@lru_cache(maxsize=None)
def _warn_cv2_import_failed(error_type: str) -> None:
    """Log an unusable cv2 install once per process."""
    logger.warning("cv2 failed to import (%s)", error_type)


def _load_cv2() -> Any:
    """Import cv2 on first use; None when it is missing or fails to import."""
    try:
        import cv2
    except Exception as exc:
        _warn_cv2_import_failed(type(exc).__name__)
        return None
    return cv2


_entity_service_lock = threading.Lock()
_entity_service_instance: Optional[EntityExtractionService] = None


def _shared_entity_service() -> EntityExtractionService:
    """One EntityExtractionService (one loaded spaCy model) per process.

    Blocking; call it via ``asyncio.to_thread``. A failed load is not cached,
    so the next document tries again.
    """
    global _entity_service_instance
    with _entity_service_lock:
        if _entity_service_instance is None:
            _entity_service_instance = EntityExtractionService()
        return _entity_service_instance


_PAGE_MARKER_RE = re.compile(r"\[Page \d+\]")
_NEEDS_TEXT = frozenset({DocumentType.PDF, DocumentType.IMAGE})
_NO_TEXT_ERROR = "No text could be extracted from this document"
# Fixed messages for steps that catch their own errors: these land in
# processing_results and job.result, which the API returns.
_KG_ENTITY_ERROR = "Could not store an entity in the knowledge graph"
_KG_RELATIONSHIP_ERROR = "Could not store a relationship in the knowledge graph"
_KG_EXTRACTION_ERROR = "Could not extract relationships"
_KG_STORAGE_ERROR = "Knowledge graph storage failed"
_QUALITY_ERROR = "Quality assessment failed"
# Step outputs that can carry a PDF's or image's text (step name -> key).
_TEXT_OUTPUTS = (
    ("pdf_processing", "text_content"),
    ("ocr_extraction", "ocr_text"),
    ("image_ocr", "extracted_text"),
)


def _usable_text(text: Optional[str]) -> bool:
    """True when ``text`` has content beyond ``[Page N]`` markers."""
    return bool(text) and bool(_PAGE_MARKER_RE.sub("", text or "").strip())


def _extracted_text(results: Dict[str, Any]) -> Optional[str]:
    for step, key in _TEXT_OUTPUTS:
        text = (results.get(step) or {}).get(key)
        if isinstance(text, str) and _usable_text(text):
            return text
    return None


class KnowledgeGraphStorageFailed(Exception):
    """The KG step failed (GOO-743). Raised with ``_KG_STORAGE_ERROR`` only:
    the pipeline turns it into the step's warning, and the cause is logged
    where it happened."""


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    # The type name, never repr/str: those can carry document text or paths.
    return f"<{type(value).__name__}>"


def _json_safe(results: Dict[str, Any]) -> Dict[str, Any]:
    """``results`` as plain JSON. They are stored in ``document_metadata`` and
    ``job.result``; an object the JSON column rejects fails the commit and
    would strand the document in PROCESSING (GOO-743)."""
    return cast(Dict[str, Any], json.loads(json.dumps(results, default=_json_default)))


def _failed_run(errors: List[str], warnings: List[str]) -> Dict[str, Any]:
    """What a crashed run stores in place of the previous run's results."""
    return {"success": False, "errors": list(errors), "warnings": list(warnings)}


def _try_fail_job(job: Any, error_msg: str, document_id: Any) -> bool:
    """Mark ``job`` FAILED; on error, log a safe class and return False (GOO-776).

    The caller is already handling a failure: a ``fail_job`` exception must not
    replace that original error. The caller raises a stable failure message.
    """
    try:
        job.fail_job(error_msg)
    except Exception as fail_exc:
        logger.error(
            "fail_job raised while recording the failure of document %s (%s)",
            document_id,
            type(fail_exc).__name__,
        )
        return False
    return True


def _record_warnings(document: Document, warnings: List[str], partial: bool) -> None:
    """Write this run's warnings, replacing any earlier run's. ``partial`` is
    set only for a document that completed with warnings."""
    warnings = list(warnings)
    document.add_metadata("processing_warnings", warnings)
    document.add_metadata("processing_partial", bool(partial and warnings))


def _entity_span(properties: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """Character span of an entity: spaCy entities carry ``start_char`` /
    ``end_char``, the regex ones ``start`` / ``end``."""
    props = properties or {}
    return {
        "start": int(props.get("start_char", props.get("start", 0)) or 0),
        "end": int(props.get("end_char", props.get("end", 0)) or 0),
    }


class ProcessingStep:
    """Represents a processing step in the pipeline"""

    def __init__(self, name: str, function: callable, required: bool = True):
        self.name = name
        self.function = function
        self.required = required
        self.start_time = None
        self.end_time = None
        self.success = False
        self.error_message = None


class MultimodalProcessingService:
    """Service for processing multimodal documents with async pipeline"""

    def __init__(self, db: Session):
        self.db = db
        self.upload_dir = Path(settings.UPLOAD_DIR)
        self.processed_dir = self.upload_dir / "processed"
        self.processed_dir.mkdir(parents=True, exist_ok=True)

        # Initialize AI clients
        self.openai_client = None
        self.anthropic_client = None

        if settings.OPENAI_API_KEY and AI_PROCESSING_AVAILABLE:
            openai.api_key = settings.OPENAI_API_KEY
            self.openai_client = openai

        if settings.ANTHROPIC_API_KEY and AI_PROCESSING_AVAILABLE:
            self.anthropic_client = anthropic.Anthropic(
                api_key=settings.ANTHROPIC_API_KEY
            )

        # Initialize AI models
        self.whisper_model = None
        if AUDIO_PROCESSING_AVAILABLE:
            try:
                self.whisper_model = whisper.load_model("base")
            except Exception as e:
                logger.warning(f"Failed to load Whisper model: {str(e)}")

        # Initialize processing services
        self.entity_service = None
        self.embedding_service = None

    async def process_document(
        self, document: Document, job: ProcessingJob, upload_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Main processing pipeline for multimodal documents
        """
        start_time = time.time()
        # Read while the session is healthy: after a failed flush, reading an
        # expired attribute raises PendingRollbackError (GOO-743).
        document_id = getattr(document, "id", "?")
        processing_results = {
            "text_extraction": {},
            "entity_extraction": {},
            "embedding_generation": {},
            "ai_analysis": {},
            "quality_assessment": {},
            "processing_time": 0,
            "success": False,
            # Required-step failures: the document and the job fail.
            "errors": [],
            # Optional-step failures: recorded and surfaced, never fatal.
            "warnings": [],
        }

        try:
            # Update job status
            job.start_job()
            job.update_progress("Starting document processing", 10.0)
            self.db.commit()

            # Define processing pipeline based on document type
            processing_steps = self.get_processing_pipeline(document.document_type)

            # Execute processing pipeline
            for i, step in enumerate(processing_steps):
                try:
                    step.start_time = time.time()
                    progress_percentage = 10.0 + (i * 80.0 / len(processing_steps))

                    job.update_progress(f"Executing: {step.name}", progress_percentage)
                    self.db.commit()

                    # Execute step
                    result = await step.function(document, job)

                    step.success = True
                    step.end_time = time.time()

                    # Store result
                    step_name = step.name.lower().replace(" ", "_")
                    processing_results[step_name] = result

                    logger.info(f"Processing step '{step.name}' completed successfully")

                except Exception as e:
                    step.success = False
                    step.error_message = f"{step.name} failed"
                    step.end_time = time.time()

                    # Exception messages and tracebacks can contain private
                    # document text; keep both stored state and logs stable.
                    error_msg = f"Processing step '{step.name}' failed"

                    if not step.required:
                        # Optional means optional: the document still
                        # completes. The failure is a warning, stored on the
                        # document (processing_warnings) and in the job result.
                        logger.warning(
                            "Optional processing step '%s' failed for document %s",
                            step.name,
                            getattr(document, "id", "?"),
                        )
                        processing_results["warnings"].append(f"{step.name} failed")
                        continue

                    logger.error(
                        "Required processing step '%s' failed for document %s",
                        step.name,
                        getattr(document, "id", "?"),
                    )
                    processing_results["errors"].append(error_msg)

                    if step.required:
                        # Fail the job AND the document if a required step fails.
                        # This branch returns before update_document_with_results
                        # (the only other place that sets doc status), so without
                        # this the document would be stranded in PROCESSING.
                        if not _try_fail_job(job, error_msg, document_id):
                            # The outer handler still ends the document FAILED,
                            # then re-raises this step's error (GOO-776).
                            raise
                        try:
                            document.update_processing_status(
                                ProcessingStatus.FAILED, error_msg
                            )
                        except Exception:
                            # Fall back to setting the columns directly so we
                            # never commit a FAILED job alongside a doc still in
                            # PROCESSING (state divergence).
                            logger.warning(
                                "update_processing_status failed for document %s "
                                "after required step '%s'; setting status directly",
                                getattr(document, "id", "?"),
                                step.name,
                            )
                            document.processing_status = ProcessingStatus.FAILED
                            document.processing_error = error_msg
                        # This path skips update_document_with_results: replace
                        # a previous run's flags, results and indexed state so
                        # they don't outlive it (GOO-743).
                        _record_warnings(
                            document, processing_results["warnings"], partial=False
                        )
                        document.add_metadata(
                            "processing_results",
                            _failed_run(
                                processing_results["errors"],
                                processing_results["warnings"],
                            ),
                        )
                        document.is_indexed = False
                        self.db.commit()
                        return processing_results

            # Finalize processing
            processing_results["processing_time"] = time.time() - start_time
            processing_results["success"] = len(processing_results["errors"]) == 0
            # Stored on the document and the job: plain JSON only (GOO-743).
            processing_results = _json_safe(processing_results)

            # Update document with processing results
            await self.update_document_with_results(document, processing_results)
            self._stage_for_bedrock(document, processing_results)

            # Finalize the job to MATCH the document outcome.
            self._finalize_job(job, document, processing_results)
            self.db.commit()

            return processing_results

        except Exception as exc:
            error_msg = "Document processing failed"
            # processing_results may be the finalized copy, which already says
            # success=True: a crash after that point is still a failure (GOO-776).
            processing_results["success"] = False
            processing_results["errors"].append(error_msg)
            # The failure may be the session itself (a rejected flush), which
            # expires every loaded attribute: roll back before reading any,
            # so the FAILED state below can be written (GOO-743).
            try:
                self.db.rollback()
            except Exception as rollback_exc:
                logger.warning(
                    "rollback after a failed run failed (%s)",
                    type(rollback_exc).__name__,
                )
            logger.error(
                "Document processing failed for document %s (%s)",
                document_id,
                type(exc).__name__,
            )

            job_failed = _try_fail_job(job, error_msg, document_id)
            # End terminal: a document left in PROCESSING is never retried.
            document.processing_status = ProcessingStatus.FAILED
            document.processing_error = error_msg
            document.is_indexed = False
            try:
                _record_warnings(
                    document, processing_results["warnings"], partial=False
                )
                document.add_metadata(
                    "processing_results",
                    _failed_run(
                        processing_results["errors"], processing_results["warnings"]
                    ),
                )
            except Exception as reset_exc:
                logger.warning(
                    "could not reset processing flags (%s)", type(reset_exc).__name__
                )
            try:
                self.db.commit()
            except Exception as commit_exc:
                logger.error(
                    "could not record the failure of document %s (%s)",
                    document_id,
                    type(commit_exc).__name__,
                )
                self.db.rollback()

            if not job_failed:
                # The job could not be marked FAILED, so the returned dict
                # would be the only record of the failure: surface a stable
                # error to the caller instead (GOO-776).
                raise RuntimeError(error_msg) from None
            return processing_results

    def get_processing_pipeline(
        self, document_type: DocumentType
    ) -> List[ProcessingStep]:
        """Get processing pipeline based on document type"""

        # Common steps for all document types
        common_steps = [
            ProcessingStep("Text Extraction", self.extract_text_content),
            # Advisory: it returns transient entities (the persisted entity
            # pipeline is processing_tasks), and its spaCy model is optional
            # in the image, so it must never fail ingestion.
            ProcessingStep("Entity Extraction", self.extract_entities, required=False),
            ProcessingStep(
                "Knowledge Graph Storage",
                self.store_entities_in_knowledge_graph,
                required=False,
            ),
            ProcessingStep("Embedding Generation", self.generate_embeddings),
            ProcessingStep("AI Analysis", self.perform_ai_analysis, required=False),
            ProcessingStep("Quality Assessment", self.assess_quality, required=False),
        ]

        # Document type-specific steps
        if document_type == DocumentType.PDF:
            return [
                ProcessingStep("PDF Processing", self.process_pdf),
                ProcessingStep(
                    "OCR Extraction", self.extract_text_with_ocr, required=False
                ),
                ProcessingStep(
                    "Figure Extraction", self.extract_figures, required=False
                ),
                *common_steps,
            ]
        elif document_type == DocumentType.IMAGE:
            return [
                ProcessingStep("Image Processing", self.process_image),
                ProcessingStep(
                    "Image OCR", self.extract_text_from_image, required=False
                ),
                ProcessingStep(
                    "Image Analysis", self.analyze_image_content, required=False
                ),
                *common_steps,
            ]
        elif document_type == DocumentType.AUDIO:
            return [
                ProcessingStep("Audio Processing", self.process_audio),
                ProcessingStep("Audio Transcription", self.transcribe_audio),
                *common_steps,
            ]
        elif document_type == DocumentType.VIDEO:
            return [
                ProcessingStep("Video Processing", self.process_video),
                ProcessingStep("Frame Extraction", self.extract_video_frames),
                ProcessingStep(
                    "Audio Extraction", self.extract_audio_from_video, required=False
                ),
                *common_steps,
            ]
        else:
            return common_steps

    async def process_pdf(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Process PDF document"""
        try:
            if not OCR_AVAILABLE:
                return {"error": "OCR libraries not available"}

            results = {
                "text_content": "",
                "page_count": 0,
                "images_extracted": 0,
                "metadata": {},
            }

            with local_file_for_document(document) as file_path:
                # Extract text using PyMuPDF
                try:
                    # PyMuPDF is not thread-safe (GOO-695).
                    with pdf_lock.PYMUPDF_LOCK:
                        pdf_document = fitz.open(file_path)
                        try:
                            results["page_count"] = len(pdf_document)

                            text_content = []
                            for page_num in range(len(pdf_document)):
                                page = pdf_document.load_page(page_num)
                                text_content.append(page.get_text())

                            # Extract metadata
                            metadata = pdf_document.metadata
                        finally:
                            pdf_document.close()

                    results["text_content"] = "\n".join(text_content)
                    results["metadata"] = {
                        "title": metadata.get("title", ""),
                        "author": metadata.get("author", ""),
                        "subject": metadata.get("subject", ""),
                        "creator": metadata.get("creator", ""),
                        "producer": metadata.get("producer", ""),
                        "creation_date": metadata.get("creationDate", ""),
                        "modification_date": metadata.get("modDate", ""),
                    }

                except Exception as e:
                    logger.error(f"PyMuPDF processing failed: {str(e)}")

                    # Fallback to pdfplumber
                    try:
                        import pdfplumber

                        with pdfplumber.open(file_path) as pdf:
                            text_content = []
                            for page in pdf.pages:
                                text_content.append(page.extract_text())

                            results["text_content"] = "\n".join(text_content)
                            results["page_count"] = len(pdf.pages)

                    except Exception as e2:
                        logger.error(f"pdfplumber fallback failed: {str(e2)}")
                        raise e

            return results

        except Exception as e:
            logger.error(f"PDF processing failed: {str(e)}")
            raise

    async def extract_text_with_ocr(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract text from PDF using OCR"""
        try:
            if not OCR_AVAILABLE:
                return {"error": "OCR not available"}

            results = {"ocr_text": "", "confidence_scores": [], "processing_time": 0}

            start_time = time.time()

            with local_file_for_document(document) as file_path:
                # Use pytesseract for OCR
                try:
                    import fitz
                    import pytesseract
                    from PIL import Image

                    # Every fitz call holds PYMUPDF_LOCK (not thread-safe,
                    # GOO-695); the OCR itself runs outside it, so a slow
                    # page does not stall every other PDF path.
                    with pdf_lock.PYMUPDF_LOCK:
                        pdf_document = fitz.open(file_path)
                        page_count = len(pdf_document)
                    ocr_text_pages = []

                    for page_num in range(page_count):
                        with pdf_lock.PYMUPDF_LOCK:
                            page = pdf_document.load_page(page_num)

                            # Convert page to image
                            pix = page.get_pixmap(
                                matrix=fitz.Matrix(2, 2)
                            )  # 2x zoom for better OCR
                            img_data = pix.tobytes("png")

                        # Perform OCR
                        image = Image.open(io.BytesIO(img_data))
                        text = pytesseract.image_to_string(image)
                        confidence = pytesseract.image_to_data(
                            image, output_type=pytesseract.Output.DICT
                        )

                        ocr_text_pages.append(text)

                        # Calculate average confidence
                        if confidence.get("conf"):
                            avg_confidence = sum(
                                conf["conf"] for conf in confidence["conf"] if conf > 0
                            ) / len([c for c in confidence["conf"] if c > 0])
                            results["confidence_scores"].append(avg_confidence)

                    results["ocr_text"] = "\n".join(ocr_text_pages)
                    results["processing_time"] = time.time() - start_time

                    with pdf_lock.PYMUPDF_LOCK:
                        pdf_document.close()

                except Exception as e:
                    logger.error(f"OCR processing failed: {str(e)}")
                    raise

            return results

        except Exception as e:
            logger.error(f"OCR extraction failed: {str(e)}")
            raise

    async def extract_figures(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract embedded raster figures + caption heuristics (flag-gated).

        Reclaim-safe: ``extract_figures_for_document`` is idempotent — it
        delete-before-inserts its ``MultimodalContent`` rows scoped to
        (document_id, organization_id, extraction_method), so a stale-reclaim
        replay of ``process_document`` (see ``process_document_upload``) REPLACES
        the prior run's figure rows rather than appending duplicates (audit
        #1138). This is the only SQL-row-persisting step in the pipeline.
        """
        from src.services.processing.figure_extraction_service import (
            extract_figures_for_document,
        )

        if not settings.FIGURE_EXTRACTION_ENABLED:
            return {"skipped": "disabled"}
        result = extract_figures_for_document(self.db, document)
        self.db.commit()
        return result

    async def process_image(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Process image document"""
        try:
            if not IMAGE_PROCESSING_AVAILABLE or _load_cv2() is None:
                return {"error": "Image processing libraries not available"}

            # ponytail: same s3 file_path bug as process_pdf/extract_text_with_ocr
            # (and the 7 other file_path sites below); fix when image/audio/video
            # pipelines are actually live.
            file_path = document.file_path
            results = {
                "width": 0,
                "height": 0,
                "format": "",
                "mode": "",
                "size_bytes": 0,
                "has_transparency": False,
                "color_analysis": {},
            }

            # Analyze image using PIL
            with Image.open(file_path) as img:
                results.update(
                    {
                        "width": img.width,
                        "height": img.height,
                        "format": img.format,
                        "mode": img.mode,
                        "has_transparency": img.mode in ("RGBA", "LA")
                        or "transparency" in img.info,
                    }
                )

                # Basic color analysis
                if img.mode == "RGB":
                    # Convert to numpy array for analysis
                    img_array = np.array(img)
                    results["color_analysis"] = {
                        "mean_color": img_array.mean(axis=(0, 1)).tolist(),
                        "brightness": np.mean(img_array),
                        "contrast": np.std(img_array),
                    }

            results["size_bytes"] = os.path.getsize(file_path)

            return results

        except Exception as e:
            logger.error(f"Image processing failed: {str(e)}")
            raise

    async def extract_text_from_image(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract text from image using OCR"""
        try:
            if not OCR_AVAILABLE:
                return {"error": "OCR not available"}

            file_path = document.file_path
            results = {
                "extracted_text": "",
                "confidence_score": 0,
                "processing_time": 0,
            }

            start_time = time.time()

            # Perform OCR using pytesseract
            with Image.open(file_path) as img:
                # Preprocess image for better OCR
                if img.mode != "RGB":
                    img = img.convert("RGB")

                # Extract text
                text = pytesseract.image_to_string(img)

                # Get confidence scores
                try:
                    data = pytesseract.image_to_data(
                        img, output_type=pytesseract.Output.DICT
                    )
                    confidences = [int(conf) for conf in data["conf"] if int(conf) > 0]
                    avg_confidence = (
                        sum(confidences) / len(confidences) if confidences else 0
                    )
                    results["confidence_score"] = avg_confidence
                except Exception:
                    logger.warning("OCR confidence extraction failed", exc_info=True)
                    results["confidence_score"] = 0

                results["extracted_text"] = text
                results["processing_time"] = time.time() - start_time

            return results

        except Exception as e:
            logger.error(f"Image OCR failed: {str(e)}")
            raise

    async def analyze_image_content(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Analyze image content using AI"""
        try:
            if not self.openai_client:
                return {"error": "AI processing not available"}

            file_path = document.file_path
            results = {
                "description": "",
                "objects": [],
                "scene_analysis": {},
                "confidence_scores": [],
            }

            # This would require vision model integration
            # For now, return placeholder
            results["description"] = "Image content analysis not yet implemented"
            results["objects"] = []
            results["scene_analysis"] = {"type": "unknown"}

            return results

        except Exception as e:
            logger.error(f"Image analysis failed: {str(e)}")
            raise

    async def process_audio(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Process audio document"""
        try:
            if not AUDIO_PROCESSING_AVAILABLE:
                return {"error": "Audio processing libraries not available"}

            file_path = document.file_path
            results = {
                "duration": 0,
                "sample_rate": 0,
                "channels": 0,
                "format": "",
                "bitrate": 0,
                "file_size": 0,
            }

            # Analyze audio using librosa
            try:
                y, sr = librosa.load(file_path, sr=None)
                duration = librosa.get_duration(y=y, sr=sr)

                results.update(
                    {
                        "duration": duration,
                        "sample_rate": sr,
                        "channels": 1 if y.ndim == 1 else y.shape[0],
                    }
                )

            except Exception as e:
                logger.error(f"Librosa analysis failed: {str(e)}")

                # Fallback basic analysis
                import mutagen

                try:
                    audio_file = mutagen.File(file_path)
                    if audio_file is not None:
                        results["duration"] = audio_file.info.length
                        results["bitrate"] = audio_file.info.bitrate
                except Exception:
                    logger.warning("Audio fallback analysis failed", exc_info=True)

            results["format"] = Path(file_path).suffix[1:].upper()
            results["file_size"] = os.path.getsize(file_path)

            return results

        except Exception as e:
            logger.error(f"Audio processing failed: {str(e)}")
            raise

    async def transcribe_audio(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Transcribe audio using Whisper"""
        try:
            if not self.whisper_model:
                return {"error": "Whisper model not available"}

            file_path = document.file_path
            results = {
                "transcription": "",
                "language": "",
                "confidence": 0,
                "processing_time": 0,
            }

            start_time = time.time()

            # Transcribe using Whisper
            result = self.whisper_model.transcribe(file_path)

            results["transcription"] = result["text"]
            results["language"] = result.get("language", "unknown")
            results["processing_time"] = time.time() - start_time

            return results

        except Exception as e:
            logger.error(f"Audio transcription failed: {str(e)}")
            raise

    async def process_video(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Process video document"""
        try:
            cv2 = _load_cv2() if VIDEO_PROCESSING_AVAILABLE else None
            if cv2 is None:
                return {"error": "Video processing libraries not available"}

            file_path = document.file_path
            results = {
                "duration": 0,
                "fps": 0,
                "width": 0,
                "height": 0,
                "frames_count": 0,
                "format": "",
                "file_size": 0,
            }

            # Analyze video using OpenCV
            try:
                cap = cv2.VideoCapture(file_path)

                if cap.isOpened():
                    results["fps"] = cap.get(cv2.CAP_PROP_FPS)
                    results["width"] = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                    results["height"] = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                    results["frames_count"] = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                    results["duration"] = (
                        results["frames_count"] / results["fps"]
                        if results["fps"] > 0
                        else 0
                    )

                cap.release()

            except Exception as e:
                logger.error(f"OpenCV analysis failed: {str(e)}")

            results["format"] = Path(file_path).suffix[1:].upper()
            results["file_size"] = os.path.getsize(file_path)

            return results

        except Exception as e:
            logger.error(f"Video processing failed: {str(e)}")
            raise

    async def extract_video_frames(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract key frames from video"""
        try:
            cv2 = _load_cv2() if VIDEO_PROCESSING_AVAILABLE else None
            if cv2 is None:
                return {"error": "Video processing not available"}

            file_path = document.file_path
            results = {
                "extracted_frames": [],
                "frame_count": 0,
                "extraction_method": "uniform",
            }

            # Create output directory for frames
            frames_dir = self.processed_dir / f"{document.id}_frames"
            frames_dir.mkdir(exist_ok=True)

            # Extract frames using OpenCV
            try:
                cap = cv2.VideoCapture(file_path)

                if not cap.isOpened():
                    raise Exception("Cannot open video file")

                fps = cap.get(cv2.CAP_PROP_FPS)
                total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

                # Extract 10 frames uniformly distributed
                frames_to_extract = min(10, total_frames)
                frame_interval = (
                    total_frames // frames_to_extract if frames_to_extract > 0 else 1
                )

                extracted_frames = []
                for i in range(0, total_frames, frame_interval):
                    cap.set(cv2.CAP_PROP_POS_FRAMES, i)
                    ret, frame = cap.read()

                    if ret:
                        frame_filename = f"frame_{i:06d}.jpg"
                        frame_path = frames_dir / frame_filename

                        cv2.imwrite(str(frame_path), frame)
                        extracted_frames.append(
                            {
                                "frame_number": i,
                                "timestamp": i / fps if fps > 0 else 0,
                                "filename": frame_filename,
                                "path": str(frame_path),
                            }
                        )

                        if len(extracted_frames) >= frames_to_extract:
                            break

                cap.release()

                results["extracted_frames"] = extracted_frames
                results["frame_count"] = len(extracted_frames)

            except Exception as e:
                logger.error(f"Frame extraction failed: {str(e)}")
                raise

            return results

        except Exception as e:
            logger.error(f"Video frame extraction failed: {str(e)}")
            raise

    async def extract_audio_from_video(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract audio from video"""
        try:
            file_path = document.file_path
            results = {"audio_extracted": False, "audio_path": "", "audio_duration": 0}

            # Extract audio using ffmpeg-python
            try:
                import ffmpeg

                audio_path = self.processed_dir / f"{document.id}_audio.wav"

                (
                    ffmpeg.input(file_path, protocol_whitelist="file,pipe")
                    .audio.output(str(audio_path))
                    .overwrite_output()
                    .run(capture_stdout=True, capture_stderr=True)
                )

                if audio_path.exists():
                    results["audio_extracted"] = True
                    results["audio_path"] = str(audio_path)

                    # Get audio duration
                    try:
                        import librosa

                        y, sr = librosa.load(str(audio_path), sr=None)
                        results["audio_duration"] = librosa.get_duration(y=y, sr=sr)
                    except:
                        pass

            except Exception as e:
                logger.error(f"Audio extraction failed: {str(e)}")
                # Don't raise error as this is optional

            return results

        except Exception as e:
            logger.error(f"Video audio extraction failed: {str(e)}")
            raise

    async def extract_text_content(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract text content from document"""
        try:
            results = {
                "text_content": "",
                "extraction_method": "",
                "confidence": 0,
                "word_count": 0,
                "character_count": 0,
            }

            # Use existing file_service for text extraction
            from src.services.documents.file_service import FileService

            file_service = FileService(self.db)

            text_content = file_service.extract_text_content(document)

            results["text_content"] = text_content
            results["extraction_method"] = "basic"
            results["word_count"] = len(text_content.split()) if text_content else 0
            results["character_count"] = len(text_content)

            return results

        except Exception:
            logger.error("Text extraction failed")
            raise

    async def extract_entities(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Extract entities from document text.

        Reclaim-safe by construction: this step returns transient ``Entity``
        objects in its result payload and never ``db.add``s them, so a
        stale-reclaim replay of ``process_document`` persists no duplicate
        entity rows here. The row-persisting spaCy/regex entity pipeline lives
        in ``processing_tasks.process_document_ingestion``, which is made
        idempotent separately via ``_reset_pipeline_entities``
        (delete-before-insert on the same document).

        Errors propagate; ``process_document`` records them once, as a
        warning, because this step is optional.
        """
        text_content = document.content_text or ""
        if not text_content:
            return {"entities": [], "entity_count": 0, "extraction_method": "none"}

        if not self.entity_service:
            # spacy.load is slow and blocking: load it off the event loop, and
            # once per process, not per document.
            self.entity_service = await asyncio.to_thread(_shared_entity_service)

        results: Dict[str, Any] = {
            "entities": [],
            "entity_count": 0,
            "extraction_method": "spacy",
            "processing_time": 0,
        }

        start_time = time.time()

        # Synchronous, CPU-bound spaCy call: keep it off the event loop.
        # (It used to be awaited with the wrong arguments, which raised a
        # TypeError for every document with text, and the step was
        # required, so every run and every retry failed the job: IS-5.)
        entities = await asyncio.to_thread(
            self.entity_service.extract_entities_from_text,
            document,
            text_content,
        )

        results["entities"] = [
            {
                "text": entity.name,
                "label": entity.entity_type.value,
                "confidence": entity.confidence,
                **_entity_span(entity.properties),
            }
            for entity in entities
        ]

        results["entity_count"] = len(entities)
        results["processing_time"] = time.time() - start_time

        return results

    async def store_entities_in_knowledge_graph(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Store extracted entities and relationships in the knowledge graph.

        Records the outcome on ``document.neo4j_index_status`` like
        ``processing_tasks._index_entities_to_graph``: ``completed`` when every
        entity and relationship landed, ``failed`` otherwise, and then raises
        ``KnowledgeGraphStorageFailed`` so the pipeline records the step's
        warning. The reconciler re-drives COMPLETED documents whose graph
        status is ``failed`` (GOO-743); a swallowed error was never retried.
        """
        results = await self._store_in_knowledge_graph(document, job)
        if results.get("errors"):
            # Each failure was logged with its stack where it happened.
            document.neo4j_index_status = SatelliteSyncStatus.FAILED.value
            raise KnowledgeGraphStorageFailed(_KG_STORAGE_ERROR)
        if results.get("reason") != "No text content":
            document.neo4j_index_status = SatelliteSyncStatus.COMPLETED.value
            document.neo4j_indexed_at = datetime.now(timezone.utc)
        return results

    async def _store_in_knowledge_graph(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """The writes behind ``store_entities_in_knowledge_graph``, which turns
        any collected error into the step's failure.

        Reclaim-safe: writes land in Neo4j via
        ``knowledge_graph_service.create_entity`` / ``create_relationship``,
        both of which MERGE on a canonical identity key (not CREATE), so a
        stale-reclaim replay converges onto the same nodes/edges instead of
        duplicating them. This step writes no SQL rows.
        """
        try:
            import spacy

            from src.models.graph import CreateEntityRequest, CreateRelationshipRequest
            from src.models.graph import EntityType as GraphEntityType
            from src.models.graph import ExtractionMethod as GraphExtractionMethod
            from src.models.graph import RelationshipType as GraphRelationshipType
            from src.services.knowledge_graph.knowledge_graph_service import (
                knowledge_graph_service,
            )
            from src.services.processing.entity_extraction_service import (
                EntityExtractionService as SpacyEntityService,
            )

            text_content = document.content_text or ""
            if not text_content:
                return {
                    "entities_stored": 0,
                    "relationships_stored": 0,
                    "reason": "No text content",
                }

            results = {
                "entities_stored": 0,
                "relationships_stored": 0,
                "processing_time": 0,
                "errors": [],
            }

            start_time = time.time()

            # Initialize entity extraction service
            entity_service = SpacyEntityService()

            # Process text with spaCy to get the doc object for relationship extraction
            spacy_doc = entity_service.nlp(text_content)

            # Extract entities from text
            entities = entity_service.extract_entities_from_text(document, text_content)

            if not entities:
                return {
                    **results,
                    "processing_time": time.time() - start_time,
                    "reason": "No entities extracted",
                }

            # Store entities in knowledge graph
            entity_map = {}  # Map local entity IDs to graph entity IDs
            local_entity_map = {}  # Map local entity names to entity objects

            for entity in entities:
                try:
                    # Map entity types
                    entity_type_str = (
                        entity.entity_type.value
                        if hasattr(entity.entity_type, "value")
                        else str(entity.entity_type)
                    )

                    # Get confidence score - handle different attribute names
                    confidence = 0.8
                    if hasattr(entity, "confidence_score"):
                        confidence = entity.confidence_score
                    elif hasattr(entity, "confidence"):
                        confidence = entity.confidence
                    elif hasattr(entity, "relevance_score"):
                        confidence = entity.relevance_score

                    # Get context
                    context = None
                    if hasattr(entity, "context") and entity.context:
                        context = entity.context
                    elif (
                        hasattr(entity, "properties")
                        and entity.properties
                        and "context_window" in entity.properties
                    ):
                        context = entity.properties["context_window"]
                    else:
                        context = text_content[:200]

                    # Create entity request
                    entity_request = CreateEntityRequest(
                        name=entity.name,
                        entity_type=GraphEntityType(entity_type_str.upper()),
                        confidence_score=confidence,
                        extraction_method=GraphExtractionMethod.SPACY_NER,
                        context=context,
                        metadata={
                            "document_id": str(document.id),
                            "document_title": document.title,
                            "extraction_date": datetime.utcnow().isoformat(),
                            "source": "document_processing",
                        },
                        source_document_id=str(document.id),
                        organization_id=(
                            str(document.organization_id)
                            if document.organization_id
                            else None
                        ),
                    )

                    # Store in knowledge graph
                    graph_entity = knowledge_graph_service.create_entity(entity_request)
                    entity_map[entity.id] = graph_entity.id
                    local_entity_map[entity.name.lower()] = (entity, graph_entity.id)
                    results["entities_stored"] += 1

                    logger.info(
                        "Stored graph entity (%s) for document %s",
                        entity_type_str,
                        document.id,
                    )

                except Exception as exc:
                    logger.warning(
                        "Failed to store graph entity for document %s (%s)",
                        document.id,
                        type(exc).__name__,
                    )
                    results["errors"].append(_KG_ENTITY_ERROR)

            # Extract and store relationships
            try:
                relationships = entity_service._extract_relationships(
                    spacy_doc, entities
                )

                logger.info(
                    f"Extracted {len(relationships)} relationships from document"
                )

                for rel in relationships:
                    try:
                        source_entity = rel.get("source_entity")
                        target_entity = rel.get("target_entity")
                        relationship_type = rel.get("relationship_type", "related_to")

                        # Get graph IDs for source and target entities
                        source_graph_id = entity_map.get(source_entity.id)
                        target_graph_id = entity_map.get(target_entity.id)

                        if not source_graph_id or not target_graph_id:
                            continue

                        # Map relationship type to GraphRelationshipType
                        relationship_type_mapping = {
                            "works_for": GraphRelationshipType.WORKS_FOR,
                            "located_in": GraphRelationshipType.LOCATED_IN,
                            "part_of": GraphRelationshipType.PART_OF,
                            "related_to": GraphRelationshipType.RELATED_TO,
                            "owns": GraphRelationshipType.OWNS,
                            "created_by": GraphRelationshipType.CREATED_BY,
                            "manages": GraphRelationshipType.MANAGES,
                            "knows": GraphRelationshipType.KNOWS,
                            "collaborates_with": GraphRelationshipType.COLLABORATES_WITH,
                        }

                        graph_rel_type = relationship_type_mapping.get(
                            relationship_type.lower(), GraphRelationshipType.RELATED_TO
                        )

                        # Create relationship request
                        rel_request = CreateRelationshipRequest(
                            source_entity_id=source_graph_id,
                            target_entity_id=target_graph_id,
                            relationship_type=graph_rel_type,
                            confidence_score=rel.get("confidence", 0.7),
                            context=rel.get("evidence", ""),
                            evidence=(
                                [rel.get("evidence", "")] if rel.get("evidence") else []
                            ),
                            metadata={
                                "document_id": str(document.id),
                                "pattern_matched": rel.get("pattern_matched", ""),
                                "extraction_date": datetime.utcnow().isoformat(),
                                "source": "document_processing",
                            },
                            source_document_id=str(document.id),
                            organization_id=(
                                str(document.organization_id)
                                if document.organization_id
                                else None
                            ),
                        )

                        # Store relationship in knowledge graph
                        knowledge_graph_service.create_relationship(rel_request)
                        results["relationships_stored"] += 1

                        logger.info(
                            "Stored graph relationship (%s) for document %s",
                            graph_rel_type.value,
                            document.id,
                        )

                    except Exception as exc:
                        logger.warning(
                            "Failed to store a graph relationship for document %s (%s)",
                            document.id,
                            type(exc).__name__,
                        )
                        results["errors"].append(_KG_RELATIONSHIP_ERROR)

            except Exception as exc:
                logger.warning(
                    "Failed to extract graph relationships for document %s (%s)",
                    document.id,
                    type(exc).__name__,
                )
                results["errors"].append(_KG_EXTRACTION_ERROR)

            results["processing_time"] = time.time() - start_time

            logger.info(
                f"Stored {results['entities_stored']} entities and {results['relationships_stored']} relationships in knowledge graph for document {document.id}"
            )

            return results

        except Exception as exc:
            logger.error(
                "Failed to store graph entities for document %s (%s)",
                document.id,
                type(exc).__name__,
            )
            return {
                "entities_stored": 0,
                "relationships_stored": 0,
                "processing_time": 0,
                "errors": [_KG_STORAGE_ERROR],
            }

    async def generate_embeddings(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Generate embeddings for document"""
        try:
            if not self.embedding_service:
                self.embedding_service = EmbeddingService(self.db)

            text_content = document.content_text or ""
            if not text_content:
                return {"embedding_generated": False, "reason": "No text content"}

            results = {
                "embedding_generated": False,
                "embedding_id": None,
                "vector_dimension": 0,
                "processing_time": 0,
            }

            start_time = time.time()

            from src.services.bedrock_sync import bedrock_sync_enabled

            if bedrock_sync_enabled():
                # This step runs before update_document_with_results stores
                # the extracted text, so process_document stages afterwards.
                results["bedrock_kb_stage"] = "deferred"
                return results

            # Phase 5: DO KB owns retrieval. Push the document directly.
            ds_uuid: Optional[str] = None
            if getattr(settings, "DO_KB_ENABLED", False):
                try:
                    from src.services.do_kb import sync_document_to_kb

                    ds_uuid = await sync_document_to_kb(self.db, document)
                except Exception as kb_err:  # noqa: BLE001
                    logger.warning("do_kb sync failed: %s", kb_err)

            if ds_uuid:
                results.update(
                    {
                        "embedding_generated": True,
                        "do_kb_data_source_uuid": ds_uuid,
                        "processing_time": time.time() - start_time,
                    }
                )
                document.is_embedded = True
                self.db.commit()

            return results

        except Exception as e:
            logger.error(f"Embedding generation failed: {str(e)}")
            raise

    async def perform_ai_analysis(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Perform AI analysis on document"""
        try:
            if not (self.openai_client or self.anthropic_client):
                return {
                    "analysis_performed": False,
                    "reason": "AI clients not available",
                }

            text_content = document.content_text or ""
            if not text_content:
                return {"analysis_performed": False, "reason": "No text content"}

            results = {
                "analysis_performed": False,
                "summary": "",
                "key_topics": [],
                "sentiment": {},
                "insights": [],
                "processing_time": 0,
            }

            start_time = time.time()

            # Use OpenAI for analysis
            if self.openai_client:
                try:
                    response = self.openai_client.ChatCompletion.create(
                        model="gpt-3.5-turbo",
                        messages=[
                            {
                                "role": "system",
                                "content": "Analyze the following document and provide a summary, key topics, sentiment, and insights.",
                            },
                            {
                                "role": "user",
                                "content": text_content[:4000],  # Limit text length
                            },
                        ],
                        max_tokens=500,
                        temperature=0.3,
                    )

                    analysis_text = response.choices[0].message.content

                    # Parse analysis (simplified)
                    results["summary"] = analysis_text
                    results["analysis_performed"] = True

                except Exception as e:
                    logger.error(f"OpenAI analysis failed: {str(e)}")

            results["processing_time"] = time.time() - start_time

            return results

        except Exception as e:
            logger.error(f"AI analysis failed: {str(e)}")
            raise

    async def assess_quality(
        self, document: Document, job: ProcessingJob
    ) -> Dict[str, Any]:
        """Assess document quality"""
        try:
            from src.services.documents.document_quality_service import (
                DocumentQualityService,
            )

            if not hasattr(self, "quality_service"):
                self.quality_service = DocumentQualityService(self.db)

            results = await self.quality_service.comprehensive_quality_assessment(
                document
            )
            results["quality_assessment_performed"] = True

            return results

        except Exception:
            logger.error("Quality assessment failed", exc_info=True)
            return {
                "quality_assessment_performed": False,
                "error": _QUALITY_ERROR,
                "overall_score": 0.0,
            }

    def _finalize_job(
        self, job, document: Document, processing_results: Dict[str, Any]
    ) -> None:
        """Mark the ProcessingJob to match the document outcome.

        Completing the job unconditionally marked it COMPLETED even when a step
        failed and ``update_document_with_results`` set the document FAILED —
        leaving a job=COMPLETED / document=FAILED split, so a client polling the
        job status saw a false success. Fail the job when processing did not
        succeed so the two statuses agree.
        """
        if processing_results["success"]:
            job.complete_job(
                result={"processing_results": processing_results},
                artifacts={"processed_files": self.get_processed_files(document)},
                metrics={
                    "processing_time_seconds": processing_results["processing_time"]
                },
            )
            logger.info(f"Document processing completed for {document.id}")
        else:
            job.fail_job(
                error_message="; ".join(processing_results["errors"])
                or "Document processing failed",
                error_type="processing_error",
            )
            logger.warning(
                f"Document processing failed for {document.id}: "
                f"{processing_results['errors']}"
            )

    def _stage_for_bedrock(self, document: Document, results: Dict[str, Any]) -> None:
        """Stage the final text (extraction plus captions) for the Bedrock KB.

        Staged only; the Bedrock queue tick marks the document indexed later.
        """
        from src.services.bedrock_sync import (
            STAGE_WRITE_COLUMNS,
            bedrock_sync_enabled,
            begin_stage_write,
            finish_stage_write,
            stage_document_sync,
        )

        if not (bedrock_sync_enabled() and results.get("success")):
            return
        if not document.content_text:
            return
        self.db.refresh(
            document, attribute_names=STAGE_WRITE_COLUMNS, with_for_update=True
        )
        if document.is_deleted:
            return
        write_token = begin_stage_write(document)
        self.db.commit()  # durable before the upload starts
        results["bedrock_kb_stage"] = stage_document_sync(self.db, document).value
        finish_stage_write(document, write_token)
        self.db.commit()

    async def update_document_with_results(
        self, document: Document, results: Dict[str, Any]
    ):
        """Update document with processing results"""
        try:
            # Update text content
            if "text_extraction" in results and results["text_extraction"].get(
                "text_content"
            ):
                document.content_text = results["text_extraction"]["text_content"]

            # Merge figure captions in — must run after content_text is set
            # above (pipeline A assigns content_text last, not inside the
            # figure-extraction step itself).
            captions = (results.get("figure_extraction") or {}).get("captions_text")
            if captions:
                from src.services.processing.figure_extraction_service import (
                    merge_captions_into_text,
                )

                document.content_text = merge_captions_into_text(
                    document.content_text, captions
                )

            # A PDF or image is only worth indexing with text. Optional OCR
            # failing used to fail the document by accident; now that optional
            # failures are warnings, check for usable text explicitly.
            if results["success"] and document.document_type in _NEEDS_TEXT:
                if not _usable_text(document.content_text):
                    recovered = _extracted_text(results)
                    if recovered:
                        document.content_text = recovered
                    else:
                        results["success"] = False
                        results["errors"].append(_NO_TEXT_ERROR)

            # Update processing status
            if results["success"]:
                document.processing_status = ProcessingStatus.COMPLETED
            else:
                document.processing_status = ProcessingStatus.FAILED
                document.processing_error = "; ".join(results["errors"])

            # Update processing timestamps
            document.processing_completed_at = datetime.utcnow()

            # Store processing results in metadata. Optional-step failures are
            # kept visible: processing_partial marks a document that completed
            # without some optional output (GOO-658). Written every run, so a
            # clean retry clears them.
            _record_warnings(
                document, results.get("warnings") or [], partial=results["success"]
            )
            document.add_metadata("processing_results", results)
            document.add_metadata("processed_at", datetime.utcnow().isoformat())

            # Indexed only by a successful run; a failed rerun (the no-text
            # guard above included) clears an earlier run's flag (GOO-743).
            document.is_indexed = bool(results["success"])

            self.db.commit()

        except Exception as e:
            logger.error(f"Failed to update document with results: {str(e)}")
            raise

    def get_processed_files(self, document: Document) -> List[str]:
        """Get list of processed files for document"""
        processed_files = []
        document_id = str(document.id)

        # Check for extracted frames
        frames_dir = self.processed_dir / f"{document_id}_frames"
        if frames_dir.exists():
            processed_files.extend([str(f) for f in frames_dir.glob("*.jpg")])

        # Check for extracted audio
        audio_file = self.processed_dir / f"{document_id}_audio.wav"
        if audio_file.exists():
            processed_files.append(str(audio_file))

        return processed_files

    def estimate_processing_time(
        self, document_type: DocumentType, file_size_bytes: int
    ) -> int:
        """Estimate processing time in seconds"""
        base_times = {
            DocumentType.TEXT: 5,
            DocumentType.PDF: 30,
            DocumentType.IMAGE: 15,
            DocumentType.AUDIO: 60,
            DocumentType.VIDEO: 120,
            DocumentType.SPREADSHEET: 10,
            DocumentType.PRESENTATION: 20,
            DocumentType.MULTIMODAL: 45,
        }

        base_time = base_times.get(document_type, 30)

        # Adjust based on file size (in MB)
        size_mb = file_size_bytes / (1024 * 1024)
        size_factor = max(1.0, size_mb / 10.0)  # Normalize to 10MB

        estimated_time = int(base_time * size_factor)
        return min(estimated_time, 600)  # Cap at 10 minutes


# Dependency injection
def get_multimodal_processing_service(
    db: Session = Depends(get_db),
) -> MultimodalProcessingService:
    """Get multimodal processing service instance"""
    return MultimodalProcessingService(db)
