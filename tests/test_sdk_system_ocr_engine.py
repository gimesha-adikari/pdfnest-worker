"""Every SDK DocumentProcessor the worker builds uses the system Tesseract engine."""
import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

MODULES = [
    "ocr_text_engine",
    "document_extraction_engine",
    "searchable_pdf_engine",
    "ocr_markup_engine",
    "editor_ocr_engine",
    "legacy_editor_ocr_engine",
    "legacy_markup_ocr_engine",
    "studio_editor_extraction_engine",
    "studio_markup_region_ocr_engine",
    "pdf_to_word_ocr_engine",
    "pdf_to_markdown_engine",
]

APP_CORE = Path(__file__).resolve().parents[1] / "app"


@pytest.mark.parametrize("module", MODULES)
def test_every_sdk_processor_uses_system_engine(module):
    engine = importlib.import_module("app.core." + module)
    assert engine._sdk_processor().config.ocr_engine == "system"


def test_pdf_to_word_dpi_variant_uses_system_engine():
    from app.core import pdf_to_word_ocr_engine as engine

    assert engine._sdk_processor(raster_dpi=200).config.ocr_engine == "system"


def test_no_sdk_processor_is_built_outside_the_guard():
    pattern = re.compile(r"(?<![A-Za-z_])DocumentProcessor\(")
    offenders = [
        str(path.relative_to(APP_CORE))
        for path in APP_CORE.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
        and "Structured" not in path.read_text(encoding="utf-8").split("DocumentProcessor(")[0][-12:]
    ]
    assert offenders == []


def test_tesserocr_not_imported_on_sdk_path():
    code = (
        "import importlib, sys\n"
        f"mods = {MODULES!r}\n"
        "for m in mods:\n"
        "    e = importlib.import_module('app.core.' + m)\n"
        "    assert e._sdk_processor().config.ocr_engine == 'system', m\n"
        "assert 'tesserocr' not in sys.modules, 'tesserocr was imported'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=APP_CORE.parent,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
