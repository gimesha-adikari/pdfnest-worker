"""Tamper tests: each assertion of scripts/sdk_pin_contract.py must reject bad input."""
import copy
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sdk_pin_contract as contract  # noqa: E402

PYPROJECT = (ROOT / "pyproject.toml").read_text()
LOCK = tomllib.loads((ROOT / "uv.lock").read_text())
VERSION = contract.expected_version(PYPROJECT)


def sdk_package(lock):
    return next(p for p in lock["package"] if p["name"] == "platen-document")


def tampered_lock(mutate):
    lock = copy.deepcopy(LOCK)
    mutate(sdk_package(lock))
    return lock


def dist(version=VERSION, direct_url=None):
    return SimpleNamespace(version=version, read_text=lambda name: direct_url)


def pyproject_with(requirements):
    deps = ", ".join(f'"{r}"' for r in requirements)
    return f"[project]\nname = 'x'\ndependencies = [{deps}]\n"


def test_repository_state_satisfies_contract():
    contract.check_requirements((ROOT / "requirements.txt").read_text(), VERSION)
    contract.check_lock(LOCK, VERSION)
    contract.check_distribution(dist(), VERSION)


@pytest.mark.parametrize("deps", [
    [],
    ["platen-document>=0.2.4"],
    ["platen-document==0.2.4; python_version>'3.9'"],
    ["platen-document[extra]==0.2.4"],
    ["platen-document @ git+https://github.com/gimesha-adikari/platen-document.git@" + "a" * 40],
    ["platen-document==0.2.4", "platen_document==0.2.5"],
])
def test_expected_version_rejects_non_exact_or_ambiguous_pin(deps):
    with pytest.raises(AssertionError):
        contract.expected_version(pyproject_with(["requests>=2"] + deps))


def test_expected_version_reads_pin():
    assert contract.expected_version(pyproject_with(["platen-document==1.2.3rc1"])) == "1.2.3rc1"


@pytest.mark.parametrize("text", [
    "requests==2.0\n",
    f"platen-document==9.9.9\n",
    f"platen-document>={VERSION}\n",
    f"platen-document=={VERSION}\nplaten-document==9.9.9\n",
])
def test_requirements_mismatch_rejected(text):
    with pytest.raises(AssertionError):
        contract.check_requirements(text, VERSION)


def test_version_mismatch_rejected():
    with pytest.raises(AssertionError):
        contract.check_distribution(dist(version="0.0.1"), VERSION)
    with pytest.raises(AssertionError):
        contract.check_lock(tampered_lock(lambda p: p.update(version="0.0.1")), VERSION)


@pytest.mark.parametrize("source", [
    {"git": "https://github.com/gimesha-adikari/platen-document.git?rev=" + "a" * 40 + "#" + "a" * 40},
    {"path": "../platen-document"},
    {"editable": "../platen-document"},
    {"directory": "../platen-document"},
    {"virtual": "."},
    {"registry": "https://pypi.org/simple", "git": "https://example.invalid/x.git"},
])
def test_lock_non_registry_source_rejected(source):
    lock = tampered_lock(lambda p: p.update(source=source))
    with pytest.raises(AssertionError):
        contract.check_lock(lock, VERSION)


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("sdist"),
    lambda p: p["sdist"].pop("hash"),
    lambda p: p["sdist"].update(hash="sha256:" + "z" * 64),
    lambda p: p["sdist"].update(hash="md5:abc"),
    lambda p: p.pop("wheels"),
    lambda p: p.update(wheels=[]),
    lambda p: p["wheels"][0].pop("hash"),
    lambda p: p["wheels"][0].update(hash="sha256:abc"),
])
def test_lock_missing_or_bad_hash_rejected(mutate):
    with pytest.raises(AssertionError):
        contract.check_lock(tampered_lock(mutate), VERSION)


def test_lock_duplicate_package_rejected():
    lock = copy.deepcopy(LOCK)
    lock["package"].append(copy.deepcopy(sdk_package(lock)))
    with pytest.raises(AssertionError):
        contract.check_lock(lock, VERSION)


@pytest.mark.parametrize("direct_url", [
    '{"url": "file:///src/platen-document", "dir_info": {"editable": true}}',
    '{"url": "file:///src/platen-document", "dir_info": {}}',
    '{"url": "https://github.com/x/y.git", "vcs_info": {"vcs": "git", "commit_id": "' + "a" * 40 + '"}}',
    "{}",
])
def test_path_editable_or_vcs_install_rejected(direct_url):
    with pytest.raises(AssertionError, match="direct_url"):
        contract.check_distribution(dist(direct_url=direct_url), VERSION)


def test_location_checks(tmp_path):
    prefix = tmp_path / "venv"
    purelib = prefix / "lib/site-packages"
    good = purelib / "platen_document/__init__.py"
    contract.check_location(good, purelib, prefix, prefix)
    with pytest.raises(AssertionError):
        contract.check_location(tmp_path / "src/platen_document/__init__.py", purelib, prefix, prefix)
    with pytest.raises(AssertionError):
        contract.check_location(good, purelib, prefix, tmp_path / "other")
