"""Regression tests for R56-D08: Nix flake runtime dependency parity.

``flake.nix`` previously omitted ``pkgs.python3.pkgs.sentry-sdk`` even though
``pyproject.toml`` requires ``sentry-sdk>=2.68,<3``, causing Nix's
``pythonRuntimeDepsCheckHook`` to fail. These tests verify that every Linux
runtime dependency declared in ``pyproject.toml`` is accounted for in
``flake.nix`` and that version-relaxation / replacement rules stay aligned.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
PYPROJECT = ROOT / "pyproject.toml"
FLAKE = ROOT / "flake.nix"

_NON_LINUX_MARKER = re.compile(
    r"""sys_platform\s*==\s*['"](?!linux['"])[^'"]+['"]"""
)
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PINNED_VERSION = re.compile(r"==\s*([A-Za-z0-9.+_-]+)")


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _linux_runtime_requirements() -> list[tuple[str, str]]:
    """Return ``(normalized_name, raw_requirement)`` for Linux runtime deps."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    requirements: list[tuple[str, str]] = []
    for raw in project["dependencies"]:
        spec, _, marker = raw.partition(";")
        if marker and _NON_LINUX_MARKER.search(marker):
            continue
        match = _REQ_NAME.match(spec)
        assert match is not None, f"unparseable requirement in pyproject.toml: {raw!r}"
        requirements.append((_normalize_name(match.group(1)), raw))
    return requirements


def _app_derivation_text(flake_text: str) -> str:
    marker = 'pname = "pomodorough-linux";'
    assert marker in flake_text, f"missing `{marker}` in flake.nix"
    return flake_text.split(marker, 1)[1]


def _extract_nix_list_body(nix_section: str, attr_name: str) -> str:
    pattern = re.compile(
        rf"(?m)^\s*{re.escape(attr_name)}\s*=\s*\[(.*?)\]\s*;",
        re.DOTALL,
    )
    match = pattern.search(nix_section)
    assert match is not None, f"missing `{attr_name} = [ ... ];` in flake.nix"
    lines = [line.split("#", 1)[0] for line in match.group(1).splitlines()]
    return "\n".join(lines)


def _flake_dependency_names(app_section: str) -> set[str]:
    body = _extract_nix_list_body(app_section, "dependencies")
    names: set[str] = set()
    for token in body.split():
        attr = token.rsplit(".", 1)[-1]
        names.add(_normalize_name(attr))
    return names


def _flake_string_list(app_section: str, attr_name: str) -> list[str]:
    body = _extract_nix_list_body(app_section, attr_name)
    return re.findall(r'"([^"]+)"', body)


def test_flake_accounts_for_every_non_pyside6_linux_runtime_dependency() -> None:
    app_section = _app_derivation_text(FLAKE.read_text(encoding="utf-8"))
    nix_deps = _flake_dependency_names(app_section)
    removed = {_normalize_name(name) for name in _flake_string_list(app_section, "pythonRemoveDeps")}

    linux_deps = dict(_linux_runtime_requirements())
    assert "sentry-sdk" in linux_deps
    assert "windows-curses" not in linux_deps

    non_pyside_deps = {
        name for name in linux_deps if name != _normalize_name("PySide6-Essentials")
    }
    missing = non_pyside_deps - nix_deps
    assert not missing, f"flake.nix dependencies missing pyproject.toml deps: {sorted(missing)}"

    unexpectedly_removed = non_pyside_deps & removed
    assert not unexpectedly_removed, (
        f"flake.nix pythonRemoveDeps must not strip required deps: {sorted(unexpectedly_removed)}"
    )


def test_flake_includes_sentry_sdk_dependency_relaxation_and_import_check() -> None:
    app_section = _app_derivation_text(FLAKE.read_text(encoding="utf-8"))
    deps_body = _extract_nix_list_body(app_section, "dependencies")
    relaxed = {_normalize_name(name) for name in _flake_string_list(app_section, "pythonRelaxDeps")}
    removed = {_normalize_name(name) for name in _flake_string_list(app_section, "pythonRemoveDeps")}
    imports = _flake_string_list(app_section, "pythonImportsCheck")

    assert "pkgs.python3.pkgs.sentry-sdk" in deps_body.split()
    assert "sentry-sdk" not in removed
    assert "sentry-sdk" in relaxed
    assert "wcwidth" in relaxed
    assert "sentry_sdk" in imports


def test_flake_replaces_pyside6_essentials_and_matches_wasmtime_pin() -> None:
    flake_text = FLAKE.read_text(encoding="utf-8")
    app_section = _app_derivation_text(flake_text)
    nix_deps = _flake_dependency_names(app_section)
    removed = _flake_string_list(app_section, "pythonRemoveDeps")
    relaxed = {_normalize_name(name) for name in _flake_string_list(app_section, "pythonRelaxDeps")}
    linux_deps = dict(_linux_runtime_requirements())

    assert removed == ["PySide6-Essentials"]
    assert "pyside6" in nix_deps

    wasmtime_match = _PINNED_VERSION.search(linux_deps["wasmtime"])
    assert wasmtime_match is not None
    expected_wasmtime = wasmtime_match.group(1)
    assert "wasmtime" in nix_deps
    assert "wasmtime" not in relaxed
    assert f'version = "{expected_wasmtime}";' in flake_text


def test_flake_relax_and_remove_lists_only_reference_declared_linux_deps() -> None:
    app_section = _app_derivation_text(FLAKE.read_text(encoding="utf-8"))
    linux_deps = {name for name, _ in _linux_runtime_requirements()}

    for attr_name in ("pythonRelaxDeps", "pythonRemoveDeps"):
        referenced = {_normalize_name(name) for name in _flake_string_list(app_section, attr_name)}
        unknown = referenced - linux_deps
        assert not unknown, f"flake.nix {attr_name} references unknown deps: {sorted(unknown)}"
