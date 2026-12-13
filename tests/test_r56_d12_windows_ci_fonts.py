"""Regression tests for R56-D12: Windows CI worker font isolation and CRT stdio limit."""

from __future__ import annotations

import os
from collections.abc import Iterator
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import (
    _INITIAL_APP_FONT,
    _INITIAL_APP_FONT_FAMILY,
    _raise_windows_stdio_limit,
    _restore_initial_app_font,
    resolved_font_family,
    restore_application_font,
)
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def app() -> Iterator[QApplication]:
    yield QApplication.instance() or QApplication([])


def _alternate_family(current_family: str) -> str:
    for candidate in ("Verdana", "Courier New", "Georgia", "Arial", "Menlo"):
        if candidate != current_family and candidate in QFontDatabase.families():
            return candidate
    for family in QFontDatabase.families():
        clean = family.split(" [")[0]
        if clean and clean != current_family:
            return clean
    pytest.skip("host has only one installed font family")


def test_restore_application_font_recovers_family_and_size_when_resolve_mask_is_zero(
    app: QApplication,
) -> None:
    """Commit 85b1710 called QApplication.setFont(QFont()), which copied the active
    Verdana/scaled font with resolveMask=0 and then skipped restoring `previous`
    whenever `previous.resolveMask() == 0`."""
    previous = QFont(QApplication.font())
    previous_resolved = resolved_font_family(previous)
    previous_points = previous.pointSizeF()
    zero_mask_previous = QFont(previous)
    zero_mask_previous.setResolveMask(0)

    alternate = _alternate_family(previous_resolved)
    mutated = QFont(previous)
    mutated.setFamily(alternate)
    mutated.setPointSizeF(previous_points * 2.0)
    QApplication.setFont(mutated)
    try:
        assert resolved_font_family(QApplication.font()) == alternate
        assert QApplication.font().pointSizeF() == previous_points * 2.0
        restore_application_font(app, zero_mask_previous, previous_resolved)
        assert resolved_font_family(QApplication.font()) == previous_resolved
        assert QApplication.font().pointSizeF() == previous_points
    finally:
        restore_application_font(app, previous, previous_resolved)


def test_restore_initial_app_font_clears_leaked_worker_font(app: QApplication) -> None:
    alternate = _alternate_family(_INITIAL_APP_FONT_FAMILY)
    leaked = QFont(_INITIAL_APP_FONT)
    leaked.setFamily(alternate)
    leaked.setPointSizeF(_INITIAL_APP_FONT.pointSizeF() * 2.5)
    QApplication.setFont(leaked)
    assert resolved_font_family(QApplication.font()) == alternate

    _restore_initial_app_font()

    assert resolved_font_family(QApplication.font()) == _INITIAL_APP_FONT_FAMILY
    assert QApplication.font().pointSizeF() == _INITIAL_APP_FONT.pointSizeF()


def test_raise_windows_stdio_limit_uses_target_then_fallback() -> None:
    calls: list[int] = []

    def set_max(limit: int) -> int:
        calls.append(limit)
        return -1 if limit > 2048 else limit

    applied = _raise_windows_stdio_limit(
        target=8192, fallback=2048, crt=SimpleNamespace(_setmaxstdio=set_max)
    )
    assert applied == 2048
    assert calls == [8192, 2048]


def test_raise_windows_stdio_limit_tolerates_missing_symbol() -> None:
    assert _raise_windows_stdio_limit(crt=SimpleNamespace()) is None
