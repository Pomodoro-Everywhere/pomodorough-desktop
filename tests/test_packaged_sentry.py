from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pomodorough.sentry_monitoring import SENTRY_DSN_FORMAT


ROOT = Path(__file__).parents[1]
VALIDATOR = ROOT / "scripts" / "verify_packaged_sentry.py"
# Built at run time so the key is distinctive enough to search the output for.
DSN_KEY = "0123456789abcdef" * 2
DSN = f"https://{DSN_KEY}@example.ingest.sentry.io/1"
VALID = DSN.encode("utf-8")
# Where each unpacked release artifact keeps the resource the app reads. The
# folder names are the ones scripts/unpack_release_artifacts.sh produces.
APP_RESOURCE = {
    "wheel": "pomodorough/resources/sentry_dsn_default",
    "sdist": "pomodorough_linux-1.2.3/src/pomodorough/resources/sentry_dsn_default",
    "flatpak-root": (
        "files/lib/python3.13/site-packages/pomodorough/resources/sentry_dsn_default"
    ),
    "windows": (
        "Pomodorough-1.2.3-windows-x86_64.exe_extracted/"
        "pomodorough/resources/sentry_dsn_default"
    ),
}
CAN_DENY_READ = os.name == "posix" and os.geteuid() != 0
WITHOUT_DSN = "release artifact without a packaged Sentry DSN default: {}. "
UNEXPECTED_COPY = (
    "release artifact with a second or misplaced Sentry DSN default: {}. "
    "Each artifact must hold exactly one, at the path the app reads.\n"
)


class PackagedSentryCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scan_root = Path(temporary.name)

    def package(self, artifact: str, payload: bytes | None, resource: str = "") -> Path:
        package_root = self.scan_root / artifact
        package_root.mkdir(exist_ok=True)
        path = package_root / (resource or APP_RESOURCE[artifact])
        if payload is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        return path

    def run_validator(self, *artifacts: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR),
                *(str(self.scan_root / artifact) for artifact in artifacts or APP_RESOURCE),
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        # The check reports counts and paths, never the DSN, and never a traceback.
        self.assertNotIn(DSN_KEY, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result


class PackagedSentryValidationTests(PackagedSentryCase):
    def test_accepts_valid_dsn_in_every_artifact_and_reports_each_count(self) -> None:
        for artifact in APP_RESOURCE:
            self.package(artifact, VALID)

        result = self.run_validator()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [f"packaged Sentry DSN default in {artifact}: 1" for artifact in APP_RESOURCE]
            + ["packaged Sentry DSN defaults verified (4)"],
        )

    def test_accepts_bom_prefixed_dsn(self) -> None:
        self.package("windows", b"\xef\xbb\xbf" + VALID)

        result = self.run_validator("windows")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("packaged Sentry DSN defaults verified (1)", result.stdout)

    def test_rejects_release_when_any_artifact_lacks_the_dsn(self) -> None:
        for without in (("flatpak-root", "windows"), ("wheel",), tuple(APP_RESOURCE)):
            with self.subTest(without=without):
                for artifact in APP_RESOURCE:
                    resource = self.package(artifact, VALID)
                    if artifact in without:
                        resource.unlink()

                result = self.run_validator()

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(
                    "release artifact without a packaged Sentry DSN default: "
                    f"{', '.join(without)}. ",
                    result.stderr,
                )
                for artifact in APP_RESOURCE:
                    count = 0 if artifact in without else 1
                    self.assertIn(
                        f"packaged Sentry DSN default in {artifact}: {count}\n",
                        result.stdout,
                    )
                self.assertNotIn("verified", result.stdout)

    def test_rejects_empty_file(self) -> None:
        self.package("wheel", b"  \n")

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("packaged Sentry DSN default in wheel: 0\n", result.stdout)
        self.assertIn("without a packaged Sentry DSN default: wheel. ", result.stderr)

    def test_rejects_dsn_outside_the_path_the_app_reads(self) -> None:
        for resource in (
            "sentry_dsn_default",
            "docs/sentry_dsn_default",
            "resources/sentry_dsn_default",
            "pomodorough/sentry_dsn_default",
            "pomodorough/resources/backup/sentry_dsn_default",
        ):
            with self.subTest(resource=resource):
                path = self.package("windows", VALID, resource)

                result = self.run_validator("windows")
                path.unlink()

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("packaged Sentry DSN default in windows: 0\n", result.stdout)

    def test_rejects_malformed_dsn(self) -> None:
        for payload in (
            b"not-a-dsn",
            b"https://public@example.ingest.sentry.io",
            b"http://public@example.ingest.sentry.io/1",
            b"\xef\xbb\xbfbogus",
            b'"' + VALID + b'"',
        ):
            with self.subTest(payload=payload):
                self.package("wheel", payload)

                result = self.run_validator("wheel")

                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid packaged Sentry DSN", result.stderr)

    def test_rejects_malformed_stray_copy_next_to_a_valid_dsn(self) -> None:
        self.package("sdist", VALID)
        self.package("sdist", b"not-a-dsn", "stray/sentry_dsn_default")

        result = self.run_validator("sdist")

        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid packaged Sentry DSN", result.stderr)

    def test_rejects_undecodable_resource(self) -> None:
        self.package("wheel", b"\xff\xfe" + VALID)

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 1)
        self.assertIn("unreadable packaged Sentry DSN", result.stderr)

    @unittest.skipUnless(CAN_DENY_READ, "needs POSIX permissions and a non-root user")
    def test_rejects_resource_or_directory_without_read_permission(self) -> None:
        resource = self.package("wheel", VALID)
        cases = (
            (resource, "unreadable packaged Sentry DSN"),
            (resource.parent, "unreadable package directory for Sentry DSN check"),
        )
        for path, message in cases:
            with self.subTest(path=path.name):
                mode = stat.S_IMODE(path.stat().st_mode)
                path.chmod(0)
                try:
                    result = self.run_validator("wheel")
                finally:
                    path.chmod(mode)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)

    def test_rejects_missing_package_root(self) -> None:
        self.package("wheel", VALID)

        result = self.run_validator("wheel", "sdist")

        self.assertEqual(result.returncode, 1)
        self.assertIn("missing package root", result.stderr)

    def test_accepts_exactly_the_dsn_shape_the_app_accepts(self) -> None:
        spec = importlib.util.spec_from_file_location("verify_packaged_sentry", VALIDATOR)
        assert spec is not None and spec.loader is not None
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)

        self.assertEqual(validator.DSN_FORMAT.pattern, SENTRY_DSN_FORMAT.pattern)
        self.assertEqual(validator.DSN_FORMAT.flags, SENTRY_DSN_FORMAT.flags)


# One valid DSN at a path that only resembles the one the app reads.
MISPLACED_RESOURCE = {
    "wheel": (
        "share/doc/pomodorough/resources/sentry_dsn_default",
        "pomodorough_linux-1.2.3/src/pomodorough/resources/sentry_dsn_default",
        "src/pomodorough/resources/sentry_dsn_default",
    ),
    "sdist": (
        "pomodorough/resources/sentry_dsn_default",
        "src/pomodorough/resources/sentry_dsn_default",
        "pomodorough_linux-1.2.3/pomodorough/resources/sentry_dsn_default",
        "pomodorough_linux-1.2.3/build/lib/pomodorough/resources/sentry_dsn_default",
        "pomodorough_linux-/src/pomodorough/resources/sentry_dsn_default",
        "pomodorough-linux-1.2.3/src/pomodorough/resources/sentry_dsn_default",
        "vendor/pomodorough_linux-1.2.3/src/pomodorough/resources/sentry_dsn_default",
    ),
    "flatpak-root": (
        "pomodorough/resources/sentry_dsn_default",
        "lib/python3.13/site-packages/pomodorough/resources/sentry_dsn_default",
        "export/lib/python3.13/site-packages/pomodorough/resources/sentry_dsn_default",
        "files/share/doc/pomodorough/resources/sentry_dsn_default",
        "files/lib/python3.13/dist-packages/pomodorough/resources/sentry_dsn_default",
        "files/lib/python3.13/pomodorough/resources/sentry_dsn_default",
        "files/lib/python3/site-packages/pomodorough/resources/sentry_dsn_default",
        "files/lib/python2.7/site-packages/pomodorough/resources/sentry_dsn_default",
        "files/lib/python3x13/site-packages/pomodorough/resources/sentry_dsn_default",
    ),
    "windows": (
        "pomodorough/resources/sentry_dsn_default",
        "Pomodorough-1.2.3-windows-x86_64.exe/pomodorough/resources/sentry_dsn_default",
        "Pomodorough-1.2.3-windows-arm64.exe_extracted/"
        "pomodorough/resources/sentry_dsn_default",
        "Pomodorough--windows-x86_64.exe_extracted/pomodorough/resources/sentry_dsn_default",
        "Other-1.2.3-windows-x86_64.exe_extracted/pomodorough/resources/sentry_dsn_default",
        "Pomodorough-1.2.3-windows-x86_64.exe_extracted/PYZ.pyz_extracted/"
        "pomodorough/resources/sentry_dsn_default",
    ),
}
# A second folder that also fits the versioned part of the application path.
SECOND_APP_RESOURCE = {
    "sdist": "pomodorough_linux-1.2.4/src/pomodorough/resources/sentry_dsn_default",
    "flatpak-root": (
        "files/lib/python3.14/site-packages/pomodorough/resources/sentry_dsn_default"
    ),
    "windows": (
        "Pomodorough-1.2.4-windows-x86_64.exe_extracted/"
        "pomodorough/resources/sentry_dsn_default"
    ),
}


class ExactApplicationPathTests(PackagedSentryCase):
    """R55-L03 Low L4: one DSN per artifact, at the exact path the app reads."""

    def test_accepts_other_release_versions_and_python_minors(self) -> None:
        resources = (
            ("sdist", "pomodorough_linux-10.20.30/src/pomodorough/resources/sentry_dsn_default"),
            ("flatpak-root",
             "files/lib/python3.9/site-packages/pomodorough/resources/sentry_dsn_default"),
            ("windows", "Pomodorough-10.20.30-windows-x86_64.exe_extracted/"
                        "pomodorough/resources/sentry_dsn_default"),
        )
        for artifact, resource in resources:
            with self.subTest(artifact=artifact):
                self.package(artifact, VALID, resource)

                result = self.run_validator(artifact)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"packaged Sentry DSN default in {artifact}: 1\n"
                    "packaged Sentry DSN defaults verified (1)\n",
                )

    def test_rejects_the_only_dsn_at_a_path_that_resembles_the_app_path(self) -> None:
        for artifact, resources in MISPLACED_RESOURCE.items():
            for resource in resources:
                with self.subTest(artifact=artifact, resource=resource):
                    misplaced = self.package(artifact, VALID, resource)

                    result = self.run_validator(artifact)
                    misplaced.unlink()

                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertEqual(
                        result.stdout, f"packaged Sentry DSN default in {artifact}: 0\n"
                    )
                    self.assertIn(WITHOUT_DSN.format(artifact), result.stderr)
                    self.assertIn(UNEXPECTED_COPY.format(misplaced), result.stderr)

    def test_rejects_wrong_case_folder_names(self) -> None:
        misplaced = self.package("wheel", VALID, "Pomodorough/Resources/sentry_dsn_default")

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "packaged Sentry DSN default in wheel: 0\n")
        self.assertIn(UNEXPECTED_COPY.format(misplaced), result.stderr)

    def test_rejects_a_second_copy_anywhere_in_the_artifact(self) -> None:
        strays = (
            ("sentry_dsn_default", VALID),
            ("docs/sentry_dsn_default", VALID),
            ("share/doc/pomodorough/resources/sentry_dsn_default", VALID),
            # An empty second file is still a second file.
            ("docs/sentry_dsn_default", b""),
        )
        for artifact in APP_RESOURCE:
            self.package(artifact, VALID)
            for resource, payload in strays:
                with self.subTest(artifact=artifact, resource=resource, payload=payload):
                    stray = self.package(artifact, payload, resource)

                    result = self.run_validator(artifact)
                    stray.unlink()

                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertEqual(
                        result.stdout, f"packaged Sentry DSN default in {artifact}: 1\n"
                    )
                    self.assertEqual(result.stderr, UNEXPECTED_COPY.format(stray))

    def test_rejects_a_second_copy_inside_the_resource_folder(self) -> None:
        resource = self.package("wheel", VALID)
        nested = resource.parent / "backup" / "sentry_dsn_default"
        nested.parent.mkdir()
        nested.write_bytes(VALID)

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr, UNEXPECTED_COPY.format(nested))

    def test_rejects_two_folders_that_both_fit_the_app_path(self) -> None:
        for artifact, resource in SECOND_APP_RESOURCE.items():
            with self.subTest(artifact=artifact):
                first = self.package(artifact, VALID)
                second = self.package(artifact, VALID, resource)

                result = self.run_validator(artifact)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(
                    result.stdout, f"packaged Sentry DSN default in {artifact}: 2\n"
                )
                self.assertEqual(result.stderr, UNEXPECTED_COPY.format(f"{first}, {second}"))

    def test_one_stray_copy_fails_a_release_whose_four_artifacts_hold_the_dsn(self) -> None:
        for artifact in APP_RESOURCE:
            self.package(artifact, VALID)
        stray = self.package("flatpak-root", VALID, "files/share/sentry_dsn_default")

        result = self.run_validator()

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            result.stdout.splitlines(),
            [f"packaged Sentry DSN default in {artifact}: 1" for artifact in APP_RESOURCE],
        )
        self.assertEqual(result.stderr, UNEXPECTED_COPY.format(stray))

    def test_rejects_package_root_that_is_not_a_release_artifact(self) -> None:
        # The folder carries the fake key as its name: the message must not echo it.
        self.package(DSN_KEY, VALID, APP_RESOURCE["wheel"])

        result = self.run_validator(DSN_KEY)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            "unknown release artifact for Sentry DSN check: a package root must be "
            "named wheel, sdist, flatpak-root or windows\n",
        )

    @unittest.skipUnless(os.name == "posix", "needs symbolic links")
    def test_rejects_symbolic_link_in_place_of_the_dsn_file(self) -> None:
        target = self.scan_root / "outside" / "dsn"
        target.parent.mkdir()
        target.write_bytes(VALID)
        resource = self.package("wheel", None)
        resource.parent.mkdir(parents=True)
        stray = self.scan_root / "wheel" / "docs" / "sentry_dsn_default"
        stray.parent.mkdir()
        for link, app_payload in ((resource, None), (stray, VALID)):
            with self.subTest(link=link.parent.name):
                if app_payload is not None:
                    resource.write_bytes(app_payload)
                link.symlink_to(target)

                result = self.run_validator("wheel")
                link.unlink()

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, f"packaged Sentry DSN is not a regular file: {link}\n"
                )

    @unittest.skipUnless(os.name == "posix", "needs symbolic links")
    def test_does_not_follow_a_linked_resource_folder(self) -> None:
        outside = self.scan_root / "outside" / "sentry_dsn_default"
        outside.parent.mkdir()
        outside.write_bytes(VALID)
        resource = self.package("wheel", None)
        resource.parent.parent.mkdir(parents=True)
        resource.parent.symlink_to(outside.parent, target_is_directory=True)

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "packaged Sentry DSN default in wheel: 0\n")
        self.assertIn(WITHOUT_DSN.format("wheel"), result.stderr)


class GateFailureTextTests(PackagedSentryCase):
    """Every failure is one classified line that is safe in a public log."""

    @unittest.skipUnless(CAN_DENY_READ, "needs POSIX permissions and a non-root user")
    def test_rejects_folder_that_can_be_listed_but_not_searched(self) -> None:
        # R55-L03 Low L5: such a folder still lists its entries, and the first
        # look at one of them fails. `resources` holds the DSN file itself;
        # `pomodorough` holds only the `resources` folder.
        resource = self.package("wheel", VALID)
        cases = ((resource.parent, resource), (resource.parent.parent, resource.parent))
        for folder, entry in cases:
            with self.subTest(folder=folder.name):
                mode = stat.S_IMODE(folder.stat().st_mode)
                folder.chmod(stat.S_IRUSR)
                try:
                    result = self.run_validator("wheel")
                finally:
                    folder.chmod(mode)

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr,
                    f"unreadable package entry for Sentry DSN check: {entry}\n",
                )

    def test_never_echoes_an_argument_that_is_not_a_package_root(self) -> None:
        # A caller that passes the value where a folder belongs must not see it
        # in the log. The exact stderr below holds no part of the fake value.
        result = subprocess.run(
            [sys.executable, str(VALIDATOR), DSN],
            capture_output=True,
            check=False,
            text=True,
        )

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "missing package root for Sentry DSN check\n")

    def test_failure_texts_name_paths_and_never_the_packaged_value(self) -> None:
        # A value that is not a DSN stands in for one that must stay private.
        private = b"private-" + DSN_KEY.encode("ascii")
        resource = self.package("wheel", private)
        stray = self.package("wheel", None, "docs/sentry_dsn_default")
        stray.parent.mkdir()
        cases = (
            (private, None, f"invalid packaged Sentry DSN: {resource}\n"),
            (b"\xff" + private, None, f"unreadable packaged Sentry DSN: {resource}\n"),
            (VALID, b"\xff" + private, f"unreadable packaged Sentry DSN: {stray}\n"),
            (VALID, private, f"invalid packaged Sentry DSN: {stray}\n"),
        )
        for app_payload, stray_payload, message in cases:
            with self.subTest(message=message):
                resource.write_bytes(app_payload)
                if stray_payload is not None:
                    stray.write_bytes(stray_payload)

                result = self.run_validator("wheel")

                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, message)

    def test_accepts_dsn_shaped_placeholder(self) -> None:
        # R55-L03 Low L7, pinned on purpose and not a defect to fix here: the
        # gate runs offline, so it proves the shape and the location of the
        # value, not that Sentry accepts the key. Only a real event from an
        # installed release proves that. If the gate ever learns to reject
        # placeholders, change this test together with it.
        self.package("wheel", b"https://public@example.invalid/0")

        result = self.run_validator("wheel")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "packaged Sentry DSN default in wheel: 1\n"
            "packaged Sentry DSN defaults verified (1)\n",
        )


if __name__ == "__main__":
    unittest.main()
