"""Registry-pin contract for the platen-document SDK.

The expected version is never hard-coded: it is derived from the single exact
``platen-document==X.Y.Z`` requirement in pyproject.toml, and every other
artefact (requirements.txt, uv.lock, the installed distribution) must agree.
Used by the CI qualification step and by tests/test_sdk_pin_contract.py.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

NAME = "platen-document"
_VERSION = r"\d+(?:\.\d+)*(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?"
_PIN = re.compile(rf"{NAME}=={_VERSION}")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(line: str) -> str:
    return _norm(re.split(r"[\s=<>!~;\[@(]", line.strip(), maxsplit=1)[0])


def expected_version(pyproject_text: str) -> str:
    deps = tomllib.loads(pyproject_text)["project"]["dependencies"]
    matches = [d for d in deps if _requirement_name(d) == NAME]
    assert len(matches) == 1, f"expected exactly one {NAME} requirement, found {matches}"
    requirement = matches[0].strip()
    assert _PIN.fullmatch(requirement), f"{NAME} must be an exact registry pin: {requirement!r}"
    return requirement.partition("==")[2]


def check_requirements(requirements_text: str, version: str) -> None:
    lines = [
        line.strip() for line in requirements_text.splitlines()
        if _requirement_name(line) == NAME
    ]
    assert lines == [f"{NAME}=={version}"], f"requirements.txt pin mismatch: {lines}"


def check_lock(lock: dict, version: str) -> None:
    packages = [p for p in lock["package"] if _norm(p["name"]) == NAME]
    assert len(packages) == 1, "uv.lock must hold exactly one platen-document package"
    package = packages[0]
    assert package["version"] == version, f"uv.lock version {package['version']} != {version}"
    source = package["source"]
    assert set(source) == {"registry"}, f"uv.lock source must be a registry, got {sorted(source)}"
    assert isinstance(source["registry"], str) and source["registry"].startswith("https://")
    sdist = package.get("sdist")
    assert sdist and _SHA256.fullmatch(sdist.get("hash", "")), "uv.lock sdist hash missing"
    wheels = package.get("wheels")
    assert wheels, "uv.lock wheel missing"
    for wheel in wheels:
        assert _SHA256.fullmatch(wheel.get("hash", "")), "uv.lock wheel hash missing"


def check_distribution(distribution, version: str) -> None:
    assert distribution.version == version, f"installed {distribution.version} != {version}"
    direct_url = distribution.read_text("direct_url.json")
    assert direct_url is None, "installed SDK has direct_url.json: not a registry install"


def check_location(module_file, purelib, prefix, env_root) -> None:
    assert Path(prefix).resolve() == Path(env_root).resolve()
    expected = (Path(purelib) / "platen_document/__init__.py").resolve()
    assert Path(module_file).resolve() == expected
    assert expected.is_relative_to(Path(prefix).resolve())


def check_all(root, distribution, module_file, purelib, prefix, env_root) -> str:
    root = Path(root)
    version = expected_version((root / "pyproject.toml").read_text())
    check_requirements((root / "requirements.txt").read_text(), version)
    check_lock(tomllib.loads((root / "uv.lock").read_text()), version)
    check_distribution(distribution, version)
    check_location(module_file, purelib, prefix, env_root)
    return version
