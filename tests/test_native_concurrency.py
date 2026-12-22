"""Per-container native concurrency: how many isolated children run at once
(NATIVE_SLOTS) and how many pages one child OCRs at once (NATIVE_PAGE_WORKERS).
Both default to the historical value of 1."""
import tempfile

import pytest

from app.core import native_isolation as boundary
from app.core import sdk_raster
from app.core.config import validate_runtime_config
from app.core.ocr_v2.errors import NativeCapacityTimeoutError


@pytest.fixture
def private_slots(tmp_path, monkeypatch):
    # Keep slot lock files away from any worker running on this machine.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def hold_slots(count):
    held = [boundary._capacity(lambda: None, .1) for _ in range(count)]
    for lock in held:
        lock.__enter__()
    return held


def release(held):
    for lock in reversed(held):
        lock.__exit__(None, None, None)


def test_capacity_defaults_to_one_slot(private_slots, monkeypatch):
    monkeypatch.delenv("NATIVE_SLOTS", raising=False)
    held = hold_slots(1)
    try:
        with pytest.raises(NativeCapacityTimeoutError):
            hold_slots(1)
    finally:
        release(held)


def test_capacity_admits_configured_number_of_slots(private_slots, monkeypatch):
    monkeypatch.setenv("NATIVE_SLOTS", "2")
    held = hold_slots(2)
    try:
        with pytest.raises(NativeCapacityTimeoutError):
            hold_slots(1)
    finally:
        release(held)
    # Released slots are reusable.
    release(hold_slots(2))


@pytest.mark.parametrize("name", ["NATIVE_SLOTS", "NATIVE_PAGE_WORKERS"])
@pytest.mark.parametrize("raw", ["0", "-1", "two", "1.5", "9", "\u00b2"])
def test_invalid_concurrency_is_rejected_at_startup(monkeypatch, name, raw):
    monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError, match=name):
        validate_runtime_config()


@pytest.mark.parametrize("name", ["NATIVE_SLOTS", "NATIVE_PAGE_WORKERS"])
def test_blank_concurrency_uses_default(monkeypatch, name):
    monkeypatch.setenv(name, " ")
    assert boundary.configured_native_concurrency() == (1, 1)


def test_sdk_config_uses_child_page_workers(monkeypatch):
    import platen_document as sdk
    monkeypatch.setattr(boundary, "IN_CHILD", True)
    monkeypatch.setenv("OCR_PAGE_WORKERS", "3")

    assert sdk_raster._system_engine_config(sdk, None).max_parallel_pages == 3
    explicit = sdk.EngineConfiguration(max_raster_pixels=25_000_000)
    adjusted = sdk_raster._system_engine_config(sdk, explicit)
    assert adjusted.max_parallel_pages == 3
    assert adjusted.max_raster_pixels == 25_000_000
    assert adjusted.ocr_engine == sdk_raster.SDK_OCR_ENGINE


def test_sdk_config_outside_child_stays_serial(monkeypatch):
    import platen_document as sdk
    monkeypatch.setattr(boundary, "IN_CHILD", False)
    monkeypatch.setenv("OCR_PAGE_WORKERS", "3")
    assert sdk_raster._system_engine_config(sdk, None).max_parallel_pages == 1
