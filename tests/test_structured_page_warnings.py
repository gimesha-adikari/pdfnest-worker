"""Page warnings from the SDK are opaque strings to the structured job.

platen-document 0.2.4 adds the count-only page warning
``LOW_CONFIDENCE_OCR_LINES_DROPPED:<count>:<page>`` and 0.2.5 adds the ruled-table
warnings ``RULED_TABLES_RECOGNIZED:<n>:<page>``,
``RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:<n>:<page>`` and
``RULED_TABLE_DETECTION_LIMITED:<n>:<page>`` (validation stays valid).
The actor only gates on ``validation["valid"]`` and page status, so a warning
must neither turn a valid result into STRUCTURED_OUTPUT_INVALID nor break the
result serialization or the native IPC round trip.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.core.pdf_to_markdown_engine as engine
from app.core import native_isolation
from app.jobs.models import JobState
from tests.test_structured_validation_diagnostics import (
    JOB_ID,
    SECRET_TEXT,
    _patch_actor,
    _run_markdown_job,
)

LOW_CONFIDENCE_WARNING = "LOW_CONFIDENCE_OCR_LINES_DROPPED:3:0"
RULED_RECOGNIZED_WARNING = "RULED_TABLES_RECOGNIZED:2:0"
RULED_LEFT_AS_TEXT_WARNING = "RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:1:0"
RULED_LIMITED_WARNING = "RULED_TABLE_DETECTION_LIMITED:1:0"
RULED_WARNINGS = (RULED_RECOGNIZED_WARNING, RULED_LEFT_AS_TEXT_WARNING, RULED_LIMITED_WARNING)
WARNING_CASES = [
    pytest.param((LOW_CONFIDENCE_WARNING,), id="low-confidence"),
    pytest.param((RULED_RECOGNIZED_WARNING,), id="ruled-recognized"),
    pytest.param((RULED_LEFT_AS_TEXT_WARNING,), id="ruled-left-as-text"),
    pytest.param((RULED_LIMITED_WARNING,), id="ruled-limited"),
    pytest.param(RULED_WARNINGS, id="all-ruled"),
]


def _valid_result_with_warning(warnings: tuple[str, ...] = (LOW_CONFIDENCE_WARNING,)) -> object:
    sdk = pytest.importorskip("platen_document.engine.structured")
    element = sdk.StructuredElement(
        element_id="p0-e0",
        type=sdk.StructuredElementType.PARAGRAPH,
        page_index=0,
        text=SECRET_TEXT,
    )
    page = sdk.StructuredPage(
        0,
        "page-0",
        {"width": 595.0, "height": 842.0, "rotation": 0, "coordinate_space": "PDF_POINTS"},
        "IMAGE_SCAN",
        "OCR_RECOGNITION",
        "SUCCESS",
        (element,),
        (element.element_id,),
        ("STRUCTURED_DOCUMENT",),
        warnings,
    )
    return sdk.StructuredDocumentResult(
        schema_version="1",
        result_id="result-1",
        source={"source_id": "structured-document", "filename": "scan.pdf", "page_count": 1},
        elements=(),
        pages=(page,),
        capabilities=("STRUCTURED_DOCUMENT",),
        available_capabilities=("STRUCTURED_DOCUMENT",),
        warnings=warnings,
        validation={"valid": True, "issues": []},
    )


@pytest.mark.parametrize("warnings", WARNING_CASES)
def test_sdk_warning_keeps_the_job_succeeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, warnings: tuple[str, ...]
) -> None:
    result = _valid_result_with_warning(warnings)

    def fake_execute(_path: object, **kwargs: object) -> engine.PdfToMarkdownExecution:
        kwargs["page_progress_callback"](1, 1, result.pages[0])
        return engine.PdfToMarkdownExecution(structured_result=result, markdown="ok")

    monkeypatch.setattr("app.jobs.actors.execute_pdf_to_markdown", fake_execute)
    updates: list[dict[str, object]] = []
    uploads: list[str] = []
    _patch_actor(monkeypatch, tmp_path, updates, uploads)

    _run_markdown_job()

    progress = next(update for update in updates if "current_page" in update and update.get("message", "").endswith("1/1"))
    assert progress["warnings"] == list(warnings)
    final = updates[-1]
    assert final["status"] == JobState.succeeded
    assert "error_code" not in final
    assert final["warnings"] == list(warnings)
    assert uploads == [f"jobs/ocr_v2/structured/pdf_markdown_v2/{JOB_ID}.json"]


@pytest.mark.parametrize("warnings", WARNING_CASES)
def test_sdk_warning_survives_serialization_and_native_ipc(warnings: tuple[str, ...]) -> None:
    result = _valid_result_with_warning(warnings)

    payload = json.loads(json.dumps(result.to_dict(), ensure_ascii=False))
    assert payload["warnings"] == list(warnings)
    assert payload["pages"][0]["warnings"] == list(warnings)

    # The parent rebuilds the child's result from an allow-listed type table.
    frame = json.loads(json.dumps(native_isolation.encode(engine.PdfToMarkdownExecution(result, "ok"))))
    rebuilt = native_isolation.decode(frame)
    assert rebuilt.structured_result == result
