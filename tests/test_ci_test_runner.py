from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
import textwrap
import tomllib
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
PYTEST_PIN = "pytest==9.1.1"
XDIST_PIN = "pytest-xdist==3.8.0"
XDIST_ARGS = ["-n", "auto", "--dist", "worksteal"]
UV_PIN = "uv==0.12.5"
UV_RUN_PREFIX = ["uv", "run", "--frozen", "--with", PYTEST_PIN, "--with", XDIST_PIN]
CI_TEST_COMMAND = [
    *UV_RUN_PREFIX, "python", "-m", "pytest", "tests", "-v",
    *XDIST_ARGS, "--junitxml=pytest-results.xml",
]
FULL_RUNS = [
    ("ci.yml", "Run tests", "Install package and test runner", "python", "."),
    ("release.yml", "Install and test wheel", "Install and test wheel",
     ".release-wheel/bin/python", "dist/*.whl"),
    ("release.yml", "Install and test source distribution",
     "Install and test source distribution", ".release-sdist/bin/python", "dist/*.tar.gz"),
]


def workflow_step(workflow: str, name: str) -> str:
    return workflow.split(f"      - name: {name}\n", 1)[1].split("      - name:", 1)[0]


def workflow_environment(scope: str, indentation: int) -> dict[str, str]:
    prefix = " " * indentation
    assert not re.search(rf"(?m)^{prefix}['\"]?<<['\"]?\s*:", scope), "Unsupported environment merge"
    headers = list(re.finditer(rf"(?m)^{prefix}['\"]?env['\"]?\s*:[^\n]*(?:\n|$)", scope))
    assert len(headers) <= 1, "Duplicate environment block"
    if not headers:
        return {}
    header = headers[0]
    assert header.group().strip() == "env:", "Unsupported environment block"
    environment = {}
    for line in scope[header.end():].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) - len(line.lstrip()) <= indentation:
            break
        entry = re.fullmatch(rf"{prefix}  ([A-Z_][A-Z0-9_]*):[ \t]*(.*)", line)
        assert entry is not None, "Unsupported environment entry"
        name, value = entry.groups()
        assert name not in environment, f"Duplicate environment variable: {name}"
        environment[name] = value
    return environment


def assert_full_suite_environment(workflow: str, test_step: str, install_step: str, python: str):
    _, jobs = workflow.split("\njobs:\n", 1)
    assert workflow_environment(workflow, 0).keys() <= {
        "CORE_COMMIT", "CORE_RELEASE_TAG", "CORE_SHA256", "RELEASE_TAG",
    }, "Unreviewed workflow environment"
    if python == "python":
        job_name = "tests"
    elif test_step == "Install and test wheel":
        job_name = "test-wheel"
    else:
        job_name = "test-sdist"
    matches = re.findall(rf"(?ms)^  {job_name}:\n(.*?)(?=^  \S|\Z)", jobs)
    assert len(matches) == 1, "Unsupported full-suite job"
    job = matches[0]
    assert "    steps:\n" in job, "Unsupported full-suite job"
    assert f"      - name: {test_step}\n" in job
    assert f"      - name: {install_step}\n" in job
    assert not workflow_environment(job, 4), "Unreviewed job environment"
    release_environment = {"POMODOROUGH_SENTRY_DISABLE": '"1"'}
    assert workflow_environment(workflow_step(job, install_step), 8) == (
        {} if python == "python" else release_environment
    ), "Unreviewed install environment"
    expected = {
        "QT_QPA_PLATFORM": "offscreen",
        # R55-D01: the layout tests measure text in the pinned Linux test font.
        "FONTCONFIG_FILE": "${{ runner.os == 'Linux' && format('{0}/tests/fonts/dejavu-sans.conf', github.workspace) || '' }}",
        "UV_PYTHON": "${{ matrix.python-version }}",
    }
    assert workflow_environment(workflow_step(job, test_step), 8) == (
        expected if python == "python" else release_environment
    ), "Unreviewed test environment"
    if python != "python":
        assert "    needs: package\n" in job, "Parallel distribution test must follow package build"
        assert "name: release-python" in job, "Parallel distribution test must share dist/ artifact"
        assert "path: dist" in job, "Parallel distribution test must share dist/ artifact"


def full_test_command(step: str) -> list[str]:
    commands = [line.strip().removeprefix("run: ") for line in step.splitlines()
                if " -m pytest " in line]
    assert len(commands) == 1, "Each full-suite step must invoke pytest once"
    return shlex.split(commands[0].removeprefix("POMODOROUGH_SENTRY_DISABLE=1 ")
                                 .removeprefix("QT_QPA_PLATFORM=offscreen "))


def fixture_test_command(command: list[str]) -> list[str]:
    if command == CI_TEST_COMMAND:
        command = command[len(UV_RUN_PREFIX):]
    else:
        assert command in [
            [python, "-m", "pytest", "tests", "-v", *XDIST_ARGS]
            for filename, _, _, python, _ in FULL_RUNS if filename == "release.yml"
        ], "Unsupported full-suite runner"
    # Fixture replays disable plugin autoloading, so omit xdist worker flags.
    stripped = [arg for idx, arg in enumerate(command[1:])
                if command[1:][idx:idx + len(XDIST_ARGS)] != XDIST_ARGS]
    if command[1:5] == ["-m", "pytest", "tests", "-v"] and command[5:5 + len(XDIST_ARGS)] == XDIST_ARGS:
        stripped = command[1:5] + command[5 + len(XDIST_ARGS):]
    return [sys.executable, *stripped]


def run_tests(command: list[str], directory: Path, home: Path, *arguments: str):
    replay = fixture_test_command(command)
    home.mkdir()
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                       XDG_CONFIG_HOME=str(home / "config"),
                       XDG_DATA_HOME=str(home / "data"),
                       POMODOROUGH_SENTRY_DISABLE="1",
                       QT_QPA_PLATFORM="offscreen", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    environment.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [*replay, *arguments], cwd=directory, env=environment,
        capture_output=True, text=True, timeout=120, check=False,
    )


_COLLECT_REPLAY_CACHE: dict[
    tuple[str, ...], tuple[subprocess.CompletedProcess[str], str, bool]
] = {}


def collect_from_checkout(command: list[str], scratch: Path):
    # The ci.yml command writes pytest-results.xml into its working directory,
    # and CI uploads that path even when the real run dies before writing its
    # own. The replay therefore sends its JUnit file to scratch. pytest keeps
    # the last --junitxml, so the replayed workflow command stays exact.
    replay_key = tuple(fixture_test_command(command))
    junit_path = scratch / "pytest-results.xml"
    cached = _COLLECT_REPLAY_CACHE.get(replay_key)
    if cached is not None:
        result, junit_xml, _checkout_unchanged = cached
        junit_path.write_text(junit_xml, encoding="utf-8")
        return result
    checkout_results = ROOT / "pytest-results.xml"
    before = file_state(checkout_results)
    result = run_tests(command, ROOT, scratch / "home", "--collect-only", "-qq",
                       f"--junitxml={junit_path}")
    unchanged = file_state(checkout_results) == before
    if result.returncode == 0 and junit_path.exists():
        _COLLECT_REPLAY_CACHE[replay_key] = (
            result, junit_path.read_text(encoding="utf-8"), unchanged,
        )
    return result


def file_state(path: Path):
    if not path.exists():
        return None
    return path.stat().st_mtime_ns, path.read_bytes()


def assert_full_suite_contract(
    workflow: str, test_step: str, install_step: str, python: str, artifact: str,
):
    assert_full_suite_environment(workflow, test_step, install_step, python)
    install = workflow_step(workflow, install_step)
    suite = workflow_step(workflow, test_step)
    install_commands = [line.strip().removeprefix("run: ") for line in install.splitlines()]
    assert f"{python} -m pip install {artifact} {PYTEST_PIN} {XDIST_PIN}" in install_commands
    assert workflow.index(f"- name: {install_step}") <= workflow.index(f"- name: {test_step}")
    expected = [python, "-m", "pytest", "tests", "-v", *XDIST_ARGS]
    if python == "python":
        expected = CI_TEST_COMMAND
        assert f"python -m pip install --disable-pip-version-check --no-deps {UV_PIN}" in install_commands
    else:
        assert f"QT_QPA_PLATFORM=offscreen {shlex.join(expected)}" in suite
        pytest_lines = [line.strip().removeprefix("run: ")
                        for line in suite.splitlines() if " -m pytest " in line]
        assert pytest_lines == [
            f"POMODOROUGH_SENTRY_DISABLE=1 QT_QPA_PLATFORM=offscreen {shlex.join(expected)}"
        ], "Release package tests must disable Sentry"
    assert full_test_command(suite) == expected
    if install_step == test_step:
        assert suite.index(" -m pip install ") < suite.index(" -m pytest ")
    assert "PYTHONPATH" not in workflow
    assert "unittest discover" not in workflow


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS)
def test_full_suite_installs_test_only_runner_before_execution(
    filename, test_step, install_step, python, artifact,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    assert_full_suite_contract(workflow, test_step, install_step, python, artifact)


@pytest.mark.parametrize("before,after", [
    pytest.param("uv run", "uvx run", id="unknown-wrapper"),
    pytest.param("uv run", "uv exec", id="wrong-subcommand"),
    pytest.param("--frozen ", "", id="missing-frozen"),
    pytest.param("--frozen", "--frozen --no-sync", id="extra-wrapper-option"),
    pytest.param("--with ", "", id="missing-with"),
    pytest.param("pytest==9.1.1", "pytest", id="unpinned-runner"),
    pytest.param("pytest==9.1.1", "pytest==9.0.2", id="wrong-runner-pin"),
    pytest.param("python -m", "python3 -m", id="wrong-interpreter"),
    pytest.param("pytest tests", "pytest tests/test_probe.py", id="single-module"),
    pytest.param("pytest tests", "pytest tests/test_probe.py::test_function", id="single-node"),
    pytest.param("pytest tests", "pytest", id="missing-selection"),
    pytest.param("tests -v", "tests -v -k test_function", id="keyword-filter"),
    pytest.param("tests -v", "tests -v -m smoke", id="marker-filter"),
    pytest.param("tests -v", "tests -v -x", id="fail-fast"),
    pytest.param("tests -v", "tests -v --maxfail=1", id="failure-limit"),
    pytest.param("tests -v", "tests -q", id="missing-verbose"),
    pytest.param(" --junitxml=pytest-results.xml", "", id="missing-junit"),
    pytest.param("pytest-results.xml", "other-results.xml", id="wrong-junit"),
    pytest.param("--junitxml=pytest-results.xml", "--junitxml=pytest-results.xml --junitxml=other.xml",
                 id="overridden-junit"),
])
def test_ci_runner_rejects_command_drift(before, after):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    original = shlex.join(CI_TEST_COMMAND)
    assert workflow.count(original) == 2
    assert before in original
    changed = original.replace(before, after, 1)
    with pytest.raises(AssertionError):
        assert_full_suite_contract(workflow.replace(original, changed, 1), *FULL_RUNS[0][1:])
    with pytest.raises(AssertionError, match="Unsupported full-suite runner"):
        fixture_test_command(shlex.split(changed))


@pytest.mark.parametrize("before,after", [
    ("python -m pip install . pytest==9.1.1 pytest-xdist==3.8.0", "python -m pip install . pytest pytest-xdist==3.8.0"),
    ("python -m pip install . pytest==9.1.1 pytest-xdist==3.8.0", "python -m pip install . pytest==9.0.2 pytest-xdist==3.8.0"),
    ("python -m pip install . pytest==9.1.1 pytest-xdist==3.8.0", "python -m pip install ."),
    ("--no-deps uv==0.12.5", "--no-deps uv"),
    ("--no-deps uv==0.12.5", "--no-deps uv==0.12.4"),
    ("python -m pip install --disable-pip-version-check --no-deps uv==0.12.5", ""),
    ("QT_QPA_PLATFORM: offscreen", "QT_QPA_PLATFORM: xcb"),
    ("QT_QPA_PLATFORM: offscreen", ""),
    ("UV_PYTHON: ${{ matrix.python-version }}", 'UV_PYTHON: "3.11"'),
    ("UV_PYTHON: ${{ matrix.python-version }}", ""),
])
def test_ci_runner_rejects_install_or_environment_drift(before, after):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert workflow.count(before) == 3
    with pytest.raises(AssertionError):
        assert_full_suite_contract(workflow.replace(before, after, 1), *FULL_RUNS[0][1:])


@pytest.mark.parametrize("run_index,anchor,entry", [
    (0, "env:\n", '  PYTEST_ADDOPTS: "-x"\n'),
    (0, "env:\n", '  PYTEST_ADDOPTS: "-k test_function"\n'),
    (0, "  tests:\n", '    env:\n      PYTEST_ADDOPTS: "-x"\n'),
    (0, "  tests:\n", '    env:\n      PYTEST_ADDOPTS: "-k test_function"\n'),
    (0, "        env:\n          QT_QPA_PLATFORM: offscreen\n", '          PYTEST_ADDOPTS: "-x"\n'),
    (0, "        env:\n          QT_QPA_PLATFORM: offscreen\n",
     '          PYTEST_ADDOPTS: "-k test_function"\n'),
    (0, "      - name: Install package and test runner\n",
     '        env:\n          PYTHONHOME: /tmp/alternate\n'),
    (0, "  tests:\n", '    env:\n      PYTEST_PLUGINS: alternate\n'),
    (0, "env:\n", '  PYTEST_DISABLE_PLUGIN_AUTOLOAD: "1"\n'),
    (0, "env:\n", '  PYTHONOPTIMIZE: "1"\n'),
    (0, "  tests:\n", '    env:\n      PYTHONWARNINGS: ignore\n'),
    (0, "  tests:\n", '    env:\n      PYTHONPATH: /tmp/alternate\n'),
    (1, "env:\n", '  PYTEST_ADDOPTS: "-x"\n'),
    (2, "  test-sdist:\n", '    env:\n      PYTEST_ADDOPTS: "-k test_function"\n'),
    (1, "  test-wheel:\n", '    env:\n      PYTEST_ADDOPTS: "-x"\n'),
    (1, "      - name: Install and test wheel\n", '        env:\n          PYTEST_ADDOPTS: "-x"\n'),
    (2, "      - name: Install and test source distribution\n",
     '        env:\n          PYTEST_ADDOPTS: "-k test_function"\n'),
])
def test_full_suite_rejects_environment_overrides(run_index, anchor, entry):
    filename, *arguments = FULL_RUNS[run_index]
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    assert anchor in workflow
    with pytest.raises(AssertionError, match="environment"):
        assert_full_suite_contract(workflow.replace(anchor, anchor + entry, 1), *arguments)


@pytest.mark.parametrize("before,after", [
    ("  tests:\n", '  tests:\n    env: {PYTEST_ADDOPTS: "-x"}\n'),
    ("  tests:\n", "  tests:\n    env: ${{ matrix.environment }}\n"),
    ("  tests:\n", "  tests:\n    env: *runner_environment\n"),
    ("  tests:\n", "  tests:\n    <<: *runner_defaults\n"),
    ("env:\n", '"env":\n  PYTEST_ADDOPTS: "-x"\n'),
    ("env:\n", "env: &runner_environment\n  PYTEST_ADDOPTS: '-x'\n"),
    ("env:\n", 'env:\n  "PYTEST_ADDOPTS": "-x"\n'),
    ("env:\n", 'env:\n  pytest_addopts: "-x"\n'),
    ("env:\n", "env:\n  <<: *runner_environment\n"),
    ("env:\n", 'env:\n  PYTEST_ADDOPTS: >-\n    -k test_function\n'),
    ("          UV_PYTHON: ${{ matrix.python-version }}\n",
     '          UV_PYTHON: ${{ matrix.python-version }}\n          UV_PYTHON: "3.11"\n'),
    ("        run: uv run", '        env:\n          PYTEST_ADDOPTS: "-x"\n        run: uv run'),
])
def test_ci_runner_rejects_unreviewed_environment_shapes(before, after):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert before in workflow
    with pytest.raises(AssertionError, match="environment"):
        assert_full_suite_contract(workflow.replace(before, after, 1), *FULL_RUNS[0][1:])


@pytest.mark.parametrize("anchor,entry", [
    ("  quality:\n", '    env:\n      PYTEST_ADDOPTS: "-x"\n'),
    ("      - name: Test optional Iroh runtime\n", '        env:\n          PYTEST_ADDOPTS: "-x"\n'),
    ("        env:\n          QT_QPA_PLATFORM: offscreen\n", '          # PYTEST_ADDOPTS: "-x"\n'),
])
def test_ci_runner_environment_guard_ignores_unrelated_scopes_and_comments(anchor, entry):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert anchor in workflow
    assert_full_suite_contract(workflow.replace(anchor, anchor + entry, 1), *FULL_RUNS[0][1:])


@pytest.mark.parametrize("scope", ["workflow", "job"])
def test_ci_runner_rejects_environment_after_jobs_or_steps(scope):
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    if scope == "workflow":
        start = workflow.index("\nenv:\n")
        end = workflow.index("\njobs:\n")
        environment = workflow[start:end] + '  PYTEST_ADDOPTS: "-x"\n'
        changed = workflow[:start] + workflow[end:] + environment
    else:
        changed = workflow.replace("\n  quality:\n", '\n    env:\n      PYTEST_ADDOPTS: "-x"\n\n  quality:\n')
    with pytest.raises(AssertionError, match="environment"):
        assert_full_suite_contract(changed, *FULL_RUNS[0][1:])


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS)
def test_fixture_replay_preserves_pytest_arguments(
    filename, test_step, install_step, python, artifact,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    command = full_test_command(workflow_step(workflow, test_step))
    original = command.copy()
    expected = [sys.executable, "-m", "pytest", "tests", "-v"]
    if filename == "ci.yml":
        expected.append("--junitxml=pytest-results.xml")
    assert fixture_test_command(command) == expected
    assert command == original


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS[1:])
@pytest.mark.parametrize("before,after", [
    (" -m pytest", " -m unittest"),
    ("tests -v", "tests/test_probe.py -v"),
    ("tests -v", "tests -v -k test_function"),
    ("tests -v", "tests -v --junitxml=pytest-results.xml"),
])
def test_release_runner_rejects_command_drift(
    filename, test_step, install_step, python, artifact, before, after,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    original = shlex.join([python, "-m", "pytest", "tests", "-v", *XDIST_ARGS])
    assert workflow.count(original) == 1
    changed = original.replace(before, after, 1)
    with pytest.raises(AssertionError):
        assert_full_suite_contract(workflow.replace(original, changed, 1),
                                   test_step, install_step, python, artifact)
    with pytest.raises(AssertionError, match="Unsupported full-suite runner"):
        fixture_test_command(shlex.split(changed))


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS[1:])
@pytest.mark.parametrize("replacement", ["", '        env:\n          POMODOROUGH_SENTRY_DISABLE: "0"\n'])
def test_release_runner_requires_complete_process_suppression(
    filename, test_step, install_step, python, artifact, replacement,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    step = workflow_step(workflow, test_step)
    environment = '        env:\n          POMODOROUGH_SENTRY_DISABLE: "1"\n'
    assert environment in step
    changed = workflow.replace(step, step.replace(environment, replacement, 1), 1)
    with pytest.raises(AssertionError, match="environment"):
        assert_full_suite_contract(changed, test_step, install_step, python, artifact)


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS)
def test_full_runners_collect_every_test_module(
    filename, test_step, install_step, python, artifact, tmp_path,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    command = full_test_command(workflow_step(workflow, test_step))
    result = collect_from_checkout(command, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests").glob("test_*.py")
        if any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
               and node.name.startswith("test_")
               for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
    }
    collected = set(re.findall(r"^(tests/[^:\r\n]+)::", result.stdout, re.MULTILINE))
    assert collected == expected


def test_ci_collect_replay_leaves_checkout_results_alone(tmp_path):
    # After a timeout, cancel, or crash, CI would upload a 0-test file left at
    # the checkout root as the full suite's evidence.
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    command = full_test_command(workflow_step(workflow, "Run tests"))
    assert "--junitxml=pytest-results.xml" in command
    checkout_results = ROOT / "pytest-results.xml"
    before = file_state(checkout_results)
    result = collect_from_checkout(command, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _COLLECT_REPLAY_CACHE[tuple(fixture_test_command(command))][2]
    assert file_state(checkout_results) == before
    suites = ElementTree.parse(tmp_path / "pytest-results.xml").getroot().iter("testsuite")
    assert [suite.get("tests") for suite in suites] == ["0"]


@pytest.mark.parametrize("filename,test_step,install_step,python,artifact", FULL_RUNS)
def test_full_runners_execute_functions_and_all_unittest_subtests(
    filename, test_step, install_step, python, artifact, tmp_path,
):
    workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    command = full_test_command(workflow_step(workflow, test_step))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_probe.py").write_text(textwrap.dedent("""\
        import unittest
        from pathlib import Path
        import pytest

        @pytest.mark.parametrize("value", [0, 1, 2])
        def test_function(value):
            Path(f"function-{value}").touch()
            assert value != 1

        class SubtestProbe(unittest.TestCase):
            def test_subtests(self):
                for value in (0, 1, 2):
                    with self.subTest(value=value):
                        Path(f"subtest-{value}").touch()
                        self.assertNotEqual(value, 1)
        """), encoding="utf-8")
    result = run_tests(command, tmp_path, tmp_path / "home")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "test_function[1] FAILED" in result.stdout
    assert "SubtestProbe.test_subtests (value=1)" in result.stdout
    assert all((tmp_path / f"function-{value}").exists() for value in (0, 1, 2))
    assert all((tmp_path / f"subtest-{value}").exists() for value in (0, 1, 2))
    if filename == "ci.yml":
        cases = ElementTree.parse(tmp_path / "pytest-results.xml").findall(".//testcase")
        failed = {case.attrib["name"] for case in cases if case.find("failure") is not None}
        assert "test_function[1]" in failed
        assert any("test_subtests" in name for name in failed)


def test_documented_runner_matches_ci_without_runtime_dependency():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"uv run --frozen --with {PYTEST_PIN} python -m pytest tests -v" in readme
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dependencies = project["dependencies"] + [
        dependency for extra in project["optional-dependencies"].values() for dependency in extra
    ]
    assert not any(dependency.startswith("pytest") for dependency in dependencies)


def test_optional_iroh_runtime_step_remains_enabled():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    step = workflow_step(workflow, "Test optional Iroh runtime")
    assert "if: runner.os == 'Linux' || runner.os == 'Windows'" in step
    assert 'python -m pip install ".[iroh]"' in step
    assert "iroh.SecretKey.generate().to_bytes()" in step
    assert "QT_QPA_PLATFORM=offscreen python -m unittest tests.test_iroh_network -v" in step
