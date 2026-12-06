"""R55-D01: the Linux test jobs measure text in one pinned font.

The layout tests compare measured text with measured widgets. The
ubuntu-24.04 runner image documents no text font, so a runner image update
could change every measurement. CI installs fonts-dejavu-core and points
fontconfig at tests/fonts/dejavu-sans.conf. The conftest applies the same
file to any Linux run that names no fontconfig file of its own, so a local
run measures what CI measures, and stops a run whose Qt resolves another
family under that file.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from PySide6.QtGui import QFontInfo
from PySide6.QtWidgets import QApplication

from conftest import (
    LINUX_TEST_FONT,
    LINUX_TEST_FONT_CONFIG,
    pin_linux_test_font,
    pinned_font_problem,
)

ROOT = Path(__file__).parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
FONT_PACKAGE = "fonts-dejavu-core"
CONFIG_PATH = "tests/fonts/dejavu-sans.conf"


def test_a_linux_run_without_a_fontconfig_file_gets_the_test_font():
    environ: dict[str, str] = {}
    pin_linux_test_font("linux", environ)
    assert environ == {"FONTCONFIG_FILE": str(LINUX_TEST_FONT_CONFIG)}


def test_a_linux_run_keeps_the_fontconfig_file_it_names():
    environ = {"FONTCONFIG_FILE": "/elsewhere/liberation-sans.conf"}
    pin_linux_test_font("linux", environ)
    assert environ == {"FONTCONFIG_FILE": "/elsewhere/liberation-sans.conf"}


def test_other_hosts_get_no_fontconfig_file():
    for platform in ("darwin", "win32"):
        environ: dict[str, str] = {}
        pin_linux_test_font(platform, environ)
        assert environ == {}, platform


def test_this_run_uses_the_pin_when_it_named_no_other_file():
    """The conftest pinned the font before Qt built its font database."""
    config = os.environ.get("FONTCONFIG_FILE")
    pinned = bool(config) and Path(config).resolve() == LINUX_TEST_FONT_CONFIG.resolve()
    if not sys.platform.startswith("linux"):
        assert not pinned
        return
    assert config, "the conftest sets FONTCONFIG_FILE on every Linux run"
    if pinned:
        family = QFontInfo(QApplication.font()).family()
        assert family.split(" [")[0] == LINUX_TEST_FONT


def test_pinned_font_problem_names_the_family_qt_resolves():
    config = str(LINUX_TEST_FONT_CONFIG)
    problem = pinned_font_problem("linux", config, "Noto Sans")
    assert problem is not None
    assert "Noto Sans" in problem
    assert LINUX_TEST_FONT in problem
    assert "fonts-dejavu-core" in problem


def test_pinned_font_problem_accepts_the_pinned_family_with_its_foundry():
    config = str(LINUX_TEST_FONT_CONFIG)
    assert pinned_font_problem("linux", config, LINUX_TEST_FONT) is None
    assert pinned_font_problem("linux", config, f"{LINUX_TEST_FONT} [PfEd]") is None


def test_pinned_font_problem_ignores_other_hosts_and_configs():
    config = str(LINUX_TEST_FONT_CONFIG)
    assert pinned_font_problem("darwin", config, "Helvetica Neue") is None
    assert pinned_font_problem("win32", config, "Segoe UI") is None
    assert pinned_font_problem("linux", None, "Noto Sans") is None
    assert pinned_font_problem("linux", "", "Noto Sans") is None
    other = str(LINUX_TEST_FONT_CONFIG.with_name("other.conf"))
    assert pinned_font_problem("linux", other, "Noto Sans") is None


def test_pinned_config_names_the_pinned_family():
    text = LINUX_TEST_FONT_CONFIG.read_text(encoding="utf-8")
    assert LINUX_TEST_FONT_CONFIG == ROOT / CONFIG_PATH
    assert "/etc/fonts/fonts.conf" in text
    assert text.count(f"<string>{LINUX_TEST_FONT}</string>") == 2


def _qt_apt_installs(workflow: Path) -> list[str]:
    """The package lists of the apt-get steps that install the Qt runtime."""
    text = workflow.read_text(encoding="utf-8")
    pattern = re.compile(r"apt-get install[^\n]*\\\n((?:[^\n]*\\\n)*[^\n]*)")
    packages = [match.group(1) for match in pattern.finditer(text)]
    return [listed for listed in packages if "libxkbcommon-x11-0" in listed.split()]


def _pytest_steps(workflow: Path) -> list[str]:
    """Each pytest command with the lines before it in its step."""
    steps = workflow.read_text(encoding="utf-8").split("\n      - ")
    return [step for step in steps if re.search(r"python -m pytest tests", step)]


def test_every_qt_runtime_apt_step_installs_the_test_font():
    for workflow, count in ((CI_WORKFLOW, 1), (RELEASE_WORKFLOW, 3)):
        installs = _qt_apt_installs(workflow)
        assert len(installs) == count, workflow.name
        for packages in installs:
            assert FONT_PACKAGE in packages.split(), (workflow.name, packages)


def test_every_pytest_step_points_fontconfig_at_the_test_font():
    for workflow, count in ((CI_WORKFLOW, 2), (RELEASE_WORKFLOW, 2)):
        steps = _pytest_steps(workflow)
        assert len(steps) == count, workflow.name
        for step in steps:
            assert re.search(
                rf"FONTCONFIG_FILE[:=][^\n]*{re.escape(CONFIG_PATH)}", step
            ), (
                workflow.name,
                step.splitlines()[0],
            )
