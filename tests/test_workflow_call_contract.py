"""Contract tests for secrets that cross a workflow_call boundary.

A workflow started through workflow_call sees a secret only when it declares
the secret under `on.workflow_call.secrets` and the calling job passes it by
name. An undeclared or unpassed secret reads as an empty string, so the
build goes on without it and nothing fails. R55-L03: the Flatpak and Windows
release builds read `secrets.SENTRY_DSN` that way and shipped without a DSN.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
WORKFLOW_DIRECTORY = ROOT / ".github" / "workflows"
VERIFY_RELEASE_SCRIPT = ROOT / "scripts" / "verify_release_artifacts.sh"
# GitHub evaluates `${{ }}` spans anywhere in a value, including inside
# block scalars such as `run: |`, and a bare `if:` value as a whole.
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
BARE_CONDITION = re.compile(r"(?m)^[ \t]*(?:-[ \t]+)?if:[ \t]*(?!\$\{\{)(\S.*)$")
# One token inside an expression: a string literal, a read that names one
# secret, or any other use of the secrets context. Literals come first, so
# text inside quotes never counts as a read.
EXPRESSION_TOKEN = re.compile(
    r"'(?:[^']|'')*'"
    r"|(?<![\w.])secrets(?:\.(?P<dotted>[A-Za-z_]\w*)"
    r"|\[\s*'(?P<indexed>[A-Za-z_]\w*)'\s*\])"
    r"|(?P<context>(?<![\w.])secrets\b)"
)
# A value that opens a block scalar: `key: |`, `- |`, with optional indicators.
BLOCK_SCALAR_START = re.compile(r"(?:^[ \t]*-|:)[ \t]+[|>][1-9+-]{0,2}$")
INHERITED_SECRETS = re.compile(r"(?m)^[ \t]*secrets:[ \t]*(['\"]?)inherit\1$")
CALLED_WORKFLOW = re.compile(r"(?m)^    uses: (\S+)")
# GitHub gives every workflow this token without a declaration.
ALWAYS_AVAILABLE = {"GITHUB_TOKEN"}
DSN_WRITE_STEP = "      - name: Write Sentry DSN default for release telemetry\n"
DSN_RESOURCE = "src/pomodorough/resources/sentry_dsn_default"
DSN_PASSED = "    secrets:\n      SENTRY_DSN: ${{ secrets.SENTRY_DSN }}\n"
DSN_DECLARED = "    secrets:\n      SENTRY_DSN:\n        required: true\n"
RELEASE_GATE_STEP = "      - name: Reject compromised credential in final artifacts\n"
PACKAGE_ROOTS = ("wheel", "sdist", "flatpak-root", "windows")
UNPACK_RELEASE_SCRIPT = ROOT / "scripts" / "unpack_release_artifacts.sh"
PUBLISH_STEP = "      - name: Publish GitHub release\n"
EARLY_DSN_STEP = "      - name: Require Sentry DSN repository secret\n"
GATE_CALL = re.compile(r"(?m)^( +)scripts/verify_release_artifacts\.sh \\\n((?:\1  .*\\\n)*\1  .*\n)")
OAUTH_RESOURCE = "src/pomodorough/resources/oauth-client.json"
RELEASE_ARTIFACTS = (
    "pomodorough_linux-${version}-py3-none-any.whl",
    "pomodorough_linux-${version}.tar.gz",
    "Pomodorough-${version}-x86_64.flatpak",
    "Pomodorough-${version}-windows-x86_64.exe",
)
# Obviously fake; built so the key is distinctive enough to search output for.
FAKE_DSN = "https://" + "0123456789abcdef" * 2 + "@example.ingest.sentry.io/1"


def workflow_texts() -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOW_DIRECTORY.glob("*.y*ml"))
    }


def job_blocks(workflow: str) -> dict[str, str]:
    jobs = re.split(r"(?m)^(?=\S)", workflow.split("\njobs:\n", 1)[1])[0]
    return {
        match[1]: match[2]
        for match in re.finditer(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)", jobs)
    }


def nested_keys(block: str, indent: str, key: str) -> set[str]:
    match = re.search(rf"(?m)^{indent}{key}:\n((?:{indent}  .*\n|[ \t]*\n)*)", block)
    if match is None:
        return set()
    return set(re.findall(rf"(?m)^{indent}  ([\w-]+):", match[1]))


def workflow_call_block(workflow: str) -> str | None:
    match = re.search(r"(?ms)^  workflow_call:[ \t]*\n(.*?)(?=^ {0,2}\S|\Z)", workflow)
    return None if match is None else match[1]


def scalar_starts_at(line: str, index: int) -> bool:
    before = line[:index].rstrip()
    return not before or before.endswith((":", "-", "[", "{", ","))


def comment_start(line: str, quote: str) -> tuple[int, str]:
    """Find where a YAML comment starts in one line outside a block scalar.

    `quote` is the quoted scalar still open from the line before. Returns
    the comment position (the line length when there is none) and the quote
    still open at the end of the line. A `#` starts a comment only outside
    quotes and at the line start or after a blank, as in YAML.
    """
    index = 0
    while index < len(line):
        character = line[index]
        if quote:
            if quote == '"' and character == "\\":
                index += 1
            elif quote == "'" and line.startswith("''", index):
                index += 1
            elif character == quote:
                quote = ""
        elif character in "'\"" and scalar_starts_at(line, index):
            quote = character
        elif character == "#" and (index == 0 or line[index - 1] in " \t"):
            return index, ""
        index += 1
    return len(line), quote


def without_yaml_comments(workflow: str) -> str:
    """Drop YAML comments and keep block scalar text whole.

    GitHub substitutes expressions everywhere in a block scalar, so a shell
    comment inside `run: |` that holds `${{ secrets.NAME }}` still reads it.
    """
    lines: list[str] = []
    block_indent: int | None = None
    quote = ""
    for line in workflow.splitlines():
        indent = len(line) - len(line.lstrip(" "))
        if block_indent is not None and (not line.strip() or indent > block_indent):
            lines.append(line)
            continue
        block_indent = None
        end, quote = comment_start(line, quote)
        line = line[:end].rstrip()
        if not quote and BLOCK_SCALAR_START.search(line):
            block_indent = re.match(r"[ \t]*(?:-[ \t]+)*", line).end()
        lines.append(line)
    return "\n".join(lines) + "\n"


def expressions(workflow: str) -> list[str]:
    text = without_yaml_comments(workflow)
    return [match[1] for match in EXPRESSION.finditer(text)] + BARE_CONDITION.findall(text)


def secret_reads(workflow: str) -> set[str]:
    """Name every secret an expression reads, upper case as GitHub compares."""
    names = {
        (token["dotted"] or token["indexed"]).upper()
        for expression in expressions(workflow)
        for token in EXPRESSION_TOKEN.finditer(expression)
        if token["dotted"] or token["indexed"]
    }
    return names - ALWAYS_AVAILABLE


def whole_context_reads(workflow: str) -> list[str]:
    """List expressions that use the secrets context without naming one secret.

    `toJSON(secrets)`, `secrets[format(...)]` or `secrets.*` hand a called
    workflow every secret it receives, and no declaration check can see which.
    """
    return [
        " ".join(expression.split())
        for expression in expressions(workflow)
        if any(token["context"] for token in EXPRESSION_TOKEN.finditer(expression))
    ]


def secret_names(block: str, indent: str) -> set[str]:
    return {name.upper() for name in nested_keys(block, indent, "secrets")}


def caller_defects(caller: str, job: str, block: str, workflows: dict[str, str]) -> list[str]:
    """List what one calling job gets wrong about the workflow it calls."""
    called = CALLED_WORKFLOW.search(block)
    if called is None:
        return []
    name = called[1].removeprefix("./.github/workflows/")
    if name not in workflows:
        return [f"{caller} job {job} calls {called[1]}, which this test cannot read"]
    passed = secret_names(block, "    ")
    return [
        f"{caller} job {job} does not pass {secret} to {name}"
        for secret in sorted(secret_reads(workflows[name]) - passed)
    ]


def called_workflow_secret_defects(workflows: dict[str, str]) -> list[str]:
    """List secrets a called workflow reads but does not declare or receive.

    `secrets: inherit` counts as not passed: it would hand every repository
    secret to the called workflow.
    """
    defects = []
    for name, workflow in workflows.items():
        call = workflow_call_block(workflow)
        if call is not None:
            declared = secret_names(call, "    ")
            defects += [
                f"{name} reads secrets.{secret} without declaring it under workflow_call"
                for secret in sorted(secret_reads(workflow) - declared)
            ]
            defects += [
                f"{name} reads the secrets context without naming one secret: {expression}"
                for expression in whole_context_reads(workflow)
            ]
        for job, block in job_blocks(workflow).items():
            defects += caller_defects(name, job, block, workflows)
    return defects


def inherited_secret_defects(workflows: dict[str, str]) -> list[str]:
    """List every `secrets: inherit`, quoted or not; comments do not count."""
    return [
        f"{name} passes every secret with secrets: inherit"
        for name, workflow in workflows.items()
        for _ in INHERITED_SECRETS.finditer(without_yaml_comments(workflow))
    ]


def step_named(job: str, header: str) -> str:
    return job.split(header, 1)[1].split("\n      - name:", 1)[0]


def gate_calls(text: str) -> list[list[str]]:
    """Return the arguments of every release verifier call in a run script."""
    return [
        match[2].replace("\\\n", " ").split()
        for match in GATE_CALL.finditer(text)
    ]


def run_script(step: str) -> str:
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


class CalledWorkflowSecretTests(unittest.TestCase):
    def test_every_called_workflow_declares_and_receives_each_secret_it_reads(self) -> None:
        workflows = workflow_texts()
        # Guard against a vacuous pass: the scan must see the known reads.
        self.assertEqual(secret_reads(workflows["build-flatpak.yml"]), {"SENTRY_DSN"})
        self.assertEqual(secret_reads(workflows["build-windows.yml"]), {"SENTRY_DSN"})
        self.assertEqual(
            secret_reads(workflows["update-homebrew.yml"]), {"HOMEBREW_TAP_DEPLOY_KEY"}
        )
        called = {
            name for name, workflow in workflows.items() if workflow_call_block(workflow) is not None
        }
        self.assertEqual(
            called,
            {"build-flatpak.yml", "build-windows.yml", "ci.yml", "update-homebrew.yml"},
        )

        self.assertEqual(called_workflow_secret_defects(workflows), [])

    def test_lost_declaration_or_pass_is_detected(self) -> None:
        workflows = workflow_texts()
        release = workflows["release.yml"]
        flatpak_passed, windows_passed = (
            job_blocks(release)[job] for job in ("flatpak", "windows")
        )
        homebrew_passed = (
            "    secrets:\n"
            "      HOMEBREW_TAP_DEPLOY_KEY: ${{ secrets.HOMEBREW_TAP_DEPLOY_KEY }}\n"
        )
        undeclared = "{} reads secrets.SENTRY_DSN without declaring it under workflow_call"
        mutations = (
            ("release.yml", flatpak_passed, flatpak_passed.replace(DSN_PASSED, ""),
             ["release.yml job flatpak does not pass SENTRY_DSN to build-flatpak.yml"]),
            ("release.yml", windows_passed, windows_passed.replace(DSN_PASSED, ""),
             ["release.yml job windows does not pass SENTRY_DSN to build-windows.yml"]),
            ("release.yml", windows_passed,
             windows_passed.replace(DSN_PASSED, "    secrets: inherit\n"),
             ["release.yml job windows does not pass SENTRY_DSN to build-windows.yml"]),
            ("release.yml", homebrew_passed, "",
             ["release.yml job homebrew does not pass HOMEBREW_TAP_DEPLOY_KEY"
              " to update-homebrew.yml"]),
            ("build-flatpak.yml", DSN_DECLARED, "",
             [undeclared.format("build-flatpak.yml")]),
            ("build-windows.yml", DSN_DECLARED, "    secrets:\n      OTHER:\n",
             [undeclared.format("build-windows.yml")]),
            ("ci.yml", "\njobs:\n", "\nenv:\n  TOKEN: ${{ secrets['NEW_TOKEN'] }}\n\njobs:\n",
             ["ci.yml reads secrets.NEW_TOKEN without declaring it under workflow_call",
              "release.yml job ci does not pass NEW_TOKEN to ci.yml"]),
            ("release.yml", "    uses: ./.github/workflows/ci.yml\n",
             "    uses: owner/repository/.github/workflows/ci.yml@main\n",
             ["release.yml job ci calls owner/repository/.github/workflows/ci.yml@main,"
              " which this test cannot read"]),
        )
        for name, present, replacement, expected in mutations:
            with self.subTest(name=name, expected=expected):
                self.assertEqual(workflows[name].count(present), 1)
                mutated = workflows[name].replace(present, replacement)
                self.assertEqual(
                    called_workflow_secret_defects(workflows | {name: mutated}), expected
                )

    def test_no_workflow_inherits_every_secret(self) -> None:
        for name, workflow in workflow_texts().items():
            with self.subTest(name=name):
                self.assertNotRegex(workflow, r"(?m)^\s*secrets:\s*inherit\b")


class ReleaseSentryDsnTests(unittest.TestCase):
    def test_release_builds_require_the_sentry_dsn_and_release_passes_it(self) -> None:
        workflows = workflow_texts()
        for name in ("build-flatpak.yml", "build-windows.yml"):
            with self.subTest(name=name):
                call = workflow_call_block(workflows[name])
                assert call is not None
                self.assertIn(DSN_DECLARED, call)
        jobs = job_blocks(workflows["release.yml"])
        for job in ("flatpak", "windows"):
            with self.subTest(job=job):
                self.assertIn(DSN_PASSED, jobs[job])

    def test_dsn_default_is_written_before_each_release_artifact_is_built(self) -> None:
        workflows = workflow_texts()
        builds = (
            ("release.yml", "package",
             "      - name: Build source and wheel distributions reproducibly\n"),
            ("build-flatpak.yml", "flatpak", "      - name: Build bundle\n"),
            # pip copies the package data when it installs, before PyInstaller runs.
            ("build-windows.yml", "executable", "      - name: Install package and build tools\n"),
        )
        for name, job_name, build_step in builds:
            with self.subTest(name=name, job=job_name):
                job = job_blocks(workflows[name])[job_name]
                self.assertEqual(job.count(DSN_WRITE_STEP), 1)
                write = step_named(job, DSN_WRITE_STEP)
                self.assertIn("          SENTRY_DSN: ${{ secrets.SENTRY_DSN }}\n", write)
                self.assertIn(DSN_RESOURCE, write)
                self.assertNotRegex(write, r"(?m)^        (?:if|continue-on-error):")
                self.assertLess(
                    job.index("      - name: Check out source\n"), job.index(DSN_WRITE_STEP)
                )
                self.assertLess(job.index(DSN_WRITE_STEP), job.index(build_step))

    def test_release_gate_runs_before_attestation_and_cannot_be_skipped(self) -> None:
        release = job_blocks(workflow_texts()["release.yml"])["release"]
        self.assertEqual(release.count(RELEASE_GATE_STEP), 1)
        order = [release.index(step) for step in (
            "      - name: Download release artifacts\n",
            RELEASE_GATE_STEP,
            "      - name: Export SPDX SBOM\n",
            "      - name: Attest artifact provenance\n",
            "      - name: Publish GitHub release\n",
        )]
        self.assertEqual(order, sorted(order))
        gate = step_named(release, RELEASE_GATE_STEP)
        self.assertIn("          scripts/verify_release_artifacts.sh \\\n", gate)
        self.assertNotRegex(gate, r"(?m)^        (?:if|continue-on-error):")
        self.assertNotIn("||", gate)
        # The publishing job never holds the DSN; it only inspects the artifacts.
        self.assertNotIn("SENTRY_DSN", release)

    def test_release_verifier_requires_the_dsn_in_every_unpacked_artifact(self) -> None:
        verifier = VERIFY_RELEASE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail\n", verifier)
        self.assertEqual(verifier.count("verify_packaged_sentry.py"), 1)
        command = verifier.split('python "$script_dir/verify_packaged_sentry.py"', 1)[1]
        command = re.match(r"(?:.*\\\n)*.*\n", command)[0]
        self.assertEqual(
            command.split(),
            [word for root in PACKAGE_ROOTS for word in ("\\", f'"$scan_root/{root}"')],
        )


FLATPAK_ENV = "          SENTRY_DSN: ${{ secrets.SENTRY_DSN }}\n"
FLATPAK_RUN = '        run: |\n          set -euo pipefail\n          if [[ -n "${SENTRY_DSN:-}" ]]; then\n'
UNDECLARED_OTHER = [
    "build-flatpak.yml reads secrets.OTHER without declaring it under workflow_call",
    "release.yml job flatpak does not pass OTHER to build-flatpak.yml",
]


def whole_context(expression: str) -> list[str]:
    return [
        "build-flatpak.yml reads the secrets context without naming one secret: "
        + expression
    ]


# (where the line goes, the line, what the contract scan must report). "env"
# adds a line after the DSN env entry of the Flatpak write step; "run" adds a
# line to that step's `run: |` block, where GitHub still evaluates `${{ }}`.
SECRETS_CONTEXT_CASES = (
    # R55-L03 Low L1: whole-context and dynamic reads.
    ("env", "          EXTRA: ${{ toJSON(secrets) }}\n", whole_context("toJSON(secrets)")),
    ("env", "          EXTRA: ${{ secrets }}\n", whole_context("secrets")),
    ("env", "          EXTRA: ${{ secrets[format('SENTRY_{0}', 'DSN')] }}\n",
     whole_context("secrets[format('SENTRY_{0}', 'DSN')]")),
    ("env", "          EXTRA: ${{ secrets[matrix.secret] }}\n",
     whole_context("secrets[matrix.secret]")),
    ("env", "          EXTRA: ${{ join(secrets.*, ',') }}\n",
     whole_context("join(secrets.*, ',')")),
    # Double quotes are not a GitHub string, so this names no secret.
    ("env", '          EXTRA: ${{ secrets["SENTRY_DSN"] }}\n',
     whole_context('secrets["SENTRY_DSN"]')),
    ("env", "        if: toJSON(secrets) != '{}'\n", whole_context("toJSON(secrets) != '{}'")),
    ("run", "          # ${{ toJSON(secrets) }}\n", whole_context("toJSON(secrets)")),
    # R55-L03 Low L2: lookalikes that read nothing new.
    ("env", "          # EXTRA: ${{ secrets.OTHER }} ${{ toJSON(secrets) }}\n", []),
    ("env", "          EXTRA: plain # ${{ secrets.OTHER }}\n", []),
    ("env", "          EXTRA: ${{ secrets.sentry_dsn }}\n", []),
    ("env", "          EXTRA: ${{ secrets['Sentry_Dsn'] }}\n", []),
    ("env", "          TOKEN: ${{ secrets.GITHUB_TOKEN }}\n", []),
    ("env", "          TOKEN: ${{ secrets.github_token }}\n", []),
    ("env", "          EXTRA: ${{ format('{0}', 'secrets.OTHER toJSON(secrets)') }}\n", []),
    ("env", "          EXTRA: ${{ github.event.inputs.secrets }}\n", []),
    ("run", '          echo "set secrets.OTHER and toJSON(secrets) in settings"\n', []),
    # Real reads next to a lookalike: each must still be seen.
    ("env", "          EXTRA: ${{ secrets.OTHER }} # comment\n", UNDECLARED_OTHER),
    ("env", '          EXTRA: "# ${{ secrets.OTHER }}"\n', UNDECLARED_OTHER),
    ("env", "          EXTRA: 'it''s # ${{ secrets.OTHER }}'\n", UNDECLARED_OTHER),
    ("env", '          EXTRA: "first\n            # ${{ secrets.OTHER }}"\n', UNDECLARED_OTHER),
    ("env", "          EXTRA: a#${{ secrets.OTHER }}\n", UNDECLARED_OTHER),
    ("env", "          EXTRA: ${{ secrets.other }}\n", UNDECLARED_OTHER),
    ("env", "          EXTRA: ${{ secrets['OTHER'] }}\n", UNDECLARED_OTHER),
    ("env", "        if: secrets.OTHER != ''\n", UNDECLARED_OTHER),
    ("run", "          # ${{ secrets.OTHER }}\n", UNDECLARED_OTHER),
    ("run", "          # comment\n          echo ${{ secrets.OTHER }}\n", UNDECLARED_OTHER),
)


class SecretsContextScanTests(unittest.TestCase):
    """R55-L03 Lows L1 and L2: what counts as a secret read in a called workflow."""

    def defects_with(self, place: str, line: str) -> list[str]:
        workflows = workflow_texts()
        flatpak = workflows["build-flatpak.yml"]
        self.assertEqual(flatpak.count(FLATPAK_ENV), 1)
        self.assertEqual(flatpak.count(FLATPAK_RUN), 1)
        if place == "env":
            flatpak = flatpak.replace(FLATPAK_ENV, FLATPAK_ENV + line)
        else:
            flatpak = flatpak.replace(FLATPAK_RUN, FLATPAK_RUN.replace("pipefail\n", "pipefail\n" + line))
        return called_workflow_secret_defects(workflows | {"build-flatpak.yml": flatpak})

    def test_scan_sees_every_read_and_ignores_every_lookalike(self) -> None:
        for place, line, expected in SECRETS_CONTEXT_CASES:
            with self.subTest(place=place, line=line):
                self.assertEqual(self.defects_with(place, line), expected)

    def test_real_workflows_hold_lookalikes_the_scan_must_skip(self) -> None:
        workflows = workflow_texts()
        # Plain shell text, not an expression, so it reads no secret.
        self.assertIn("--components=secrets", workflows["build-flatpak.yml"])
        # The declaration comment names the secret context in prose.
        self.assertIn("    # A called workflow sees a secret", workflows["build-flatpak.yml"])
        for name in ("build-flatpak.yml", "build-windows.yml", "update-homebrew.yml"):
            with self.subTest(name=name):
                self.assertEqual(whole_context_reads(workflows[name]), [])

    def test_inheriting_every_secret_is_rejected_in_any_spelling(self) -> None:
        workflows = workflow_texts()
        windows = job_blocks(workflows["release.yml"])["windows"]
        defect = ["release.yml passes every secret with secrets: inherit"]
        cases = (
            ("    secrets: inherit\n", defect),
            ('    secrets: "inherit"\n', defect),
            ("    secrets: 'inherit'\n", defect),
            ("    secrets: inherit # every secret\n", defect),
            ("    # secrets: inherit\n" + DSN_PASSED, []),
            ("    secrets: # not inherit\n      SENTRY_DSN: ${{ secrets.SENTRY_DSN }}\n", []),
        )
        self.assertEqual(inherited_secret_defects(workflows), [])
        for passed, expected in cases:
            with self.subTest(passed=passed):
                mutated = workflows["release.yml"].replace(
                    windows, windows.replace(DSN_PASSED, passed)
                )
                self.assertEqual(
                    inherited_secret_defects(workflows | {"release.yml": mutated}), expected
                )


class ReleaseGateCallTests(unittest.TestCase):
    """R55-L03 Low L3: both release verifier calls, on built and on published assets."""

    def setUp(self) -> None:
        self.release = job_blocks(workflow_texts()["release.yml"])["release"]
        self.publish = step_named(self.release, PUBLISH_STEP)
        self.verify_assets = self.publish.split("          verify_release_assets() {\n", 1)[1]
        self.verify_assets = self.verify_assets.split("\n          }\n", 1)[0] + "\n"

    def test_release_verifies_built_and_published_assets_with_the_same_arguments(self) -> None:
        self.assertEqual(len(gate_calls(workflow_texts()["release.yml"])), 2)
        self.assertEqual(
            gate_calls(step_named(self.release, RELEASE_GATE_STEP)),
            [["dist", '"$scan_root"', '"$version"', OAUTH_RESOURCE]],
        )
        self.assertEqual(
            gate_calls(self.verify_assets),
            [['"$published_dir"', '"$published_scan"', '"$version"', OAUTH_RESOURCE]],
        )

    def test_both_calls_unpack_all_four_release_artifacts(self) -> None:
        unpack = UNPACK_RELEASE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail\n", unpack)
        expected = self.publish.split("expected_assets=(\n", 1)[1].split(")\n", 1)[0]
        for artifact in RELEASE_ARTIFACTS:
            with self.subTest(artifact=artifact):
                self.assertEqual(unpack.count(f'"$artifact_dir/{artifact}"'), 1)
                self.assertIn(f'"{artifact}"\n', expected)
        # The published folder must hold exactly the expected assets before the gate.
        self.assertLess(
            self.verify_assets.index('cmp "$RUNNER_TEMP/expected-assets.txt"'),
            self.verify_assets.index("scripts/verify_release_artifacts.sh"),
        )

    def test_failed_published_asset_gate_stops_the_job_before_publication(self) -> None:
        self.assertTrue(run_script(self.publish).startswith("set -euo pipefail\n"))
        self.assertNotRegex(self.publish, r"(?m)^        (?:if|continue-on-error):")
        self.assertNotRegex(self.publish, r"set \+e|\btrap\b|\|\| *true")
        # The exact argument lists above rule out a trailing `|| true`; this
        # rules out a `cmd &&` or `cmd ||` line that would chain into the call.
        self.assertNotRegex(
            workflow_texts()["release.yml"],
            r"(?:&&|\|\||\|)[ \t]*\n[ \t]*scripts/verify_release_artifacts\.sh",
        )
        # A call inside `if`, `!`, `||` or `&&` would switch off `set -e` in it.
        uses = re.findall(r"(?m)^ *(.*\bverify_release_assets\b.*)$", self.publish)
        self.assertEqual(
            uses,
            ["verify_release_assets() {", "verify_release_assets", "verify_release_assets"],
        )
        first, second = (
            match.start() for match in re.finditer(r"(?m)^ *verify_release_assets$", self.publish)
        )
        self.assertLess(first, self.publish.index('echo "Release $RELEASE_TAG is already published"'))
        self.assertLess(self.publish.index("gh release upload"), second)
        self.assertLess(second, self.publish.index("--draft=false"))


class EarlyDsnCheckTests(unittest.TestCase):
    """R55-L03 Low L6: a missing or blank SENTRY_DSN fails in the first minute."""

    def setUp(self) -> None:
        self.jobs = job_blocks(workflow_texts()["release.yml"])
        self.step = step_named(self.jobs["validate-release"], EARLY_DSN_STEP)

    def test_validate_release_checks_the_secret_before_anything_else(self) -> None:
        steps = self.jobs["validate-release"].split("    steps:\n", 1)[1]
        self.assertTrue(steps.lstrip(" #").startswith("The release gate checks"))
        self.assertLess(steps.index(EARLY_DSN_STEP), steps.index("      - name: Check out source\n"))
        self.assertIn("        shell: bash\n", self.step)
        self.assertIn("        env:\n          SENTRY_DSN: ${{ secrets.SENTRY_DSN }}\n", self.step)
        self.assertNotRegex(self.step, r"(?m)^        (?:if|continue-on-error):")
        # Every build waits for validate-release, so a failure here stops them all.
        for job in ("ci", "package", "flatpak", "windows"):
            with self.subTest(job=job):
                self.assertIn("    needs: validate-release\n", self.jobs[job])

    def test_early_check_never_prints_the_value_or_its_length(self) -> None:
        script = run_script(self.step)
        self.assertNotRegex(script, r"set\s+-\w*x|xtrace|\$\{#")
        printing = [line for line in script.splitlines() if re.match(r"\s*(?:echo|printf)\b", line)]
        self.assertEqual(len(printing), 2)
        for line in printing:
            with self.subTest(line=line):
                self.assertNotIn("$", line)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "runs the step in bash")
    def test_early_check_fails_on_a_missing_or_blank_secret(self) -> None:
        blank = "::error::SENTRY_DSN repository secret is missing or blank\n"
        cases = (
            ("unset", None, 1, blank),
            ("empty", "", 1, blank),
            ("blank", " \t\n ", 1, blank),
            ("set", FAKE_DSN, 0, "SENTRY_DSN repository secret is set\n"),
            ("set with newline", f"{FAKE_DSN}\n", 0, "SENTRY_DSN repository secret is set\n"),
        )
        for case, value, returncode, output in cases:
            with self.subTest(case=case):
                environment = {"PATH": os.environ.get("PATH", os.defpath)}
                if value is not None:
                    environment["SENTRY_DSN"] = value
                # GitHub runs `shell: bash` steps as `bash --noprofile --norc -eo pipefail`.
                result = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", run_script(self.step)],
                    capture_output=True,
                    check=False,
                    env=environment,
                    text=True,
                )

                self.assertEqual((result.returncode, result.stdout, result.stderr), (returncode, output, ""))


if __name__ == "__main__":
    unittest.main()
