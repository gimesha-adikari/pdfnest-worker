from __future__ import annotations

import json
import re
from collections import Counter
import logging
import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.ocr_v2.errors import RasterAdmissionError, ConfigurationError
from app.core.ocr_v2.geometry import raster_policy

import dramatiq
from dramatiq.errors import Retry
import pymupdf as fitz

from app.core.native_operations import compile_document, extract_document, extract_document_v2
from app.api.tools.editor.utils import cleanup_paths, temp_file_path
from app.core.native_operations import process_markup_pdf
from app.core.native_operations import convert_pdf_to_markdown
from app.core.broker import broker  # noqa: F401
from app.core.config import validate_runtime_config
from app.core.ocr_v2.diagnostics import emit_searchable_diagnostic, retain_failed_render_artifacts, safe_exception_message
from app.core.ocr_v2.errors import EngineUnavailableError, NativeCapacityTimeoutError, OCRTimeoutError, RenderingNotEligibleError
from app.core.ocr_v2.errors import MarkupError, TextNotFoundError, WordGeometryUnavailableError, AnnotationWriteError
from app.core.ocr_text_engine import (
    OCRTextEngineConfigurationError,
    OCRTextEngineUnavailableError,
)
from app.core.searchable_pdf_engine import (
    SearchablePdfEngineConfigurationError,
    SearchablePdfEngineUnavailableError,
)
from app.core.document_extraction_engine import (
    DocumentExtractionEngineConfigurationError,
    DocumentExtractionEngineUnavailableError,
)
from app.core.pdf_to_markdown_engine import (
    PdfToMarkdownEngineConfigurationError,
    PdfToMarkdownEngineUnavailableError,
    PdfToMarkdownPasswordRequiredError,
    PdfToMarkdownWrongPasswordError,
)
from app.core.ocr_markup_engine import (
    OcrMarkupEngineConfigurationError,
    OcrMarkupEngineUnavailableError,
)
from app.core.editor_ocr_engine import (
    EDITOR_OCR_CONSUMER_GENERAL_EDITOR,
    EditorOcrEngineConfigurationError,
    configured_editor_ocr_engine,
)
from app.core.studio_editor_extraction_engine import (
    STUDIO_EDITOR_EXTRACTION_CONSUMER,
    StudioEditorExtractionEngineConfigurationError,
)
from app.core.editor_language import EditorLanguageConfigurationError, EditorLanguageRequiredError
from app.core.studio_markup_region_ocr_engine import (
    StudioMarkupRegionOcrEngineConfigurationError,
)
from app.core.studio_markup_telemetry import emit_studio_markup_processing_summary
from app.core.legacy_editor_ocr_engine import (
    LEGACY_EDITOR_CONSUMER,
    LegacyEditorOcrEngineConfigurationError,
)
from app.core.legacy_markup_ocr_engine import (
    LEGACY_MARKUP_CONSUMER,
    LegacyMarkupOcrEngineConfigurationError,
)
from app.core.storage import build_key, delete_object, download_to_path, upload_path, upload_text
from app.core.actor_heartbeat import start_actor_heartbeat
from app.jobs.cancellation import JobCancelledException, check_cancellation
from app.jobs.limiter import acquire_lease, release_lease
from app.jobs.models import JobState
from app.jobs.store import claim_job, get_job, update_job

from app.core.candidate_validation_diagnostics import summarize_candidate_validation_failure

from app.core.native_operations import (
    execute_ocr_text,
    execute_searchable_pdf,
    execute_document_extraction,
    execute_pdf_to_markdown,
    execute_ocr_markup,
    execute_editor_ocr,
    execute_studio_editor_extraction,
    execute_studio_markup_region_ocr,
    execute_legacy_editor_ocr,
    execute_legacy_markup,
    validate_word_edit_transport,
    compile_scanned_word_edits,
    inspect_candidate_selection,
)

from app.core.word_edits import (
    WORD_EDIT_PROTOCOL,
    WordEditProtocolError,
    build_word_edit_baseline,
    editor_engine_fingerprint,
    native_transport_digest,
    resolve_word_edit_targets,
    validate_word_edit_request,
)

logger = logging.getLogger(__name__)

validate_runtime_config()
_actor_heartbeat_stop = start_actor_heartbeat()

NON_RETRYABLE_ERRORS = (
    fitz.FileDataError,
    fitz.EmptyFileError,
)


def _markup_processing_route(payload: dict[str, Any]) -> str:
    """Select a markup caller before choosing any OCR implementation.

    Ordinary legacy routes carry the explicit consumer marker.  Studio keeps
    its existing ``ocr_v2`` marker and therefore cannot inherit the legacy
    selector through a shared helper.
    """

    if payload.get("consumer") == LEGACY_MARKUP_CONSUMER:
        return LEGACY_MARKUP_CONSUMER
    if payload.get("ocr_v2"):
        return "studio_ocr_v2"
    return "historical"


def is_non_retryable_error(exc: Exception) -> bool:
    """Classify only PyMuPDF's verified permanent input errors as non-retryable."""
    return isinstance(exc, NON_RETRYABLE_ERRORS)


def _cleanup_input_objects(keys: list[str]) -> None:
    for key in keys:
        if not key:
            continue
        try:
            delete_object(key)
        except Exception:
            logger.warning("OCR V2 input cleanup failed for key %s", key, exc_info=True)


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record_raster_failure(job_id: str, exc: Exception) -> None:
    """Use existing public classifications; never publish input/exception details."""
    invalid_config = isinstance(exc, ConfigurationError)
    message = "OCR raster configuration is invalid" if invalid_config else "Document raster exceeds safety limits"
    update_job(
        job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc),
        current_page=None, error_code="INVALID_CONFIGURATION" if invalid_config else "INVALID_INPUT",
        error=message, message=message,
    )


def _searchable_failure_code(exc: Exception, stage: str) -> str:
    """Map a searchable-PDF failure to a safe public contract code.

    The exception itself stays in the actor log for diagnosis, while the job
    record receives only a stable classification that the backend can project
    safely to the product UI.
    """
    if isinstance(exc, RenderingNotEligibleError):
        return "PDF_RENDER_FAILURE"
    if isinstance(exc, EngineUnavailableError):
        return "ENGINE_UNAVAILABLE"
    if isinstance(exc, OCRTimeoutError):
        return "TIMEOUT"
    if isinstance(exc, ValueError) and str(exc).startswith("PROFILE_NOT_ELIGIBLE:"):
        return "PROFILE_NOT_ELIGIBLE"
    if stage == "INPUT_DOWNLOAD":
        return "INPUT_DOWNLOAD"
    if stage == "IMAGE_NORMALIZATION":
        return "INVALID_INPUT"
    if stage == "ARTIFACT_PERSISTENCE":
        return "TASK_STORAGE_UNAVAILABLE"
    return "ENGINE_FAILURE"


def _searchable_failure_message(code: str, stage: str) -> str:
    """Return safe durable diagnostics without storing exception text."""
    if code == "INPUT_DOWNLOAD":
        return "We couldn't access one of your uploaded images. Upload the images again to start over."
    return f"Searchable PDF V2 job failed during {stage} ({code})."


def _raise_primary_page_failure(result: object) -> None:
    """Preserve a primary engine failure before profile validation runs.

    A failed OCR page necessarily leaves the requested searchable-PDF
    capabilities absent.  That downstream profile consequence must not mask
    the engine/runtime failure that caused it.
    """
    for page in getattr(result, "pages", ()):
        if getattr(getattr(page, "status", None), "value", getattr(page, "status", None)) != "FAILED":
            continue
        failure_code = getattr(page, "failure_code", None)
        if failure_code == "EngineUnavailableError":
            raise EngineUnavailableError("OCR engine was unavailable while processing a searchable-PDF page")


@dramatiq.actor(queue_name="default", max_retries=3)
def test_job(job_id: str, payload: dict[str, Any] | None = None) -> None:
    job = get_job(job_id)
    if job is None:
        return

    check_cancellation(job_id)

    update_job(
        job_id,
        status=JobState.running,
        started_at=datetime.now(timezone.utc),
        progress=10,
        message="Test job started",
    )

    try:
        time.sleep(2)

        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            result={
                "message": "Worker completed successfully",
                "payload": payload or {},
            },
            message="Test job completed",
        )
    except Exception as exc:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error=str(exc),
            message="Test job failed",
        )
        raise


@dramatiq.actor(queue_name="ocr", max_retries=0, time_limit=3_600_000)
def ocr_v2_job(
        job_id: str,
        source_key: str,
        source_name: str,
        language: str,
        routing_policy: str,
        profile: str = "OCR_TEXT_V2",
        source_files: list[dict[str, str]] | None = None,
        markup_action: str | None = None,
        markup_mode: str = "smart",
        markup_query: str | None = None,
        markup_color: str = "#FFFF00",
        language_mode: str = "EXPLICIT",
        languages: list[str] | None = None,
        language_usage: dict[str, float] | None = None,
        markup_selection: dict[str, object] | None = None,
) -> None:
    """Run one durable OCR V2 job through the existing Dramatiq worker."""
    if profile == "SEARCHABLE_PDF_V2":
        _run_searchable_pdf_job(job_id, language, source_files or [], source_name, language_mode, languages or [], language_usage or {})
        return
    if profile in {"DOCUMENT_EXTRACTION_V2", "PDF_MARKDOWN_V2"}:
        _run_structured_document_job(job_id, source_key, source_name, language, routing_policy, profile, language_mode, languages or [], language_usage or {})
        return
    if profile == "MARKUP_V2":
        _run_markup_v2_job(job_id, source_key, source_name, language, markup_action or "", markup_mode, markup_query or "", markup_color, language_mode, languages or [], language_usage or {}, markup_selection)
        return
    job = get_job(job_id)
    if job is None:
        _cleanup_input_objects([source_key])
        return
    if job.status == JobState.running:
        return
    if job.status in {JobState.succeeded, JobState.failed, JobState.cancelled, JobState.cancel_requested}:
        _cleanup_input_objects([source_key])
        return
    if not source_key or source_key.startswith("/") or "\\" in source_key or ".." in source_key.split("/"):
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="OCR V2 input reference is invalid.", error_code="INVALID_INPUT", message="OCR V2 job input validation failed")
        return

    owner_identity = job.owner_identity or (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    input_path = temp_file_path(prefix="pdfnest-ocr-v2-input-", suffix=Path(source_name or source_key).suffix or ".pdf")
    result_key = f"jobs/ocr_v2/results/{job_id}.json"
    warnings: list[str] = []
    failed_pages: list[int] = []
    page_statuses: dict[str, str] = {}
    acquired = False
    claimed = False
    stage = "JOB_START"

    try:
        check_cancellation(job_id)
        if claim_job(job_id) is None:
            return
        claimed = True
        check_cancellation(job_id)
        acquired, reason = acquire_lease(job_id, owner_identity)
        if not acquired:
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                error="OCR V2 execution capacity is unavailable.",
                error_code="ENGINE_UNAVAILABLE" if reason != "REDIS_ERROR" else "TASK_STORAGE_UNAVAILABLE",
                message="OCR V2 job could not acquire execution capacity",
            )
            return

        update_job(job_id, progress=0, current_page=None, message="OCR V2 job started")
        check_cancellation(job_id)
        download_to_path(source_key, input_path)
        check_cancellation(job_id)

        # Importing the API projection here keeps the actor dependent on the
        # same product-safe response mapper without making the job module part
        # of the FastAPI startup import cycle.
        from app.api.ocr_v2.router import _response
        from app.api.ocr_v2.schemas import OCRV2WorkerRequest
        from app.core.ocr_v2.adapters import PPOCRv6MediumAdapter

        contract = OCRV2WorkerRequest(
            request_id=job_id,
            profile="OCR_TEXT_V2",
            language=language,
            routing_policy=routing_policy,
        )
        if contract.routing_policy in {"AUTO", "QUALITY", "GEOMETRY"} and not PPOCRv6MediumAdapter().availability().available:
            warnings.append("ENGINE_FALLBACK:PP_OCR_UNAVAILABLE_TO_TESSERACT")
        def on_page(done: int, total: int, page: object) -> None:
            check_cancellation(job_id)
            if getattr(getattr(page, "status", None), "value", "") == "FAILED":
                failed_pages.append(int(page.page_index))
            page_statuses[str(page.page_index)] = getattr(getattr(page, "status", None), "value", "FAILED")
            # The orchestration callback is intentionally small and durable:
            # status polling receives counts and the current page, while the
            # final product result remains in object storage.
            update_job(
                job_id,
                progress=int((done / max(1, total)) * 100),
                total_pages=total,
                completed_pages=done - len(failed_pages),
                failed_pages=failed_pages,
                current_page=page.page_index,
                page_statuses=page_statuses,
                warnings=warnings,
                message=f"OCR V2 processing page {done}/{total}",
            )

        result = execute_ocr_text(
            input_path,
            language=contract.language,
            routing_policy=contract.routing_policy.value,
            cancellation_check=lambda: check_cancellation(job_id),
            page_progress_callback=on_page,
        )
        response = _response(result, contract, warnings)
        result_payload = response.model_dump()
        upload_text(json.dumps(result_payload, ensure_ascii=False), result_key, content_type="application/json")
        failed_pages = [page.page_index for page in result.pages if page.status.value == "FAILED"]
        completed_pages = len(result.pages) - len(failed_pages)
        if response.status == "SUCCEEDED":
            update_job(
                job_id,
                status=JobState.succeeded,
                finished_at=datetime.now(timezone.utc),
                progress=100,
                total_pages=result.source.page_count,
                completed_pages=completed_pages,
                failed_pages=failed_pages,
                current_page=None,
                page_statuses={str(page.page_index): page.status.value for page in result.pages},
                warnings=response.warnings,
                result={"artifact_key": result_key, "artifact_name": f"{Path(source_name or 'document').stem}.json"},
                message="OCR V2 job completed",
            )
        else:
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                progress=int((len(result.pages) / max(1, result.source.page_count)) * 100),
                total_pages=result.source.page_count,
                completed_pages=completed_pages,
                failed_pages=failed_pages,
                current_page=None,
                page_statuses={str(page.page_index): page.status.value for page in result.pages},
                warnings=response.warnings,
                error=response.error.message if response.error else "OCR V2 job failed",
                error_code=response.error.code if response.error else "ENGINE_FAILURE",
                result={"artifact_key": result_key, "artifact_name": f"{Path(source_name or 'document').stem}.json"},
                message="OCR V2 job completed with page failures",
            )
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException:
        update_job(
            job_id,
            status=JobState.cancelled,
            finished_at=datetime.now(timezone.utc),
            current_page=None,
            error_code="CANCELLED",
            message="OCR V2 job cancelled",
        )
    except OCRTextEngineConfigurationError:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="OCR Text V2 engine configuration is invalid.",
            error_code="INVALID_CONFIGURATION",
            message="OCR Text V2 job configuration is invalid",
        )
    except OCRTextEngineUnavailableError:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="OCR Text V2 engine is unavailable.",
            error_code="ENGINE_UNAVAILABLE",
            message="OCR Text V2 engine is unavailable",
        )
    except Exception as exc:
        logger.exception("OCR V2 job %s failed", job_id)
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="OCR V2 job failed.",
            error_code="ENGINE_FAILURE",
            message="OCR V2 job failed",
        )
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        if claimed:
            _cleanup_input_objects([source_key])
        cleanup_paths(input_path)


def _run_searchable_pdf_job(
    job_id: str,
    language: str,
    source_files: list[dict[str, str]],
    source_name: str,
    language_mode: str = "EXPLICIT",
    languages: list[str] | None = None,
    language_usage: dict[str, float] | None = None,
) -> None:
    """Run ordered images through real word-level OCR and PDF rendering."""
    job = get_job(job_id)
    if job is None:
        _cleanup_input_objects([str(item.get("source_key", "")).strip() for item in source_files if isinstance(item, dict)])
        return
    if not source_files or any(not str(item.get("source_key", "")).strip() for item in source_files):
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="Ordered image input references are invalid.", error_code="INVALID_INPUT", message="Searchable PDF input validation failed")
        return

    owner_identity = job.owner_identity or (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    source_keys = [str(item["source_key"]) for item in source_files]
    if job.status == JobState.running:
        return
    if job.status in {JobState.succeeded, JobState.failed, JobState.cancelled, JobState.cancel_requested}:
        _cleanup_input_objects(source_keys)
        return
    local_inputs: list[str] = []
    source_pdf = temp_file_path(prefix="pdfnest-searchable-source-", suffix=".pdf")
    output_pdf = temp_file_path(prefix="pdfnest-searchable-output-", suffix=".pdf")
    result_key = f"jobs/ocr_v2/searchable_pdf/{job_id}.pdf"
    failed_pages: list[int] = []
    page_statuses: dict[str, str] = {}
    normalized_images: tuple[object, ...] = ()
    forensic_metadata: list[dict[str, Any]] = []
    acquired = False
    claimed = False
    stage = "JOB_START"

    try:
        check_cancellation(job_id)
        if claim_job(job_id) is None:
            return
        claimed = True
        check_cancellation(job_id)
        acquired, reason = acquire_lease(job_id, owner_identity)
        if not acquired:
            update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="OCR V2 execution capacity is unavailable.", error_code="ENGINE_UNAVAILABLE" if reason != "REDIS_ERROR" else "TASK_STORAGE_UNAVAILABLE", message="Searchable PDF job could not acquire execution capacity")
            return
        update_job(job_id, status=JobState.running, started_at=datetime.now(timezone.utc), progress=0, total_pages=len(source_files), message="Searchable PDF V2 job started")

        for index, item in enumerate(source_files):
            stage = "INPUT_DOWNLOAD"
            check_cancellation(job_id)
            suffix = Path(item.get("source_name", "image.png")).suffix or ".img"
            local_path = temp_file_path(prefix=f"pdfnest-searchable-input-{index}-", suffix=suffix)
            download_to_path(str(item["source_key"]), local_path)
            local_inputs.append(local_path)

        from app.core.native_operations import image_source_metadata as build_image_source_pdf
        from types import SimpleNamespace

        stage = "IMAGE_NORMALIZATION"
        normalized_images = build_image_source_pdf(local_inputs, source_pdf)
        for index, normalized in enumerate(normalized_images):
            normalized = SimpleNamespace(**normalized)
            metadata = {
                "page_index": index,
                "input_format": getattr(normalized, "format", ""),
                "normalized_width": getattr(normalized, "width", None),
                "normalized_height": getattr(normalized, "height", None),
                "input_mode": getattr(normalized, "input_mode", ""),
                "normalized_mode": getattr(normalized, "normalized_mode", ""),
                "exif_present": getattr(normalized, "exif_present", False),
                "exif_orientation": getattr(normalized, "exif_orientation", None),
                "alpha_present": getattr(normalized, "alpha_present", False),
                "canonical_pdf_width": getattr(normalized, "page_width", None),
                "canonical_pdf_height": getattr(normalized, "page_height", None),
            }
            forensic_metadata.append(metadata)
            emit_searchable_diagnostic(event="SOURCE_PAGE_METADATA", job_id=job_id, substage="PDF_RENDER_SOURCE_SETUP", fields=metadata)
        def on_page(done: int, total: int, page: object) -> None:
            check_cancellation(job_id)
            status = getattr(getattr(page, "status", None), "value", "FAILED")
            page_statuses[str(page.page_index)] = status
            if status == "FAILED":
                failed_pages.append(int(page.page_index))
            update_job(job_id, progress=int((done / max(1, total)) * 90), total_pages=total, completed_pages=done - len(failed_pages), failed_pages=failed_pages, current_page=page.page_index, page_statuses=page_statuses, message=f"Searchable PDF V2 processing page {done}/{total}")

        def after_ocr(result: object) -> None:
            nonlocal stage
            check_cancellation(job_id)
            for page in getattr(result, "pages", ()):
                valid_word_count = sum(
                    1
                    for token in page.tokens
                    if token.text.strip()
                    and token.bbox.width > 0
                    and token.bbox.height > 0
                    and token.bbox.x >= 0
                    and token.bbox.y >= 0
                    and token.bbox.x1 <= page.geometry.width + 1e-6
                    and token.bbox.y1 <= page.geometry.height + 1e-6
                )
                page_metadata = {
                    "page_index": page.page_index,
                    "ocr_token_count": len(page.tokens),
                    "valid_word_token_count": valid_word_count,
                    "reading_order_token_count": len(page.reading_order),
                }
                for source_metadata in forensic_metadata:
                    if source_metadata["page_index"] == page.page_index:
                        source_metadata.update(page_metadata)
                        break
                emit_searchable_diagnostic(event="OCR_PAGE_METADATA", job_id=job_id, substage="PDF_RENDER_PROFILE_CHECK", fields=page_metadata)
            _raise_primary_page_failure(result)
            stage = "PROFILE_VALIDATION"
            validation = getattr(result, "validation", None)
            if validation is None or not validation.valid:
                issue_codes = ";".join(issue.code for issue in getattr(validation, "issues", ()))
                raise ValueError(f"PROFILE_NOT_ELIGIBLE:{issue_codes}")
            stage = "PDF_RENDER"

        stage = "OCR"
        result = execute_searchable_pdf(
            source_pdf,
            output_pdf,
            language=language,
            language_mode=language_mode,
            languages=languages or [],
            language_usage=language_usage or {},
            cancellation_check=lambda: check_cancellation(job_id),
            page_progress_callback=on_page,
            after_ocr=after_ocr,
            diagnostic_job_id=job_id,
        )
        check_cancellation(job_id)
        stage = "ARTIFACT_PERSISTENCE"
        upload_path(output_pdf, result_key, content_type="application/pdf")
        size = Path(output_pdf).stat().st_size
        update_job(job_id, status=JobState.succeeded, finished_at=datetime.now(timezone.utc), progress=100, total_pages=len(result.pages), completed_pages=len(result.pages), failed_pages=[], current_page=None, page_statuses={str(page.page_index): page.status.value for page in result.pages}, result={"artifact_key": result_key, "artifact_name": f"{Path(source_name or 'document').stem}-searchable.pdf", "artifact_content_type": "application/pdf", "artifact_size": size}, message="Searchable PDF V2 job completed")
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException:
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), current_page=None, error_code="CANCELLED", message="Searchable PDF V2 job cancelled")
    except SearchablePdfEngineConfigurationError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="Searchable PDF engine configuration is invalid.", error_code="INVALID_CONFIGURATION", message="Searchable PDF job configuration is invalid")
    except SearchablePdfEngineUnavailableError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="Searchable PDF engine is unavailable.", error_code="ENGINE_UNAVAILABLE", message="Searchable PDF engine is unavailable")
    except Exception as exc:
        error_code = _searchable_failure_code(exc, stage)
        safe_message = _searchable_failure_message(error_code, stage)
        failure_fields = {
            "event": "SEARCHABLE_FAILURE",
            "job_id": job_id,
            "profile": "SEARCHABLE_PDF_V2",
            "page_count": len(source_files),
            "render_substage": getattr(exc, "substage", None) or stage,
            "exception_class": type(exc).__name__,
            "safe_exception_message": safe_exception_message(exc),
        }
        if error_code == "PDF_RENDER_FAILURE":
            substage = getattr(exc, "substage", None) or stage
            reason_code = getattr(exc, "reason_code", None) or "RENDER_FAILURE"
            failure_fields["render_substage"] = substage
            failure_fields["reason_code"] = reason_code
            emit_searchable_diagnostic(
                event="SEARCHABLE_FAILURE",
                job_id=job_id,
                substage=substage,
                fields={
                    "exception_class": type(exc).__name__,
                    "reason_code": reason_code,
                    "exception_message": safe_exception_message(exc),
                    "page_count": len(source_files),
                },
            )
            retain_failed_render_artifacts(
                job_id=job_id,
                source_pdf=source_pdf,
                output_pdf=output_pdf,
                metadata=forensic_metadata,
            )
        logger.exception("OCR_V2_SEARCHABLE_FAILURE %s", json.dumps(failure_fields, sort_keys=True))
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error=safe_message, error_code=error_code, message=safe_message)
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        if claimed:
            _cleanup_input_objects(source_keys)
        cleanup_paths(*local_inputs, source_pdf, output_pdf)


_DIAGNOSTIC_CODE_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_DIAGNOSTIC_MAX_FAILED_PAGES = 100


def _diagnostic_code(value: object) -> str:
    """Return a fixed engine code, never free text from the document."""
    text = str(getattr(value, "value", value))
    return text if _DIAGNOSTIC_CODE_PATTERN.fullmatch(text) else "OTHER"


def _log_structured_validation_failure(job_id: str, profile: str, result: object) -> None:
    """Log why a structured result failed the actor's acceptance check.

    Only codes, counts and page indexes are logged: no document text, file
    names or storage keys. The log must never change the job outcome.
    """
    try:
        pages = list(getattr(result, "pages", ()) or ())
        validation = getattr(result, "validation", None) or {}
        status_counts = Counter(_diagnostic_code(getattr(page, "status", None)) for page in pages)
        failed_pages = [
            getattr(page, "page_index", None)
            for page in pages
            if getattr(page, "status", None) not in {"SUCCESS", "BLANK"}
        ]
        issues = list(validation.get("issues", ()) or ()) + list(validation.get("errors", ()) or ())
        issue_codes = Counter(
            _diagnostic_code(issue.get("code") if isinstance(issue, dict) else issue) for issue in issues
        )
        engine = "sdk" if type(result).__module__.startswith("platen_document") else "internal"
        logger.warning(
            "OCR_V2_STRUCTURED_VALIDATION_FAILED job_id=%s profile=%s engine=%s page_count=%d "
            "status_counts=%s failed_pages=%s failed_page_count=%d validation_valid=%s issue_codes=%s",
            job_id,
            profile,
            engine,
            len(pages),
            dict(sorted(status_counts.items())),
            failed_pages[:_DIAGNOSTIC_MAX_FAILED_PAGES],
            len(failed_pages),
            bool(validation.get("valid")),
            dict(sorted(issue_codes.items())),
        )
    except Exception:
        logger.warning("OCR_V2_STRUCTURED_VALIDATION_FAILED job_id=%s profile=%s diagnostics_unavailable=true", job_id, profile)


def _run_structured_document_job(
    job_id: str,
    source_key: str,
    source_name: str,
    language: str,
    routing_policy: str,
    profile: str,
    language_mode: str = "EXPLICIT",
    languages: list[str] | None = None,
    language_usage: dict[str, float] | None = None,
) -> None:
    """Process a PDF into the canonical structured result through the OCR queue."""
    job = get_job(job_id)
    if job is None:
        _cleanup_input_objects([source_key])
        return
    if not source_key or source_key.startswith("/") or "\\" in source_key or ".." in source_key.split("/"):
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="Structured input reference is invalid.", error_code="INVALID_INPUT", message="Structured document input validation failed")
        return
    if job.status == JobState.running:
        return
    if job.status in {JobState.succeeded, JobState.failed, JobState.cancelled, JobState.cancel_requested}:
        _cleanup_input_objects([source_key])
        return

    owner_identity = job.owner_identity or (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    input_path = temp_file_path(prefix="pdfnest-structured-input-", suffix=Path(source_name or source_key).suffix or ".pdf")
    result_key = f"jobs/ocr_v2/structured/{profile.lower()}/{job_id}.json"
    acquired = False
    claimed = False
    stage = "JOB_START"
    markdown_text: str | None = None
    try:
        check_cancellation(job_id)
        if claim_job(job_id) is None:
            return
        claimed = True
        acquired, reason = acquire_lease(job_id, owner_identity)
        if not acquired:
            update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="Structured execution capacity is unavailable.", error_code="ENGINE_UNAVAILABLE" if reason != "REDIS_ERROR" else "TASK_STORAGE_UNAVAILABLE", message="Structured job could not acquire execution capacity")
            return
        update_job(job_id, progress=0, current_page=None, message=f"{profile} job started")
        download_to_path(source_key, input_path)
        check_cancellation(job_id)
        stage = "STRUCTURED_PROCESSING"

        def on_page(done: int, total: int, page: object) -> None:
            check_cancellation(job_id)
            update_job(
                job_id,
                progress=int((done / max(1, total)) * 90),
                total_pages=total,
                completed_pages=done,
                failed_pages=[],
                current_page=getattr(page, "page_index", None),
                page_statuses={str(index): "SUCCESS" for index in range(done)},
                warnings=list(getattr(page, "warnings", ())),
                message=f"{profile} processing page {done}/{total}",
            )

        if profile == "DOCUMENT_EXTRACTION_V2":
            result = execute_document_extraction(
                input_path,
                language=language,
                language_mode=language_mode,
                languages=languages or [],
                language_usage=language_usage or {},
                routing_policy=routing_policy,
                cancellation_check=lambda: check_cancellation(job_id),
                page_progress_callback=on_page,
            )
        elif profile == "PDF_MARKDOWN_V2":
            markdown_execution = execute_pdf_to_markdown(
                input_path,
                language=language,
                language_mode=language_mode,
                languages=languages or [],
                language_usage=language_usage or {},
                routing_policy=routing_policy,
                cancellation_check=lambda: check_cancellation(job_id),
                page_progress_callback=on_page,
            )
            result = markdown_execution.structured_result
            markdown_text = markdown_execution.markdown
        else:
            # This branch is retained for any future structured profile, and
            # deliberately stays on the frozen internal processor.
            from app.core.native_operations import structured_document

            result = structured_document(
                input_path,
                language=language,
                language_mode=language_mode,
                languages=languages or [],
                language_usage=language_usage or {},
                routing_policy=routing_policy,
                cancellation_check=lambda: check_cancellation(job_id),
                page_progress_callback=on_page,
            )
        result_payload = result.to_dict()
        if profile == "PDF_MARKDOWN_V2":
            result_payload["markdown"] = markdown_text
        serialized_result = json.dumps(result_payload, ensure_ascii=False)
        from app.core.ocr_v2.structured import structured_max_output_bytes
        serialized_size = len(serialized_result.encode("utf-8"))
        if serialized_size > structured_max_output_bytes():
            raise ValueError("structured OCR result exceeds the configured output limit")
        upload_text(serialized_result, result_key, content_type="application/json")
        page_statuses = {str(page.page_index): page.status for page in result.pages}
        if result.validation.get("valid") and all(page.status in {"SUCCESS", "BLANK"} for page in result.pages):
            update_job(
                job_id,
                status=JobState.succeeded,
                finished_at=datetime.now(timezone.utc),
                progress=100,
                total_pages=len(result.pages),
                completed_pages=sum(page.status in {"SUCCESS", "BLANK"} for page in result.pages),
                failed_pages=[],
                current_page=None,
                page_statuses=page_statuses,
                warnings=list(result.warnings),
                result={"artifact_key": result_key, "artifact_name": f"{Path(source_name or 'document').stem}.json", "artifact_content_type": "application/json", "artifact_size": serialized_size},
                message=f"{profile} job completed",
            )
        else:
            _log_structured_validation_failure(job_id, profile, result)
            update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), progress=100, total_pages=len(result.pages), completed_pages=sum(page.status in {"SUCCESS", "BLANK"} for page in result.pages), failed_pages=[page.page_index for page in result.pages if page.status not in {"SUCCESS", "BLANK"}], current_page=None, page_statuses=page_statuses, warnings=list(result.warnings), error="Structured document result did not pass validation.", error_code="STRUCTURED_OUTPUT_INVALID", result={"artifact_key": result_key, "artifact_name": f"{Path(source_name or 'document').stem}.json", "artifact_content_type": "application/json"}, message=f"{profile} validation failed")
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException:
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), current_page=None, error_code="CANCELLED", message=f"{profile} job cancelled")
    except DocumentExtractionEngineConfigurationError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="Document Extraction engine configuration is invalid.", error_code="INVALID_CONFIGURATION", message="Document Extraction job configuration is invalid")
    except DocumentExtractionEngineUnavailableError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="Document Extraction engine is unavailable.", error_code="ENGINE_UNAVAILABLE", message="Document Extraction engine is unavailable")
    except PdfToMarkdownEngineConfigurationError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="PDF-to-Markdown engine configuration is invalid.", error_code="INVALID_CONFIGURATION", message="PDF-to-Markdown job configuration is invalid")
    except PdfToMarkdownEngineUnavailableError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="PDF-to-Markdown engine is unavailable.", error_code="ENGINE_UNAVAILABLE", message="PDF-to-Markdown engine is unavailable")
    # An encrypted input is a terminal user error, not an engine failure: the
    # job is not retried (ocr_v2_job has max_retries=0 and this returns
    # normally) and the input is cleaned up by the finally block as usual.
    except PdfToMarkdownPasswordRequiredError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="This PDF is password-protected.", error_code="PASSWORD_REQUIRED", message=f"{profile} job requires a PDF password")
    except PdfToMarkdownWrongPasswordError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="The PDF password was rejected.", error_code="WRONG_PASSWORD", message=f"{profile} job PDF password was rejected")
    except Exception:
        logger.exception("OCR_V2_STRUCTURED_FAILURE job_id=%s profile=%s stage=%s", job_id, profile, stage)
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), current_page=None, error="Structured document processing failed.", error_code="STRUCTURED_ENGINE_UNAVAILABLE" if stage == "STRUCTURED_PROCESSING" else "ENGINE_FAILURE", message=f"{profile} job failed")
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        if claimed:
            _cleanup_input_objects([source_key])
        cleanup_paths(input_path)
@dramatiq.actor(queue_name="editor", max_retries=0, time_limit=600_000)
def editor_extract_job(
        job_id: str,
        source_key: str,
        password: str | None = None,
        source_name: str | None = None,
        ocr_v2: bool = False,
        consumer: str = "legacy",
        language_mode: str = "EXPLICIT",
        languages: list[str] | None = None,
) -> None:
    job = get_job(job_id)
    if job is None:
        return

    try:
        check_cancellation(job_id)
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Editor extract job %s cancelled before start: %s", job_id, exc)
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), message="Job cancelled")
        return

    owner_identity = job.owner_identity or (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    acquired = False
    input_path = None
    stage = "admission"
    started = time.monotonic()
    pages_completed = 0
    try:
        if claim_job(job_id) is None:
            # A cancellation can arrive between the initial check and claim.
            check_cancellation(job_id)
            return
        check_cancellation(job_id)
        acquired, reason = acquire_lease(job_id, owner_identity)
        if not acquired:
            storage_unavailable = reason == "REDIS_ERROR"
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                error="Editor job storage is temporarily unavailable. Please retry."
                if storage_unavailable else "Editor extraction capacity is busy. Please retry shortly.",
                error_code="TASK_STORAGE_UNAVAILABLE" if storage_unavailable else "EDITOR_OCR_BUSY",
                message="Editor extraction could not start",
            )
            return

        input_suffix = Path(source_name or source_key).suffix or ".pdf"
        input_path = temp_file_path(prefix="pdfnest-source-", suffix=input_suffix)
        update_job(job_id, progress=0, message="Editor extraction started")
        stage = "source_download"
        check_cancellation(job_id)
        download_to_path(source_key, input_path)
        source_sha256 = _sha256_file(input_path)
        check_cancellation(job_id)
        def report_editor_page(done: int, total: int, _page: object) -> None:
            nonlocal pages_completed
            pages_completed = done
            if not ocr_v2:
                return
            progress = min(90, 20 + int((done / max(1, total)) * 70))
            update_job(
                job_id,
                progress=progress,
                current_page=done,
                total_pages=total,
                message=f"OCR V2 editor page {done} of {total} analyzed",
            )

        if consumer == LEGACY_EDITOR_CONSUMER:
            extractor = execute_legacy_editor_ocr
        elif ocr_v2 and consumer == EDITOR_OCR_CONSUMER_GENERAL_EDITOR:
            extractor = execute_editor_ocr
        elif ocr_v2 and consumer == STUDIO_EDITOR_EXTRACTION_CONSUMER:
            extractor = execute_studio_editor_extraction
        elif ocr_v2:
            extractor = extract_document_v2
        else:
            extractor = extract_document

        extractor_kwargs: dict[str, Any] = {
            "cancellation_check": lambda: check_cancellation(job_id),
        }
        if ocr_v2:
            extractor_kwargs["page_progress_callback"] = report_editor_page
            extractor_kwargs["language_mode"] = language_mode
            extractor_kwargs["languages"] = languages or ["eng"]
        stage = "layout_extraction"
        result = extractor(input_path, password, **extractor_kwargs)
        check_cancellation(job_id)
        if ocr_v2:
            from app.core.native_operations import editor_colors
            from app.core.editor_ocr_projection import (
                merge_native_editor_colors,
                native_editor_color_probe,
            )
            color_probe = native_editor_color_probe(result)
            if color_probe["pages"]:
                stage = "native_color_sampling"
                color_result = editor_colors(
                    color_probe, input_path, password,
                    visible_geometry=consumer != EDITOR_OCR_CONSUMER_GENERAL_EDITOR,
                    cancellation_check=lambda: check_cancellation(job_id),
                )
                result = merge_native_editor_colors(result, color_result)
            if _sha256_file(input_path) != source_sha256:
                raise ValueError("source changed during extraction")

        if (
            ocr_v2
            and consumer == EDITOR_OCR_CONSUMER_GENERAL_EDITOR
            and type(result) is dict
            and result.get("schema_version") == "ocr_v2_editor_layout.v1"
            and type(result.get("pages")) is list
        ):
            language_mode = str(result.get("language_mode") or language_mode or "EXPLICIT")
            selected_languages = result.get("languages") or languages or ["eng"]
            engine_fingerprint = editor_engine_fingerprint(
                configured_editor_ocr_engine(), language_mode, list(selected_languages)
            )
            result["word_edit_protocols"] = [WORD_EDIT_PROTOCOL]
            result["word_edit_baseline"] = build_word_edit_baseline(
                job_id, source_sha256, engine_fingerprint, result
            )

        # The extract layout is public editor data. Storage keys remain inside
        # the worker lifecycle and must not be returned as source trackers.

        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            result=result,
            message="OCR V2 editor extraction completed" if ocr_v2 else "Editor extraction completed",
        )
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Editor extract job %s cancelled: %s", job_id, exc)
        update_job(
            job_id,
            status=JobState.cancelled,
            finished_at=datetime.now(timezone.utc),
            message="Editor extraction cancelled",
        )
        return
    except StudioEditorExtractionEngineConfigurationError:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="Studio editor extraction engine configuration is invalid.",
            error_code="INVALID_CONFIGURATION",
            message="Studio editor extraction engine configuration is invalid",
        )
        return
    except EditorLanguageRequiredError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="Automatic language detection was uncertain. Choose an OCR language and retry.", error_code="LANGUAGE_REQUIRED", message="Editor OCR language selection required")
        return
    except EditorLanguageConfigurationError:
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="Editor OCR language configuration is invalid.", error_code="INVALID_CONFIGURATION", message="Editor OCR language configuration is invalid")
        return
    except (EditorOcrEngineConfigurationError, LegacyEditorOcrEngineConfigurationError):
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="Editor OCR engine configuration is invalid.",
            error_code="INVALID_CONFIGURATION",
            message="Editor OCR engine configuration is invalid",
        )
        return
    except OCRTimeoutError as exc:
        busy = isinstance(exc, NativeCapacityTimeoutError)
        error = "Editor extraction capacity is busy. Please retry shortly."
        if not busy:
            error = "Editor extraction reached its processing time limit. Try a smaller page range or split the PDF."
            if ocr_v2 and language_mode == "AUTO":
                error = "Editor extraction reached its processing time limit. Choose the OCR languages explicitly or split the PDF."
        logger.warning(
            "Editor native extraction deadline job=%s stage=%s busy=%s completed_pages=%d elapsed_seconds=%.2f",
            job_id, stage, busy, pages_completed, time.monotonic() - started,
        )
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error=error,
            error_code="EDITOR_OCR_BUSY" if busy else "EDITOR_OCR_TIMEOUT",
            message="Editor extraction could not start" if busy else "Editor extraction timed out",
        )
        return
    except Exception as exc:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="OCR V2 editor extraction failed." if (ocr_v2 or consumer == LEGACY_EDITOR_CONSUMER) else str(exc),
            error_code="ENGINE_UNAVAILABLE" if isinstance(exc, EngineUnavailableError) else ("EDITOR_EXTRACTION_INVALID" if (ocr_v2 or consumer == LEGACY_EDITOR_CONSUMER) else None),
            message="OCR V2 editor extraction failed" if (ocr_v2 or consumer == LEGACY_EDITOR_CONSUMER) else "Editor extraction failed",
        )
        if is_non_retryable_error(exc):
            logger.warning("Non-retryable PDF error in job %s: %s", job_id, exc)
            return
        raise
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        if input_path is not None:
            cleanup_paths(input_path)


@dramatiq.actor(queue_name="editor", max_retries=3, time_limit=600_000)
def editor_compile_job(
        job_id: str,
        source_key: str,
        pages_json_key: str,
        source_name: str | None = None,
) -> None:
    job = get_job(job_id)
    if job is None:
        return

    try:
        check_cancellation(job_id)
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Editor compile job %s cancelled before start: %s", job_id, exc)
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), message="Job cancelled")
        return

    owner_identity = (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    acquired, reason = acquire_lease(job_id, owner_identity)
    if not acquired:
        logger.warning("Execution capacity full (%s) for job %s. Retrying...", reason, job_id)
        raise Retry(message=f"Execution capacity full: {reason}", delay=5000)

    input_suffix = Path(source_name or source_key).suffix or ".pdf"
    input_path = temp_file_path(prefix="pdfnest-source-", suffix=input_suffix)
    pages_json_path = temp_file_path(prefix="pdfnest-layout-", suffix=".json")
    output_pdf_path = temp_file_path(prefix="pdfnest-editor-output-", suffix=".pdf")

    update_job(
        job_id,
        status=JobState.running,
        started_at=datetime.now(timezone.utc),
        progress=0,
        message="Editor compile started",
    )

    try:
        check_cancellation(job_id)
        download_to_path(source_key, input_path)
        download_to_path(pages_json_key, pages_json_path)
        check_cancellation(job_id)

        compile_document(input_path, output_pdf_path, pages_json_path, cancellation_check=lambda: check_cancellation(job_id))
        check_cancellation(job_id)

        output_key = build_key("jobs/editor/output", suffix=".pdf")
        upload_path(output_pdf_path, output_key, content_type="application/pdf")

        download_name = f"edited_{Path(source_name or 'document.pdf').stem}.pdf"

        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            result={
                "artifact_key": output_key,
                "artifact_name": download_name,
            },
            message="Editor compile completed",
        )
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Editor compile job %s cancelled: %s", job_id, exc)
        update_job(
            job_id,
            status=JobState.cancelled,
            finished_at=datetime.now(timezone.utc),
            message="Editor compile cancelled",
        )
        return
    except Exception as exc:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error=str(exc),
            message="Editor compile failed",
        )
        if is_non_retryable_error(exc):
            logger.warning("Non-retryable PDF error in job %s: %s", job_id, exc)
            return
        raise
    finally:
        release_lease(job_id, owner_identity)
        cleanup_paths(input_path, pages_json_path, output_pdf_path)


@dramatiq.actor(queue_name="editor", max_retries=0, time_limit=600_000)
def editor_word_edit_compile_job(job_id: str, envelope: dict[str, Any]) -> None:
    """Validate frozen intent, compile supported scans, and publish a verified PDF."""
    job = get_job(job_id)
    if job is None:
        return

    payload = job.payload or {}
    owner_identity = job.owner_identity or payload.get("ownerIdentity") or "guest:anonymous"
    acquired, reason = acquire_lease(job_id, owner_identity)
    if not acquired:
        logger.warning("Execution capacity full (%s) for word edit job %s. Retrying...", reason, job_id)
        raise Retry(message=f"Execution capacity full: {reason}", delay=5000)

    source_path = temp_file_path(prefix="pdfnest-word-source-", suffix=".pdf")
    output_pdf_path = temp_file_path(prefix="pdfnest-word-output-", suffix=".pdf")
    update_job(
        job_id,
        status=JobState.running,
        started_at=datetime.now(timezone.utc),
        progress=0,
        message="Word edit request validation started",
    )
    try:
        check_cancellation(job_id)
        extraction_id = envelope.get("extraction_job_id") if type(envelope) is dict else None
        extraction = get_job(extraction_id) if type(extraction_id) is str else None
        validated = validate_word_edit_request(envelope, extraction)
        source_key = validated["source_tracker"]
        download_to_path(source_key, source_path)
        check_cancellation(job_id)

        extraction_result = extraction.result or {}
        expected_source_sha = extraction_result["word_edit_baseline"]["source_sha256"]
        if _sha256_file(source_path) != expected_source_sha:
            raise WordEditProtocolError("source bytes no longer match the extraction baseline")
        resolved_targets = resolve_word_edit_targets(validated, extraction_result)

        update_job(job_id, progress=50, message="Word edit request validated against frozen extraction")
        expected_transport_digest = native_transport_digest(validated)
        receipt = validate_word_edit_transport(input_path=str(source_path), envelope=validated)
        if (
            type(receipt) is not dict
            or receipt.get("protocol") != WORD_EDIT_PROTOCOL
            or receipt.get("extraction_job_id") != validated["extraction_job_id"]
            or receipt.get("baseline_digest") != validated["baseline_digest"]
            or receipt.get("operation_count") != len(validated["edits"])
            or receipt.get("transport_digest") != expected_transport_digest
            or receipt.get("source_sha256") != expected_source_sha
        ):
            raise WordEditProtocolError("isolated word edit transport receipt did not match the validated request")

        update_job(job_id, progress=60, message="Compiling localized scanned-word corrections")
        # temp_file_path creates an empty file; the isolated compiler requires
        # a fresh destination so it can atomically publish a verified PDF.
        cleanup_paths(output_pdf_path)
        compiled = compile_scanned_word_edits(
            str(source_path),
            str(output_pdf_path),
            validated,
            resolved_targets,
            expected_source_sha,
            cancellation_check=lambda: check_cancellation(job_id),
        )
        check_cancellation(job_id)
        if type(compiled) is not dict or compiled.get("status") != "EDITED":
            cleanup_paths(output_pdf_path)
            diagnostic = summarize_candidate_validation_failure(job_id, compiled)
            if diagnostic is not None:
                logger.warning(
                    "word_edit_candidate_validation_failed %s",
                    json.dumps(diagnostic, sort_keys=True, separators=(",", ":")),
                )
            error_code = compiled.get("error_code") if type(compiled) is dict else None
            if type(error_code) is not str or not error_code:
                error_code = "WORD_EDIT_CANDIDATE_INVALID"
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                progress=100,
                result={
                    "transport_receipt": receipt,
                    "validated_operation_count": len(validated["edits"]),
                },
                error="The selected-word edit could not be applied safely to this PDF. No downloadable PDF was produced.",
                error_code=error_code,
                message="The scanned-word edit was refused by the compiler",
            )
            return

        if not Path(output_pdf_path).is_file() or _sha256_file(output_pdf_path) != compiled.get("artifact_sha256"):
            cleanup_paths(output_pdf_path)
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                result={"transport_receipt": receipt},
                error="The compiled candidate did not pass artifact identity checks.",
                error_code="WORD_EDIT_CANDIDATE_INVALID",
                message="Compiled artifact validation failed",
            )
            return
        with fitz.open(output_pdf_path) as candidate:
            if len(candidate) != len(extraction_result.get("pages", [])):
                cleanup_paths(output_pdf_path)
                update_job(
                    job_id,
                    status=JobState.failed,
                    finished_at=datetime.now(timezone.utc),
                    result={"transport_receipt": receipt},
                    error="The compiled candidate page count did not match the validated source.",
                    error_code="WORD_EDIT_CANDIDATE_INVALID",
                    message="Compiled artifact validation failed",
                )
                return

        candidate_selection = None
        if os.getenv("ENABLE_CANDIDATE_WORD_SELECTION", "").strip().lower() == "true":
            try:
                candidate_selection = inspect_candidate_selection(
                    input_path=str(output_pdf_path), artifact_sha256=compiled["artifact_sha256"],
                    cancellation_check=lambda: check_cancellation(job_id),
                )
                if (
                    type(candidate_selection) is not dict
                    or candidate_selection.get("version") != "platen_candidate_words.v1"
                    or candidate_selection.get("artifact_sha256") != compiled["artifact_sha256"]
                ):
                    candidate_selection = None
            except JobCancelledException:
                raise
            except Exception:
                # Selection is optional; an unqualified text layer must not
                # replace or invalidate the independently verified PDF image.
                logger.warning("Candidate text selection unavailable; image-only preview retained")
        check_cancellation(job_id)
        if _sha256_file(output_pdf_path) != compiled["artifact_sha256"]:
            cleanup_paths(output_pdf_path)
            raise WordEditProtocolError("candidate changed during read-only inspection")
        output_key = build_key("jobs/editor/word-edit/output", suffix=".pdf")
        upload_path(output_pdf_path, output_key, content_type="application/pdf")
        source_name = (extraction.payload or {}).get("source_name") or "document.pdf"
        download_name = f"edited_{Path(source_name).stem}.pdf"
        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            total_pages=compiled["page_count"],
            completed_pages=compiled["page_count"],
            result={
                "transport_receipt": receipt,
                "validated_operation_count": len(validated["edits"]),
                "artifact_key": output_key,
                "artifact_name": download_name,
                "artifact_sha256": compiled["artifact_sha256"],
                "page_count": compiled["page_count"],
                "compiler_protocol": compiled["protocol"],
                "source_sha256": expected_source_sha,
                "baseline_digest": validated["baseline_digest"],
                "target_results": compiled["target_results"],
                "candidate_selection": candidate_selection,
                "outside_changed_pixels_144dpi": compiled["outside_changed_pixels_144dpi"],
                "outside_changed_pixels_by_dpi": compiled["outside_changed_pixels_by_dpi"],
            },
            message="Scanned-word edit compilation completed",
        )
    except JobCancelledException:
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), message="Word edit request cancelled")
    except WordEditProtocolError as exc:
        logger.warning("Rejected word edit request for job %s: %s", job_id, exc)
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="The word edit request did not match its trusted extraction baseline.",
            error_code="WORD_EDIT_BASELINE_MISMATCH",
            message="Word edit baseline validation failed",
        )
    except Exception:
        logger.exception("Word edit transport failed for job %s", job_id)
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="The word edit request could not cross the isolated worker boundary.",
            error_code="WORD_EDIT_TRANSPORT_FAILED",
            message="Word edit transport failed",
        )
    finally:
        release_lease(job_id, owner_identity)
        cleanup_paths(source_path, output_pdf_path)


def _markup_public_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, (OcrMarkupEngineConfigurationError, OcrMarkupEngineUnavailableError, EngineUnavailableError)):
        return "ENGINE_UNAVAILABLE", "The OCR engine is currently unavailable."
    if isinstance(exc, WordGeometryUnavailableError):
        return "WORD_GEOMETRY_NOT_AVAILABLE", "Text selection is unavailable because genuine word geometry was not produced."
    if isinstance(exc, TextNotFoundError):
        return "TEXT_NOT_FOUND", "The requested text was not found."
    if isinstance(exc, AnnotationWriteError):
        return "ANNOTATION_WRITE_FAILURE", "The requested PDF annotation could not be written."
    if isinstance(exc, MarkupError):
        return "PROFILE_NOT_ELIGIBLE", "The document is not eligible for automatic OCR-aware markup."
    if isinstance(exc, OCRTimeoutError):
        return "TIMEOUT", "Markup processing timed out."
    return "ENGINE_FAILURE", "OCR-aware markup could not be completed."


@dramatiq.actor(queue_name="ocr", max_retries=0, time_limit=900_000)
def _run_markup_v2_job(
        job_id: str,
        source_key: str,
        source_name: str,
        language: str,
        action: str,
        mode: str,
        query: str,
        color: str,
        language_mode: str = "EXPLICIT",
        languages: list[str] | None = None,
        language_usage: dict[str, float] | None = None,
        selection: dict[str, object] | None = None,
) -> None:
    job = get_job(job_id)
    if job is None:
        _cleanup_input_objects([source_key])
        return
    owner_identity = job.owner_identity or (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    input_path = temp_file_path(prefix="pdfnest-ocr-v2-markup-input-", suffix=Path(source_name or source_key).suffix or ".pdf")
    output_path = temp_file_path(prefix="pdfnest-ocr-v2-markup-output-", suffix=".pdf")
    acquired = False
    claimed = False
    try:
        check_cancellation(job_id)
        if claim_job(job_id) is None:
            return
        claimed = True
        acquired, reason = acquire_lease(job_id, owner_identity)
        if not acquired:
            update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error="OCR-aware markup execution capacity is unavailable.", error_code="ENGINE_UNAVAILABLE" if reason != "REDIS_ERROR" else "TASK_STORAGE_UNAVAILABLE", message="Markup V2 could not acquire execution capacity")
            return
        update_job(job_id, status=JobState.running, started_at=datetime.now(timezone.utc), progress=0, total_pages=job.total_pages, message="OCR-aware markup started")
        download_to_path(source_key, input_path)

        cleaned_color = color.strip().lstrip("#")
        if len(cleaned_color) != 6:
            raise ValueError("invalid markup color")
        rgb = tuple(int(cleaned_color[index:index + 2], 16) / 255 for index in (0, 2, 4))

        def on_progress(done: int, total: int) -> None:
            check_cancellation(job_id)
            update_job(job_id, progress=int(done / max(1, total) * 90), total_pages=total, completed_pages=done, current_page=max(0, done - 1), message=f"OCR-aware markup analyzing page {done}/{total}")

        execution = execute_ocr_markup(input_path, output_path, action=action, query=query, selection=selection, language=language, language_mode=language_mode, languages=languages or [], language_usage=language_usage or {}, mode=mode, color=rgb, cancellation_check=lambda: check_cancellation(job_id), progress_callback=on_progress)
        check_cancellation(job_id)
        output_key = f"jobs/ocr_v2/markup/{action}/{job_id}.pdf"
        upload_path(output_path, output_key, content_type="application/pdf")
        artifact_name = f"{action}_{Path(source_name or 'document').stem}.pdf"
        metadata = execution.to_dict()
        result_key = f"jobs/ocr_v2/markup/{action}/{job_id}.json"
        upload_text(json.dumps(metadata, ensure_ascii=False), result_key)
        update_job(job_id, status=JobState.succeeded, finished_at=datetime.now(timezone.utc), progress=100, total_pages=execution.page_count, completed_pages=execution.page_count, current_page=None, page_statuses={str(index): "SUCCESS" for index in range(execution.page_count)}, result={"artifact_key": output_key, "artifact_name": artifact_name, "artifact_content_type": "application/pdf", "metadata_key": result_key, "action": action}, message="OCR-aware markup completed")
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException:
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), error_code="CANCELLED", message="OCR-aware markup cancelled")
    except Exception as exc:
        code, message = _markup_public_error(exc)
        logger.exception("OCR V2 markup job %s failed", job_id)
        update_job(job_id, status=JobState.failed, finished_at=datetime.now(timezone.utc), error=message, error_code=code, message="OCR-aware markup failed")
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        if claimed:
            _cleanup_input_objects([source_key])
        cleanup_paths(input_path, output_path)


@dramatiq.actor(queue_name="markup", max_retries=3, time_limit=900_000)
def markup_highlight_job(job_id: str, source_key: str, payload_key: str, source_name: str | None = None) -> None:
    _run_markup_job(job_id, source_key, payload_key, source_name, action="highlight")


@dramatiq.actor(queue_name="markup", max_retries=3, time_limit=900_000)
def markup_underline_job(job_id: str, source_key: str, payload_key: str, source_name: str | None = None) -> None:
    _run_markup_job(job_id, source_key, payload_key, source_name, action="underline")


@dramatiq.actor(queue_name="markup", max_retries=3, time_limit=900_000)
def markup_strikeout_job(job_id: str, source_key: str, payload_key: str, source_name: str | None = None) -> None:
    _run_markup_job(job_id, source_key, payload_key, source_name, action="strikeout")


def _run_markup_job(
        job_id: str,
        source_key: str,
        payload_key: str,
        source_name: str | None,
        action: str,
) -> None:
    job = get_job(job_id)
    if job is None:
        return

    try:
        check_cancellation(job_id)
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Markup job %s cancelled before start: %s", job_id, exc)
        update_job(job_id, status=JobState.cancelled, finished_at=datetime.now(timezone.utc), message="Job cancelled")
        return

    owner_identity = (job.payload or {}).get("ownerIdentity") or "guest:anonymous"
    acquired, reason = acquire_lease(job_id, owner_identity)
    if not acquired:
        logger.warning("Execution capacity full (%s) for job %s. Retrying...", reason, job_id)
        raise Retry(message=f"Execution capacity full: {reason}", delay=5000)

    input_suffix = Path(source_name or source_key).suffix or ".pdf"
    input_path = temp_file_path(prefix="pdfnest-source-", suffix=input_suffix)
    payload_path = temp_file_path(prefix=f"pdfnest-{action}-payload-", suffix=".json")
    output_pdf_path = temp_file_path(prefix=f"pdfnest-{action}-output-", suffix=".pdf")

    update_job(
        job_id,
        status=JobState.running,
        started_at=datetime.now(timezone.utc),
        progress=0,
        message=f"{action.title()} job started",
    )

    try:
        check_cancellation(job_id)
        download_to_path(source_key, input_path)
        download_to_path(payload_key, payload_path)
        check_cancellation(job_id)

        with open(payload_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

        boxes = payload.get("boxes", []) or []
        mode = payload.get("mode", "smart")
        file_password = payload.get("file_password")
        studio_processing_summary: dict[str, object] | None = None
        studio_processing_engine = "unknown"

        def on_progress(done: int, total: int) -> None:
            check_cancellation(job_id)
            progress = int((done / max(1, total)) * 100)
            update_job(
                job_id,
                progress=progress,
                message=f"{action.title()} processing {done}/{total}",
            )

        route = _markup_processing_route(payload)
        if route == LEGACY_MARKUP_CONSUMER:
            execute_legacy_markup(
                input_path=input_path,
                output_path=output_pdf_path,
                boxes=boxes,
                action=action,
                mode=mode,
                password=file_password,
                cancellation_check=lambda: check_cancellation(job_id),
                progress_callback=on_progress,
            )
        elif route == "studio_ocr_v2":
            studio_result = execute_studio_markup_region_ocr(
                input_path=input_path,
                output_path=output_pdf_path,
                boxes=boxes,
                action=action,  # type: ignore[arg-type]
                mode=mode,      # type: ignore[arg-type]
                password=file_password,
                cancellation_check=lambda: check_cancellation(job_id),
                progress_callback=on_progress,
            )
            processing_summary = studio_result.get("_processing_telemetry")
            if isinstance(processing_summary, dict):
                studio_processing_summary = dict(processing_summary)
                studio_processing_engine = str(studio_processing_summary.pop("engine", "unknown"))
        else:
            with raster_policy(None, lambda: check_cancellation(job_id)):
                process_markup_pdf(
                    input_path=input_path,
                    output_path=output_pdf_path,
                    boxes=boxes,
                    action=action,  # type: ignore[arg-type]
                    mode=mode,      # type: ignore[arg-type]
                    password=file_password,
                    progress_callback=on_progress,
                )
        check_cancellation(job_id)

        output_key = build_key(f"jobs/markup/{action}/output", suffix=".pdf")
        upload_path(output_pdf_path, output_key, content_type="application/pdf")

        if studio_processing_summary is not None:
            emit_studio_markup_processing_summary(
                job_id=job_id,
                action=action,
                mode=str(mode).strip().lower(),
                engine=studio_processing_engine,
                summary=studio_processing_summary,
            )

        download_name = f"{action}_{Path(source_name or 'document.pdf').stem}.pdf"

        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            result={
                "artifact_key": output_key,
                "artifact_name": download_name,
                "action": action,
            },
            message=f"{action.title()} job completed",
        )
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("Markup job %s cancelled: %s", job_id, exc)
        update_job(
            job_id,
            status=JobState.cancelled,
            finished_at=datetime.now(timezone.utc),
            message=f"{action.title()} job cancelled",
        )
        return
    except LegacyMarkupOcrEngineConfigurationError:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="Legacy markup OCR engine configuration is invalid.",
            error_code="INVALID_CONFIGURATION",
            message=f"{action.title()} engine configuration is invalid",
        )
        return
    except StudioMarkupRegionOcrEngineConfigurationError:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="Studio region markup OCR engine configuration is invalid.",
            error_code="INVALID_CONFIGURATION",
            message=f"{action.title()} engine configuration is invalid",
        )
        return
    except Exception as exc:
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error=str(exc),
            message=f"{action.title()} job failed",
        )
        if is_non_retryable_error(exc):
            logger.warning("Non-retryable PDF error in markup job %s: %s", job_id, exc)
            return
        raise
    finally:
        release_lease(job_id, owner_identity)
        cleanup_paths(input_path, payload_path, output_pdf_path)


# Match the other actors' five-second capacity backoff, but keep a bounded
# budget inside the claimed invocation so broker exhaustion cannot strand it.
_MARKDOWN_LEASE_ATTEMPTS = 4
_MARKDOWN_LEASE_RETRY_SECONDS = 5


@dramatiq.actor(queue_name="conversion", max_retries=3)
def pdf_to_markdown_job(
    job_id: str,
    source_key: str,
    file_password: str | None = None,
    lang: str = "eng",
    include_annotations: bool = False,
    embed_images: bool = False,
    source_name: str | None = None,
) -> None:
    job = get_job(job_id)
    if job is None:
        return

    owner_identity = getattr(job, "owner_identity", None) or "anonymous"
    claimed = False
    acquired = False
    input_path = output_md_path = None

    try:
        check_cancellation(job_id)
        # The lease is task-scoped and accepts ALREADY_ACQUIRED. It cannot
        # arbitrate duplicate deliveries; win the existing atomic claim first.
        if claim_job(job_id) is None:
            check_cancellation(job_id)
            return
        claimed = True

        for attempt in range(_MARKDOWN_LEASE_ATTEMPTS):
            check_cancellation(job_id)
            acquired, reason = acquire_lease(job_id, owner_identity)
            if acquired:
                break
            if attempt + 1 < _MARKDOWN_LEASE_ATTEMPTS:
                time.sleep(_MARKDOWN_LEASE_RETRY_SECONDS)

        if not acquired:
            check_cancellation(job_id)
            update_job(
                job_id,
                status=JobState.failed,
                finished_at=datetime.now(timezone.utc),
                error="PDF to Markdown execution capacity is unavailable. Try again later.",
                error_code="TASK_STORAGE_UNAVAILABLE" if reason == "REDIS_ERROR" else "ENGINE_UNAVAILABLE",
                message="PDF to Markdown admission failed",
            )
            # Cancellation remains sticky in the store, including a request
            # racing the failed-state write above. Finish that transition too.
            check_cancellation(job_id)
            return

        check_cancellation(job_id)
        update_job(
            job_id,
            status=JobState.running,
            progress=5,
            message="Starting PDF to Markdown job",
        )
        input_path = temp_file_path("md-job-input-", ".pdf")
        output_md_path = temp_file_path("md-job-output-", ".md")
        check_cancellation(job_id)
        download_to_path(source_key, input_path)
        check_cancellation(job_id)

        def on_progress(pct: int, msg: str) -> None:
            check_cancellation(job_id)
            update_job(job_id, progress=pct, message=msg)

        markdown_text = convert_pdf_to_markdown(
            input_path=input_path,
            password=file_password,
            lang=lang,
            include_annotations=include_annotations,
            embed_images=embed_images,
            cancellation_check=lambda: check_cancellation(job_id),
            progress_cb=on_progress,
        )

        with open(output_md_path, "w", encoding="utf-8") as f:
            f.write(markdown_text)

        check_cancellation(job_id)

        output_key = build_key("jobs/markdown/output", suffix=".md")
        upload_path(output_md_path, output_key, content_type="text/markdown; charset=utf-8")

        download_name = f"{Path(source_name or 'document.pdf').stem}.md"

        update_job(
            job_id,
            status=JobState.succeeded,
            finished_at=datetime.now(timezone.utc),
            progress=100,
            result={
                "artifact_key": output_key,
                "artifact_name": download_name,
            },
            message="PDF to Markdown conversion completed",
        )
    except (RasterAdmissionError, ConfigurationError) as exc:
        _record_raster_failure(job_id, exc)
        return
    except JobCancelledException as exc:
        logger.info("PDF to Markdown job %s cancelled: %s", job_id, exc)
        update_job(
            job_id,
            status=JobState.cancelled,
            finished_at=datetime.now(timezone.utc),
            message="PDF to Markdown job cancelled",
        )
        return
    except Exception as exc:
        if not claimed:
            # A failed/ambiguous store claim is not authority to finalize a
            # job that another delivery may own. Let bounded broker retries
            # handle storage recovery without starting document processing.
            raise
        update_job(
            job_id,
            status=JobState.failed,
            finished_at=datetime.now(timezone.utc),
            error="PDF to Markdown conversion failed. Try again later.",
            error_code="CONVERSION_FAILED",
            message="PDF to Markdown job failed",
        )
        if is_non_retryable_error(exc):
            logger.warning("Non-retryable PDF error in markdown job %s: %s", job_id, exc)
            return
        raise
    finally:
        if acquired:
            release_lease(job_id, owner_identity)
        cleanup_paths(input_path, output_md_path)
