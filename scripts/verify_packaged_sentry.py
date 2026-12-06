#!/usr/bin/env python3
"""Fail closed when a release artifact lacks a well-formed Sentry DSN default.

A release must not ship without crash reporting. Every package root is one
unpacked release artifact, named `wheel`, `sdist`, `flatpak-root` or
`windows`. Each must hold exactly one `sentry_dsn_default` file, non-empty,
at the exact path the installed app reads in that artifact type. A second
copy anywhere else in the artifact fails the release: a copy under another
parent folder does not reach the app, and it would hide a missing one.

Baked-in telemetry defaults flow through OS-specific writers (notably
PowerShell, which can emit a UTF-8 BOM), so every discovered
`sentry_dsn_default` resource is decoded BOM-tolerantly and a non-empty
value must match the Sentry DSN shape.

The output names each artifact with a count, and paths on failure. It never
prints a DSN, file content, exception text or an unchecked argument.
"""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path
from typing import NamedTuple

RESOURCE_NAME = "sentry_dsn_default"
# The folder that holds the resource in each unpacked artifact, relative to
# the package root that scripts/unpack_release_artifacts.sh produces. Only
# the release version and the Python minor version vary.
APP_RESOURCE_DIRECTORY = {
    "wheel": re.compile(r"pomodorough/resources"),
    "sdist": re.compile(r"pomodorough_linux-[^/]+/src/pomodorough/resources"),
    "flatpak-root": re.compile(
        r"files/lib/python3\.[0-9]+/site-packages/pomodorough/resources"
    ),
    "windows": re.compile(
        r"Pomodorough-[^/]+-windows-x86_64\.exe_extracted/pomodorough/resources"
    ),
}
DSN_FORMAT = re.compile(r"^https://[^@\s]+@[^/\s]+/\d+/?$")
ARTIFACT_WITHOUT_DSN = (
    "release artifact without a packaged Sentry DSN default: {artifacts}. "
    "Either the SENTRY_DSN repository secret is missing or blank, or the "
    "workflow that built the artifact did not receive it: a called workflow "
    "must declare the secret under workflow_call and the calling job must "
    "pass it."
)
UNEXPECTED_COPY = (
    "release artifact with a second or misplaced Sentry DSN default: {copies}. "
    "Each artifact must hold exactly one, at the path the app reads."
)
# The folder name is not echoed: it is an unchecked argument.
UNKNOWN_ARTIFACT = (
    "unknown release artifact for Sentry DSN check: a package root must be "
    "named wheel, sdist, flatpak-root or windows"
)


class PackagedDsnError(Exception):
    """A package root or DSN resource that cannot be verified."""


class PackagedDsn(NamedTuple):
    """What one artifact holds: DSN defaults the app reads, and other copies."""

    count: int
    unexpected_copies: list[Path]


def _raise_walk_error(error: OSError) -> None:
    raise PackagedDsnError(
        f"unreadable package directory for Sentry DSN check: {error.filename}"
    ) from None


def _entry_mode(entry: Path) -> int:
    try:
        return entry.lstat().st_mode
    except OSError:
        raise PackagedDsnError(
            f"unreadable package entry for Sentry DSN check: {entry}"
        ) from None


def _copies(root: Path) -> list[Path]:
    """List every file named like the DSN resource.

    Linked directories are not followed, and a link or a special file in
    place of the resource is an error: neither is a packaged DSN.
    """
    copies: list[Path] = []
    for directory, directory_names, file_names in os.walk(
        root,
        followlinks=False,
        onerror=_raise_walk_error,
    ):
        directory_path = Path(directory)
        directory_names[:] = sorted(
            name
            for name in directory_names
            if not stat.S_ISLNK(_entry_mode(directory_path / name))
        )
        if RESOURCE_NAME not in file_names:
            continue
        copy = directory_path / RESOURCE_NAME
        if not stat.S_ISREG(_entry_mode(copy)):
            raise PackagedDsnError(f"packaged Sentry DSN is not a regular file: {copy}")
        copies.append(copy)
    return copies


def _read_dsn(resource: Path) -> str:
    try:
        return resource.read_bytes().decode("utf-8-sig").strip()
    except (OSError, ValueError):
        raise PackagedDsnError(f"unreadable packaged Sentry DSN: {resource}") from None


def _holds_dsn(copy: Path) -> bool:
    dsn = _read_dsn(copy)
    if dsn and not DSN_FORMAT.match(dsn):
        raise PackagedDsnError(f"invalid packaged Sentry DSN: {copy}")
    return bool(dsn)


def _packaged_dsn(root: Path) -> PackagedDsn:
    """Count the DSN defaults at the path the app reads and list other copies.

    A malformed DSN anywhere under the root is an error, so a stray copy
    cannot hide behind a valid one. Two folders can both fit the versioned
    part of the application path; then neither is the one expected copy.
    """
    if not root.is_dir():
        raise PackagedDsnError("missing package root for Sentry DSN check")
    app_directory = APP_RESOURCE_DIRECTORY.get(root.resolve().name)
    if app_directory is None:
        raise PackagedDsnError(UNKNOWN_ARTIFACT)
    count = 0
    app_copies: list[Path] = []
    unexpected_copies: list[Path] = []
    for copy in _copies(root):
        holds_dsn = _holds_dsn(copy)
        if not app_directory.fullmatch(copy.parent.relative_to(root).as_posix()):
            unexpected_copies.append(copy)
            continue
        app_copies.append(copy)
        count += holds_dsn
    if len(app_copies) > 1:
        unexpected_copies.extend(app_copies)
    return PackagedDsn(count, unexpected_copies)


def _report(verified: int, without_dsn: list[str], unexpected_copies: list[Path]) -> int:
    if without_dsn:
        print(
            ARTIFACT_WITHOUT_DSN.format(artifacts=", ".join(without_dsn)),
            file=sys.stderr,
        )
    if unexpected_copies:
        copies = ", ".join(sorted(str(copy) for copy in unexpected_copies))
        print(UNEXPECTED_COPY.format(copies=copies), file=sys.stderr)
    if without_dsn or unexpected_copies:
        return 1
    print(f"packaged Sentry DSN defaults verified ({verified})")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(f"usage: {Path(sys.argv[0]).name} PACKAGE_ROOT...", file=sys.stderr)
        return 2
    verified = 0
    without_dsn: list[str] = []
    unexpected_copies: list[Path] = []
    for value in sys.argv[1:]:
        root = Path(value)
        try:
            packaged = _packaged_dsn(root)
        except PackagedDsnError as error:
            print(str(error), file=sys.stderr)
            return 1
        artifact = root.resolve().name
        print(f"packaged Sentry DSN default in {artifact}: {packaged.count}", flush=True)
        verified += packaged.count
        unexpected_copies.extend(packaged.unexpected_copies)
        if not packaged.count:
            without_dsn.append(artifact)
    return _report(verified, without_dsn, unexpected_copies)


if __name__ == "__main__":
    raise SystemExit(main())
