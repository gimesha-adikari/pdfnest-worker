"""Controlled PDF-to-Markdown V2 engine selection for PDFNest.

The durable structured actor remains responsible for PDFNest storage, jobs,
ownership, progress, cancellation, and result persistence.  This module owns
only the PDF-to-Markdown consumer boundary.  The internal structured processor
and Markdown renderer remain the default; the standalone SDK is an explicit
opt-in.
"""

from __future__ import annotations

from app.core.sdk_raster import guard_sdk_processor

import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


PDF_TO_MARKDOWN_ENGINE_ENV = "PDF_TO_MARKDOWN_ENGINE"
DEFAULT_PDF_TO_MARKDOWN_ENGINE = "internal"
SUPPORTED_PDF_TO_MARKDOWN_ENGINES = frozenset({"internal", "sdk"})

logger = logging.getLogger(__name__)

CancellationCheck = Callable[[], None]
PageProgressCallback = Callable[[int, int, object], None]


class PdfToMarkdownEngineConfigurationError(ValueError):
    """The PDF-to-Markdown engine selector is missing or unsupported."""


class PdfToMarkdownEngineUnavailableError(RuntimeError):
    """The explicitly selected PDF-to-Markdown engine cannot be loaded."""


# Both password errors are raised inside the native child and rebuilt in the
# parent by class name (this module is listed in native_isolation's
# _ERROR_MODULES), which calls ``cls(message)``: keep a single-message
# constructor. Messages are fixed strings and never contain the password.
# Both are also ``ValueError`` so callers of the former bare ValueError still
# match.
PASSWORD_REQUIRED_MESSAGE = "PDF password authentication failed: the PDF is encrypted and no password was given"
WRONG_PASSWORD_MESSAGE = "PDF password authentication failed: the password was rejected"


class PdfToMarkdownPasswordRequiredError(ValueError):
    """The PDF is encrypted and no password was supplied."""

    def __init__(self, message: str = PASSWORD_REQUIRED_MESSAGE) -> None:
        super().__init__(message)


class PdfToMarkdownWrongPasswordError(ValueError):
    """The PDF is encrypted and the supplied password was rejected."""

    def __init__(self, message: str = WRONG_PASSWORD_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class PdfToMarkdownExecution:
    """The canonical structured result and its one-pass Markdown projection."""

    structured_result: Any
    markdown: str


def _structured_content_length(result: Any) -> int:
    """Return a semantic-content signal for a structured result.

    The actor persists both the canonical structured result and its Markdown
    projection. A short projection is suspicious only when that canonical
    result contains materially more text. Keep this schema-light so worker
    result classes and structurally compatible SDK objects are both handled.
    """

    pages = getattr(result, "pages", None)
    elements: list[Any] = []
    if pages is not None:
        for page in pages or ():
            elements.extend(getattr(page, "elements", ()) or ())
    if not elements:
        elements.extend(getattr(result, "elements", ()) or ())

    text_parts: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, Mapping):
            direct = value.get("text")
            if direct is not None:
                text = str(direct).strip()
                if text:
                    text_parts.append(text)
            for key in ("headers", "rows", "items", "cells"):
                if key in value:
                    collect(value[key])
            return
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            for item in value:
                collect(item)

    for element in elements:
        text = str(getattr(element, "text", "") or "").strip()
        if text:
            text_parts.append(text)
        collect(getattr(element, "data", {}) or {})

    return len(" ".join(text_parts).strip())


def _repair_markdown_projection(execution: PdfToMarkdownExecution) -> PdfToMarkdownExecution:
    """Repair a truncated projection without extracting the PDF twice.

    A production run persisted a one-character Markdown sentinel even though
    the same job's structured result contained OCR elements. Re-rendering that
    canonical result at this boundary preserves the V2 contract and avoids a
    silent fallback to the unrelated classic converter.
    """

    projected = str(execution.markdown or "")
    projected_length = len(projected.strip())
    structured_length = _structured_content_length(execution.structured_result)
    if projected_length > 2 or structured_length <= 2:
        return execution

    repaired = _internal_markdown(execution.structured_result)
    repaired_length = len(str(repaired or "").strip())
    if repaired_length <= projected_length:
        return execution

    logger.warning(
        "OCR_V2_PDF_TO_MARKDOWN_PROJECTION_REPAIRED projected_chars=%d "
        "structured_chars=%d repaired_chars=%d",
        projected_length,
        structured_length,
        repaired_length,
    )
    return replace(execution, markdown=repaired)


def configured_pdf_to_markdown_engine(raw: str | None = None) -> str:
    """Return the normalized selector without an implicit runtime fallback."""

    value = os.getenv(PDF_TO_MARKDOWN_ENGINE_ENV, DEFAULT_PDF_TO_MARKDOWN_ENGINE) if raw is None else raw
    normalized = str(value).strip().lower() or DEFAULT_PDF_TO_MARKDOWN_ENGINE
    if normalized not in SUPPORTED_PDF_TO_MARKDOWN_ENGINES:
        supported = ", ".join(sorted(SUPPORTED_PDF_TO_MARKDOWN_ENGINES))
        raise PdfToMarkdownEngineConfigurationError(
            f"{PDF_TO_MARKDOWN_ENGINE_ENV} must be one of: {supported}"
        )
    return normalized


def _check_pdf_password(source_path: Path, password: str | None) -> None:
    """Raise a typed error when an encrypted PDF cannot be opened.

    Unencrypted documents (including owner-password-only PDFs that open
    without a user password) ignore ``password``.
    """

    import pymupdf

    with pymupdf.open(str(source_path)) as document:
        if not document.needs_pass:
            return
        if not password:
            raise PdfToMarkdownPasswordRequiredError()
        if document.authenticate(password) <= 0:
            raise PdfToMarkdownWrongPasswordError()


def _pdf_to_markdown_raster_dpis(pdf_path: str | Path, password: str | None = None) -> tuple[int, ...] | None:
    """Reuse the validated page-scoped raster preflight for structured Markdown.

    An encrypted PDF raises :class:`PdfToMarkdownPasswordRequiredError` when no
    password is given and :class:`PdfToMarkdownWrongPasswordError` when the
    password is rejected; otherwise the preflight runs on the authenticated
    document.
    """

    source_path = Path(pdf_path)
    if not source_path.is_file():
        return None
    _check_pdf_password(source_path, password)
    from app.api.tools.pdf_to_office.converters.word import (
        PDF_TO_WORD_DEFAULT_RASTER_DPI,
        _get_pdf_to_word_raster_dpis,
    )

    raster_dpis = (
        _get_pdf_to_word_raster_dpis(str(source_path))
        if not password
        else _get_pdf_to_word_raster_dpis(str(source_path), password=password)
    )
    return raster_dpis if any(dpi != PDF_TO_WORD_DEFAULT_RASTER_DPI for dpi in raster_dpis) else None


def _preflight_raster_dpis(pdf_path: str | Path, password: str | None) -> tuple[int, ...] | None:
    """Call the preflight, passing ``password`` only when one was supplied."""

    if password is None:
        return _pdf_to_markdown_raster_dpis(pdf_path)
    return _pdf_to_markdown_raster_dpis(pdf_path, password=password)


def _internal_processor(*, raster_dpis: Sequence[int] | None = None) -> Any:
    """Construct the frozen internal structured processor only in internal mode."""

    from app.core.ocr_v2.structured import StructuredDocumentProcessor
    from app.core.ocr_v2.geometry import RasterPreparer
    from app.core.pdf_to_word_ocr_engine import _PageScopedRasterPreparer

    if raster_dpis is None:
        return StructuredDocumentProcessor(enable_scanned_table_recognition=True)
    return StructuredDocumentProcessor(
        raster_preparer=_PageScopedRasterPreparer(raster_dpis, RasterPreparer),
        enable_scanned_table_recognition=True,
    )


def _internal_markdown(result: Any) -> str:
    """Render with the frozen internal Markdown implementation."""

    from app.core.ocr_v2.structured import render_structured_markdown

    return render_structured_markdown(result)


def _sdk_processor(*, raster_dpis: Sequence[int] | None = None) -> Any:
    """Construct the public standalone SDK processor only in SDK mode."""

    try:
        from platen_document import DocumentProcessor, EngineConfiguration
    except ModuleNotFoundError as exc:
        if exc.name == "platen_document":
            raise PdfToMarkdownEngineUnavailableError(
                "the standalone platen_document package is not installed"
            ) from exc
        raise
    processor = guard_sdk_processor(DocumentProcessor, EngineConfiguration(enable_scanned_table_recognition=True), unavailable_error=PdfToMarkdownEngineUnavailableError)
    if raster_dpis is None:
        return processor
    from app.core.pdf_to_word_ocr_engine import _PageScopedRasterPreparer

    try:
        ocr_worker = processor._structured_processor.ocr_worker
        base_preparer = ocr_worker.raster_preparer
        metadata_policy = base_preparer.dpi_metadata_policy
        preparer_type = type(base_preparer)
        ocr_worker.raster_preparer = _PageScopedRasterPreparer(
            raster_dpis,
            lambda dpi: preparer_type(dpi, dpi_metadata_policy=metadata_policy),
        )
    except AttributeError as exc:
        raise PdfToMarkdownEngineUnavailableError(
            "the standalone SDK cannot apply page-scoped Markdown rasterization"
        ) from exc
    return processor


def _execute_internal(
    pdf_path: str | Path,
    *,
    language: str,
    language_mode: str | None,
    languages: Sequence[str] | None,
    language_usage: Mapping[str, float] | None,
    routing_policy: str | object | None,
    cancellation_check: CancellationCheck | None,
    page_progress_callback: PageProgressCallback | None,
    password: str | None = None,
) -> PdfToMarkdownExecution:
    # The frozen internal processor cannot open encrypted PDFs (it has no
    # password parameter). Run the preflight without the password so an
    # encrypted input always fails here with PdfToMarkdownPasswordRequiredError,
    # including when a password was supplied, instead of failing later as a
    # generic processing error.
    del password
    raster_dpis = _preflight_raster_dpis(pdf_path, None)
    processor = _internal_processor(**({"raster_dpis": raster_dpis} if raster_dpis is not None else {}))
    result = processor.process_document(
        pdf_path,
        language=language,
        language_mode=language_mode,
        languages=languages,
        language_usage=language_usage,
        routing_policy=routing_policy,
        cancellation_check=cancellation_check,
        page_progress_callback=page_progress_callback,
    )
    return PdfToMarkdownExecution(structured_result=result, markdown=_internal_markdown(result))


def _execute_sdk(
    pdf_path: str | Path,
    *,
    language: str,
    language_mode: str | None,
    languages: Sequence[str] | None,
    language_usage: Mapping[str, float] | None,
    routing_policy: str | object | None,
    cancellation_check: CancellationCheck | None,
    page_progress_callback: PageProgressCallback | None,
    password: str | None = None,
) -> PdfToMarkdownExecution:
    raster_dpis = _preflight_raster_dpis(pdf_path, password)
    processor = _sdk_processor(**({"raster_dpis": raster_dpis} if raster_dpis is not None else {}))
    from platen_document import PasswordRequired, WrongPassword

    password_kwargs: dict[str, object] = {"password": password} if password is not None else {}
    # Extract once, then render the already-produced canonical result.  Calling
    # to_markdown(result) is intentionally render-only and cannot trigger a
    # second OCR/structured pass.
    try:
        result = processor.extract_document(
            pdf_path,
            language=language,
            language_mode=language_mode,
            languages=languages,
            language_usage=language_usage,
            routing_policy=routing_policy,
            cancellation_check=cancellation_check,
            page_progress_callback=page_progress_callback,
            **password_kwargs,
        )
    # platen_document's typed errors do not survive native isolation (only
    # classes defined in its _ERROR_MODULES do), so map them to this module's.
    except PasswordRequired as exc:
        raise PdfToMarkdownPasswordRequiredError() from exc
    except WrongPassword as exc:
        raise PdfToMarkdownWrongPasswordError() from exc
    markdown = processor.to_markdown(result, emit_page_breaks=True)
    return PdfToMarkdownExecution(structured_result=result, markdown=markdown)


def execute_pdf_to_markdown(
    pdf_path: str | Path,
    *,
    language: str,
    language_mode: str | None = None,
    languages: Sequence[str] | None = None,
    language_usage: Mapping[str, float] | None = None,
    routing_policy: str | object | None = "AUTO",
    cancellation_check: CancellationCheck | None = None,
    page_progress_callback: PageProgressCallback | None = None,
    password: str | None = None,
) -> PdfToMarkdownExecution:
    """Run PDF-to-Markdown through the explicitly selected implementation.

    ``password`` opens an encrypted PDF in SDK mode. Encrypted inputs raise
    :class:`PdfToMarkdownPasswordRequiredError` (no password, or internal mode,
    which cannot open encrypted PDFs) or :class:`PdfToMarkdownWrongPasswordError`.
    """

    selected = configured_pdf_to_markdown_engine()
    logger.info("OCR_V2_PDF_TO_MARKDOWN_ENGINE consumer=pdf_to_markdown engine=%s", selected)
    executor = _execute_internal if selected == "internal" else _execute_sdk
    execution = executor(
        pdf_path,
        language=language,
        language_mode=language_mode,
        languages=languages,
        language_usage=language_usage,
        routing_policy=routing_policy,
        cancellation_check=cancellation_check,
        page_progress_callback=page_progress_callback,
        password=password,
    )
    return _repair_markdown_projection(execution)


__all__ = [
    "DEFAULT_PDF_TO_MARKDOWN_ENGINE",
    "PDF_TO_MARKDOWN_ENGINE_ENV",
    "SUPPORTED_PDF_TO_MARKDOWN_ENGINES",
    "PdfToMarkdownEngineConfigurationError",
    "PdfToMarkdownEngineUnavailableError",
    "PdfToMarkdownExecution",
    "PdfToMarkdownPasswordRequiredError",
    "PdfToMarkdownWrongPasswordError",
    "configured_pdf_to_markdown_engine",
    "execute_pdf_to_markdown",
]
