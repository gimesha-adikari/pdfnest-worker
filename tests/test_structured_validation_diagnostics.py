"""Diagnostic log for structured results that fail the actor's acceptance check.

A production PDF-to-Markdown V2 job failed with STRUCTURED_OUTPUT_INVALID and
no record of which page or validation issue caused it. The actor now logs
codes, counts and page indexes only; the job outcome is unchanged.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import app.core.pdf_to_markdown_engine as engine
from app.core.ocr_v2 import structured as internal_structured
from app.jobs.models import JobState

JOB_ID = "123e4567-e89b-12d3-a456-426614174100"
SOURCE_KEY = "jobs/ocr_v2/structured/input/private-exam-scan.pdf"
SOURCE_NAME = "private-exam-scan.pdf"
SECRET_TEXT = "CONFIDENTIAL CANDIDATE ANSWER 4417"


def _structured_module(name: str) -> ModuleType:
    if name == "internal":
        return internal_structured
    sdk_structured = pytest.importorskip("platen_document.engine.structured")
    return sdk_structured


def _result(module: ModuleType) -> object:
    def page(index: int, status: str) -> object:
        elements: tuple[object, ...] = ()
        if status == "SUCCESS":
            elements = (
                module.StructuredElement(
                    element_id=f"p{index}-e0",
                    type=module.StructuredElementType.PARAGRAPH,
                    page_index=index,
                    text=SECRET_TEXT,
                ),
            )
        return module.StructuredPage(
            index,
            f"page-{index}",
            {"width": 595.0, "height": 842.0, "rotation": 0, "coordinate_space": "PDF_POINTS"},
            "IMAGE_SCAN",
            "OCR_RECOGNITION",
            status,
            elements,
            tuple(element.element_id for element in elements),
            ("STRUCTURED_DOCUMENT",),
        )

    pages = (page(0, "SUCCESS"), page(1, "BLANK"), page(2, "FAILED"), page(3, "SUCCESS"))
    return module.StructuredDocumentResult(
        schema_version="1",
        result_id="result-1",
        source={"source_id": "structured-document", "filename": SOURCE_NAME, "page_count": len(pages)},
        elements=(),
        pages=pages,
        capabilities=("STRUCTURED_DOCUMENT",),
        available_capabilities=("STRUCTURED_DOCUMENT",),
        warnings=(),
        validation={"valid": False, "issues": [{"code": "OCR_PAGE_FAILED", "page_index": 2, "detail": SECRET_TEXT}], "elapsed_seconds": 1.0},
    )


def _patch_actor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, updates: list[dict[str, object]], uploads: list[str]) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.7\n")
    monkeypatch.setattr("app.jobs.actors.get_job", lambda _job_id: SimpleNamespace(status=JobState.queued, owner_identity="guest:diagnostics", payload={}))
    monkeypatch.setattr("app.jobs.actors.claim_job", lambda _job_id: object())
    monkeypatch.setattr("app.jobs.actors.check_cancellation", lambda _job_id: None)
    monkeypatch.setattr("app.jobs.actors.acquire_lease", lambda _job_id, _owner: (True, ""))
    monkeypatch.setattr("app.jobs.actors.release_lease", lambda _job_id, _owner: None)
    monkeypatch.setattr("app.jobs.actors._cleanup_input_objects", lambda _keys: None)
    monkeypatch.setattr("app.jobs.actors.temp_file_path", lambda **_kwargs: str(tmp_path / "input.pdf"))
    monkeypatch.setattr("app.jobs.actors.download_to_path", lambda _key, path: Path(path).write_bytes(source.read_bytes()))
    monkeypatch.setattr("app.jobs.actors.cleanup_paths", lambda *_paths: None)
    monkeypatch.setattr("app.jobs.actors.upload_text", lambda _text, key, **_kwargs: uploads.append(key))
    monkeypatch.setattr("app.jobs.actors.update_job", lambda _job_id, **fields: updates.append(fields))


def _run_markdown_job() -> None:
    from app.jobs.actors import _run_structured_document_job

    _run_structured_document_job(JOB_ID, SOURCE_KEY, SOURCE_NAME, "auto", "AUTO", "PDF_MARKDOWN_V2", "AUTO", [], {})


def _diagnostic_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "OCR_V2_STRUCTURED_VALIDATION_FAILED" in record.getMessage()]


@pytest.mark.parametrize("engine_name", ["internal", "sdk"])
def test_invalid_structured_result_logs_codes_counts_and_pages_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture, engine_name: str,
) -> None:
    result = _result(_structured_module(engine_name))
    monkeypatch.setattr(
        "app.jobs.actors.execute_pdf_to_markdown",
        lambda _path, **_kwargs: engine.PdfToMarkdownExecution(structured_result=result, markdown=SECRET_TEXT),
    )
    updates: list[dict[str, object]] = []
    uploads: list[str] = []
    _patch_actor(monkeypatch, tmp_path, updates, uploads)

    with caplog.at_level(logging.WARNING, logger="app.jobs.actors"):
        _run_markdown_job()

    # The job outcome is exactly as before the diagnostic.
    final = updates[-1]
    assert final["status"] == JobState.failed
    assert final["error_code"] == "STRUCTURED_OUTPUT_INVALID"
    assert final["failed_pages"] == [2]
    assert final["completed_pages"] == 3
    assert uploads == [f"jobs/ocr_v2/structured/pdf_markdown_v2/{JOB_ID}.json"]

    records = _diagnostic_records(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"job_id={JOB_ID}" in message
    assert "profile=PDF_MARKDOWN_V2" in message
    assert f"engine={engine_name}" in message
    assert "page_count=4" in message
    assert "status_counts={'BLANK': 1, 'FAILED': 1, 'SUCCESS': 2}" in message
    assert "failed_pages=[2]" in message
    assert "failed_page_count=1" in message
    assert "validation_valid=False" in message
    assert "issue_codes={'OCR_PAGE_FAILED': 1}" in message
    # No document text, file names or storage keys.
    assert SECRET_TEXT not in message
    assert SOURCE_NAME not in message
    assert "private-exam-scan" not in message
    assert SOURCE_KEY not in message


def test_valid_structured_result_does_not_log_the_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from dataclasses import replace

    invalid = _result(internal_structured)
    passing_pages = tuple(page if page.status != "FAILED" else replace(page, status="BLANK") for page in invalid.pages)
    result = replace(invalid, pages=passing_pages, validation={"valid": True, "issues": []})
    monkeypatch.setattr(
        "app.jobs.actors.execute_pdf_to_markdown",
        lambda _path, **_kwargs: engine.PdfToMarkdownExecution(structured_result=result, markdown="ok"),
    )
    updates: list[dict[str, object]] = []
    _patch_actor(monkeypatch, tmp_path, updates, [])

    with caplog.at_level(logging.WARNING, logger="app.jobs.actors"):
        _run_markdown_job()

    assert updates[-1]["status"] == JobState.succeeded
    assert _diagnostic_records(caplog) == []


def test_diagnostic_never_raises_or_leaks_free_text(caplog: pytest.LogCaptureFixture) -> None:
    from app.jobs.actors import _log_structured_validation_failure

    malformed = SimpleNamespace(
        pages=[SimpleNamespace(page_index=0, status=SECRET_TEXT)],
        validation={"valid": False, "issues": [{"code": SECRET_TEXT}, "not a mapping"]},
    )
    with caplog.at_level(logging.WARNING, logger="app.jobs.actors"):
        _log_structured_validation_failure(JOB_ID, "PDF_MARKDOWN_V2", malformed)
        _log_structured_validation_failure(JOB_ID, "PDF_MARKDOWN_V2", SimpleNamespace(pages=object(), validation=None))

    messages = [record.getMessage() for record in _diagnostic_records(caplog)]
    assert len(messages) == 2
    assert SECRET_TEXT not in " ".join(messages)
    assert "status_counts={'OTHER': 1}" in messages[0]
    assert "issue_codes={'OTHER': 2}" in messages[0]
    assert "diagnostics_unavailable=true" in messages[1]
