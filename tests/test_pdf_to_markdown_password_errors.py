"""Typed password errors for the PDF-to-Markdown V2 engine.

Encrypted inputs used to fail in the raster preflight with a bare ValueError,
and the SDK's typed errors were collapsed into EngineUnavailableError by native
isolation, so jobs surfaced as STRUCTURED_ENGINE_UNAVAILABLE.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz
import pytest

import app.core.pdf_to_markdown_engine as engine
from app.api.tools.pdf_to_office.converters.word import _get_pdf_to_word_raster_dpis
from app.core import native_operations as operations
from app.core.ocr_v2.errors import EngineUnavailableError
from app.jobs.models import JobState

PASSWORD = "correct horse battery staple"
TEXT = "F11 ENCRYPTED MARKDOWN PAGE"


def _write_pdf(path: Path, *, user_password: str | None) -> Path:
    with fitz.open() as document:
        page = document.new_page(width=300, height=200)
        page.insert_text((20, 40), TEXT, fontsize=12)
        if user_password is None:
            document.save(path)
        else:
            document.save(
                path,
                encryption=fitz.PDF_ENCRYPT_AES_256,
                user_pw=user_password,
                owner_pw=user_password + "-owner",
            )
    return path


@pytest.fixture
def encrypted_pdf(tmp_path: Path) -> Path:
    path = _write_pdf(tmp_path / "encrypted.pdf", user_password=PASSWORD)
    with fitz.open(path) as document:
        assert document.needs_pass, "fixture must require a user password"
    return path


@pytest.fixture
def plain_pdf(tmp_path: Path) -> Path:
    return _write_pdf(tmp_path / "plain.pdf", user_password=None)


# Error classes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "error_type",
    [engine.PdfToMarkdownPasswordRequiredError, engine.PdfToMarkdownWrongPasswordError],
)
def test_password_errors_rebuild_from_a_single_message(error_type: type[Exception]) -> None:
    # native_isolation.raise_error rebuilds allowed classes with cls(message).
    rebuilt = error_type("isolated message")
    assert str(rebuilt) == "isolated message"
    assert isinstance(rebuilt, ValueError), "callers of the former bare ValueError still match"
    assert PASSWORD not in str(error_type())


# Preflight ---------------------------------------------------------------------


def test_preflight_without_password_raises_password_required(encrypted_pdf: Path) -> None:
    with pytest.raises(engine.PdfToMarkdownPasswordRequiredError):
        engine._pdf_to_markdown_raster_dpis(encrypted_pdf)


def test_preflight_with_empty_password_raises_password_required(encrypted_pdf: Path) -> None:
    with pytest.raises(engine.PdfToMarkdownPasswordRequiredError):
        engine._pdf_to_markdown_raster_dpis(encrypted_pdf, password="")


def test_preflight_with_wrong_password_raises_wrong_password(encrypted_pdf: Path) -> None:
    with pytest.raises(engine.PdfToMarkdownWrongPasswordError) as raised:
        engine._pdf_to_markdown_raster_dpis(encrypted_pdf, password="not the password")
    assert "not the password" not in str(raised.value)


def test_preflight_with_correct_password_runs_on_authenticated_document(encrypted_pdf: Path, plain_pdf: Path) -> None:
    # A small native page keeps the default DPI, so the preflight returns None
    # exactly as it does for the same unencrypted document.
    assert engine._pdf_to_markdown_raster_dpis(encrypted_pdf, password=PASSWORD) is None
    assert engine._pdf_to_markdown_raster_dpis(plain_pdf) is None
    assert _get_pdf_to_word_raster_dpis(str(encrypted_pdf), password=PASSWORD) == _get_pdf_to_word_raster_dpis(str(plain_pdf))


def test_preflight_ignores_password_for_unencrypted_document(plain_pdf: Path) -> None:
    assert engine._pdf_to_markdown_raster_dpis(plain_pdf, password="unused") is None
    assert _get_pdf_to_word_raster_dpis(str(plain_pdf), password="unused") == _get_pdf_to_word_raster_dpis(str(plain_pdf))


def test_word_preflight_rejects_wrong_password_as_plain_value_error(encrypted_pdf: Path) -> None:
    with pytest.raises(ValueError, match="password was rejected"):
        _get_pdf_to_word_raster_dpis(str(encrypted_pdf), password="not the password")


# SDK error mapping (in process) ------------------------------------------------


@pytest.mark.parametrize(
    ("sdk_error_name", "expected"),
    [
        ("PasswordRequired", engine.PdfToMarkdownPasswordRequiredError),
        ("WrongPassword", engine.PdfToMarkdownWrongPasswordError),
    ],
)
def test_sdk_typed_password_errors_map_to_worker_classes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sdk_error_name: str,
    expected: type[Exception],
) -> None:
    import platen_document

    sdk_error = getattr(platen_document, sdk_error_name)
    seen: dict[str, object] = {}

    class FakeProcessor:
        def extract_document(self, _path: str | Path, **kwargs: object) -> object:
            seen.update(kwargs)
            raise sdk_error("sdk password failure")

    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")
    monkeypatch.setattr(engine, "_pdf_to_markdown_raster_dpis", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "_sdk_processor", lambda: FakeProcessor())

    with pytest.raises(expected) as raised:
        engine.execute_pdf_to_markdown(tmp_path / "source.pdf", language="eng", password=PASSWORD)
    assert isinstance(raised.value.__cause__, sdk_error)
    assert seen["password"] == PASSWORD


def test_sdk_receives_no_password_kwarg_when_none_is_given(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    class FakeProcessor:
        def extract_document(self, _path: str | Path, **kwargs: object) -> object:
            seen.update(kwargs)
            return object()

        def to_markdown(self, _result: object, *, emit_page_breaks: bool) -> str:
            return "# markdown"

    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")
    monkeypatch.setattr(engine, "_pdf_to_markdown_raster_dpis", lambda _path: None)
    monkeypatch.setattr(engine, "_sdk_processor", lambda: FakeProcessor())

    engine.execute_pdf_to_markdown(tmp_path / "source.pdf", language="eng")
    assert "password" not in seen


# Across the native isolation boundary -----------------------------------------


@pytest.mark.parametrize("selected", ["internal", "sdk"])
def test_isolated_encrypted_input_raises_password_required_not_engine_unavailable(
    monkeypatch: pytest.MonkeyPatch, encrypted_pdf: Path, selected: str,
) -> None:
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, selected)
    with pytest.raises(Exception) as raised:
        operations.execute_pdf_to_markdown(encrypted_pdf, language="eng", routing_policy="FAST")
    assert type(raised.value) is engine.PdfToMarkdownPasswordRequiredError
    assert not isinstance(raised.value, EngineUnavailableError)


def test_isolated_wrong_password_raises_wrong_password(monkeypatch: pytest.MonkeyPatch, encrypted_pdf: Path) -> None:
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")
    with pytest.raises(Exception) as raised:
        operations.execute_pdf_to_markdown(encrypted_pdf, language="eng", routing_policy="FAST", password="not the password")
    assert type(raised.value) is engine.PdfToMarkdownWrongPasswordError
    assert "not the password" not in str(raised.value)


def test_isolated_sdk_with_correct_password_returns_markdown(monkeypatch: pytest.MonkeyPatch, encrypted_pdf: Path) -> None:
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")
    execution = operations.execute_pdf_to_markdown(encrypted_pdf, language="eng", routing_policy="FAST", password=PASSWORD)
    assert TEXT in execution.markdown


def test_isolated_internal_engine_cannot_open_encrypted_input_even_with_password(
    monkeypatch: pytest.MonkeyPatch, encrypted_pdf: Path,
) -> None:
    # The frozen internal processor has no password parameter: an encrypted
    # input always fails at the preflight with PasswordRequired.
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "internal")
    with pytest.raises(Exception) as raised:
        operations.execute_pdf_to_markdown(encrypted_pdf, language="eng", routing_policy="FAST", password=PASSWORD)
    assert type(raised.value) is engine.PdfToMarkdownPasswordRequiredError


# Actor -------------------------------------------------------------------------


def _patch_actor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: Path, updates: list[dict[str, object]], cleaned: list[list[str]]) -> None:
    monkeypatch.setattr("app.jobs.actors.get_job", lambda _job_id: SimpleNamespace(status=JobState.queued, owner_identity="guest:password", payload={}))
    monkeypatch.setattr("app.jobs.actors.claim_job", lambda _job_id: object())
    monkeypatch.setattr("app.jobs.actors.check_cancellation", lambda _job_id: None)
    monkeypatch.setattr("app.jobs.actors.acquire_lease", lambda _job_id, _owner: (True, ""))
    monkeypatch.setattr("app.jobs.actors.release_lease", lambda _job_id, _owner: None)
    monkeypatch.setattr("app.jobs.actors._cleanup_input_objects", lambda keys: cleaned.append(list(keys)))
    monkeypatch.setattr("app.jobs.actors.temp_file_path", lambda **_kwargs: str(tmp_path / "input.pdf"))
    monkeypatch.setattr("app.jobs.actors.download_to_path", lambda _key, path: Path(path).write_bytes(source.read_bytes()))
    monkeypatch.setattr("app.jobs.actors.cleanup_paths", lambda *_paths: None)
    monkeypatch.setattr("app.jobs.actors.upload_text", lambda *_args, **_kwargs: pytest.fail("a failed job must not upload a result"))
    monkeypatch.setattr("app.jobs.actors.update_job", lambda _job_id, **fields: updates.append(fields))


def _run_markdown_job() -> None:
    from app.jobs.actors import _run_structured_document_job

    _run_structured_document_job(
        "123e4567-e89b-12d3-a456-426614174099",
        "jobs/ocr_v2/structured/input/encrypted.pdf",
        "encrypted.pdf",
        "eng",
        "FAST",
        "PDF_MARKDOWN_V2",
    )


def test_actor_records_password_required_for_encrypted_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, encrypted_pdf: Path,
) -> None:
    # Real isolated engine: the encrypted bytes reach the child, which fails at
    # the preflight; the actor must not report an engine failure.
    monkeypatch.setenv(engine.PDF_TO_MARKDOWN_ENGINE_ENV, "sdk")
    updates: list[dict[str, object]] = []
    cleaned: list[list[str]] = []
    _patch_actor(monkeypatch, tmp_path, encrypted_pdf, updates, cleaned)

    _run_markdown_job()

    final = updates[-1]
    assert final["status"] == JobState.failed
    assert final["error_code"] == "PASSWORD_REQUIRED"
    assert final["error"] == "This PDF is password-protected."
    assert cleaned == [["jobs/ocr_v2/structured/input/encrypted.pdf"]], "input cleanup is unchanged"


def test_actor_records_wrong_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, encrypted_pdf: Path) -> None:
    updates: list[dict[str, object]] = []
    cleaned: list[list[str]] = []
    _patch_actor(monkeypatch, tmp_path, encrypted_pdf, updates, cleaned)
    calls: dict[str, object] = {}

    def execute(_path: str | Path, **kwargs: object) -> engine.PdfToMarkdownExecution:
        calls.update(kwargs)
        raise engine.PdfToMarkdownWrongPasswordError()

    monkeypatch.setattr("app.jobs.actors.execute_pdf_to_markdown", execute)

    _run_markdown_job()

    assert calls.get("password") is None, "the actor does not pass a password in this change"
    final = updates[-1]
    assert final["status"] == JobState.failed
    assert final["error_code"] == "WRONG_PASSWORD"
    assert final["error"] == "The PDF password was rejected."
    assert cleaned == [["jobs/ocr_v2/structured/input/encrypted.pdf"]]
