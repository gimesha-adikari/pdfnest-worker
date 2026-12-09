"""AUTO language detection must tolerate a page with no text (platen-document 0.2.3).

Before 0.2.3 a blank page in the middle of an image-only document made AUTO
language detection fail that page and, with it, the whole job. The V2
PDF-to-Markdown SDK path now has to return a valid result with the blank page
marked BLANK. The call goes through ``native_operations``, the real isolation
boundary, with the worker's pinned system Tesseract engine.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pymupdf as fitz
import pytest

import app.core.pdf_to_markdown_engine as engine
from app.core import native_operations as operations

DPI = 100
PAGE_TEXTS = {0: "FIRST PAGE", 2: "THIRD PAGE"}
BLANK_INDEX = 1


def _system_tesseract_has_english() -> bool:
    executable = shutil.which("tesseract")
    if executable is None:
        return False
    try:
        listing = subprocess.run(
            [executable, "--list-langs"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return listing.returncode == 0 and "eng" in listing.stdout.split()


pytestmark = pytest.mark.skipif(
    not _system_tesseract_has_english(),
    reason="system Tesseract or its 'eng' tessdata is not available in this environment",
)


def _image_only_pdf(path: Path) -> Path:
    """Three 100 dpi image-only pages; the middle one is white with no text."""
    width_pt, height_pt = 300.0, 150.0
    with fitz.open() as document:
        for index in range(3):
            with fitz.open() as source:
                source_page = source.new_page(width=width_pt, height=height_pt)
                if index in PAGE_TEXTS:
                    source_page.insert_text((20, 85), PAGE_TEXTS[index], fontsize=32)
                pixmap = source_page.get_pixmap(dpi=DPI)
            page = document.new_page(width=width_pt, height=height_pt)
            page.insert_image(page.rect, pixmap=pixmap)
        document.save(path)
    with fitz.open(path) as check:
        assert all(not page.get_text().strip() for page in check), "fixture must have no text layer"
        assert all(page.get_images() for page in check), "fixture must be image-only"
    return path


def test_sdk_auto_language_keeps_blank_middle_page_blank(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf = _image_only_pdf(tmp_path / "blank-middle.pdf")
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")

    execution = operations.execute_pdf_to_markdown(
        pdf,
        language="auto",
        language_mode="AUTO",
        routing_policy="FAST",
    )

    result = execution.structured_result
    assert result.validation["valid"] is True, result.validation
    statuses = [page.status for page in result.pages]
    assert len(statuses) == 3
    assert statuses[BLANK_INDEX] == "BLANK"
    assert not result.pages[BLANK_INDEX].elements
    assert statuses[0] != "FAILED" and statuses[2] != "FAILED"
    assert execution.markdown.strip(), "the non-blank pages must still produce Markdown"
