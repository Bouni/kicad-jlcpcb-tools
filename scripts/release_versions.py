"""Version numbers for nightly builds and releases in KiCad's Plugin and Content Manager.

Run from the repository root, in a checkout with its tags:

    python3 -m scripts.release_versions info TAG
    python3 -m scripts.release_versions next-release NIGHTLY_TAG
    python3 -m scripts.release_versions next-nightly COMMIT

A nightly build is tagged ``nightly-YYYY-MM-DD`` and published as version
``YYYY.MMDD`` with status "development". A release is tagged with its own
three-part version, normally ``YYYY.MM.NN``, and published as "stable"; two-part
versions are left to nightlies. KiCad offers an update only when it is newer
and at least as stable as the installed version, so stable users never see
nightlies, and a nightly user is offered a release only if it sorts above
every nightly. Within a year ``YYYY.MMDD`` always does (any month and day is
at least 101, any month at most 12). Across a new year it does not, so a
release must wait until that year's first nightly is in the plugin manager:
``info`` and ``next-release`` refuse it until then, and ``next-nightly`` makes
one on a year's first night even when main has not changed.
"""

import argparse
from datetime import date, datetime, timezone
import json
import re
import subprocess
import sys
from typing import Optional
import urllib.request

NIGHTLY_TAG = re.compile(r"nightly-(\d{4})-(\d{2})-(\d{2})")
# A release version as KiCad's schema accepts it, with all three parts.
RELEASE_VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,6}")
# kicad-pcm.yml packages a tag with the tag's own copy of this module.
TOOLING = "scripts/release_versions.py"
# The plugin manager's view of what is published.
FEED = (
    "https://raw.githubusercontent.com/Bouni/bouni-kicad-repository/main/packages.json"
)
PACKAGE = "com.github.bouni.kicad-jlcpcb-tools"


class ReleaseError(Exception):
    """A tag that cannot be published, with the reason to show."""


class NoNightly(Exception):
    """Tonight gets no nightly build, with the reason to show."""


def version_key(version: str) -> tuple[int, int, int]:
    """Sort key KiCad uses: each part as a number, a missing part as 0."""
    parts = [int(part) for part in version.split(".")] + [0, 0]
    return parts[0], parts[1], parts[2]


def pcm_version(tag: str) -> tuple[str, str]:
    """Return the PCM version and status a tag is published with."""
    nightly = NIGHTLY_TAG.fullmatch(tag)
    if nightly:
        year, month, day = nightly.groups()
        try:
            date(int(year), int(month), int(day))
        except ValueError as error:
            raise ReleaseError(f"{tag!r} is not a real date: {error}") from error
        return f"{year}.{month}{day}", "development"
    if RELEASE_VERSION.fullmatch(tag):
        return tag, "stable"
    raise ReleaseError(
        f"{tag!r} is neither nightly-YYYY-MM-DD nor a three-part release version "
        "KiCad accepts, such as 2026.12.11 (two-part versions belong to nightlies)"
    )


def newest_nightly(tags: list[str]) -> Optional[str]:
    """Return the newest nightly tag, or None when there is none."""
    nightlies = sorted(tag for tag in tags if NIGHTLY_TAG.fullmatch(tag))
    return nightlies[-1] if nightlies else None


def check_release(version: str, nightlies: list[str]) -> None:
    """Refuse a release that would sort above every published nightly.

    ``nightlies`` are the development versions in the plugin manager. A
    nightly user is offered the newest version of any status, and installing
    a release puts them on the stable track for good. With no nightly
    published there is nobody to protect.
    """
    if not nightlies:
        return
    newest = max(nightlies, key=version_key)
    if version_key(version) >= version_key(newest):
        raise ReleaseError(
            f"Release {version} would sort above {newest}, the newest nightly in "
            "the plugin manager, so nightly users would be moved to it. Wait "
            "until a nightly from this year is published, then run this again."
        )


def next_release(
    nightly: str, tags: list[str], nightlies: list[str], today: date
) -> str:
    """Return the tag for releasing a nightly: the next YYYY.MM.NN for today's month.

    The nightly must exist and must not be the newest one, so that users who
    keep up with nightlies already have a newer build than the one released.
    ``nightlies`` are the development versions in the plugin manager.
    """
    if not NIGHTLY_TAG.fullmatch(nightly):
        raise ReleaseError(f"{nightly!r} is not a nightly tag (nightly-YYYY-MM-DD)")
    if nightly not in tags:
        raise ReleaseError(f"There is no tag {nightly}")
    if nightly == newest_nightly(tags):
        raise ReleaseError(
            f"{nightly} is the newest nightly. Release one that a newer nightly has "
            "followed, so that nightly users stay on nightlies."
        )
    # Numbered as KiCad reads them, so 2026.12.1 and 2026.12.01 are one number.
    numbers = [
        version_key(tag)[2]
        for tag in tags
        if RELEASE_VERSION.fullmatch(tag)
        and version_key(tag)[:2] == (today.year, today.month)
    ]
    tag = f"{today.year:04d}.{today.month:02d}.{max(numbers, default=0) + 1:02d}"
    check_release(tag, nightlies)
    return tag


def next_nightly(
    commit: str,
    tags: list[str],
    newest_commit: Optional[str],
    descends: bool,
    has_tooling: bool,
    today: date,
) -> str:
    """Return the tag for tonight's nightly build of ``commit``.

    ``newest_commit`` is the commit of the newest nightly, ``descends`` says
    whether ``commit`` is that commit or follows it, and ``has_tooling`` says
    whether ``commit`` has this module, without which it cannot be packaged.
    An older commit, such as one whose newer successor's Tests run is being
    re-run, would publish older code as a newer nightly. A commit the newest
    nightly already has gets no new nightly, except when that nightly is from
    an earlier year: until a year has a nightly, every release is refused.
    """
    tag = f"nightly-{today:%Y-%m-%d}"
    if tag in tags:
        raise NoNightly(f"{tag} exists already")
    if not has_tooling:
        raise NoNightly(f"{commit} predates nightly builds (it has no {TOOLING})")
    newest = newest_nightly(tags)
    if newest is None:
        return tag
    if not descends:
        raise NoNightly(f"{commit} does not follow {newest}, the newest nightly")
    if newest_commit == commit:
        nightly = NIGHTLY_TAG.fullmatch(newest)
        if nightly and int(nightly.group(1)) == today.year:
            raise NoNightly(f"{newest} already has {commit}, the newest tested commit")
    return tag


def published_nightlies() -> list[str]:
    """Return the development versions the plugin manager lists now."""
    try:
        with urllib.request.urlopen(FEED, timeout=30) as response:
            feed = json.load(response)
    except (OSError, ValueError) as error:
        raise ReleaseError(f"Cannot read {FEED}: {error}") from error
    return [
        version["version"]
        for package in feed["packages"]
        if package["identifier"] == PACKAGE
        for version in package["versions"]
        if version["status"] == "development"
    ]


def git_tags() -> list[str]:
    """Return every tag in the current checkout."""
    result = subprocess.run(
        ["git", "tag", "--list"], check=True, capture_output=True, text=True
    )
    return result.stdout.split()


def git_tag_commit(tag: str) -> str:
    """Return the commit a tag points at."""
    result = subprocess.run(
        ["git", "rev-parse", f"refs/tags/{tag}^{{commit}}"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def git_has_file(commit: str, path: str) -> bool:
    """Say whether a commit has a file."""
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{commit}:{path}"], check=False, capture_output=True
    )
    return result.returncode == 0


def git_descends(commit: str, ancestor: str) -> bool:
    """Say whether a commit is ``ancestor`` or follows it."""
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, commit],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def main(argv: Optional[list[str]] = None) -> int:
    """Run one command; print its result, or the reason it was refused."""
    parser = argparse.ArgumentParser(
        description="Version numbers for nightly builds and releases."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    info_command = commands.add_parser(
        "info", help="print version= and status= lines for GITHUB_OUTPUT"
    )
    info_command.add_argument("tag")
    release_command = commands.add_parser(
        "next-release", help="print the tag for releasing a nightly"
    )
    release_command.add_argument("nightly")
    nightly_command = commands.add_parser(
        "next-nightly",
        help="print tag= and previous= lines for GITHUB_OUTPUT, or nothing "
        "when tonight gets no nightly",
    )
    nightly_command.add_argument("commit")
    args = parser.parse_args(argv)

    tags = git_tags()
    today = datetime.now(timezone.utc).date()
    # The ::error:: and ::notice:: prefixes make GitHub Actions show annotations.
    try:
        if args.command == "info":
            version, status = pcm_version(args.tag)
            if status == "stable":
                check_release(version, published_nightlies())
            lines = [f"version={version}", f"status={status}"]
        elif args.command == "next-release":
            lines = [next_release(args.nightly, tags, published_nightlies(), today)]
        else:
            newest = newest_nightly(tags)
            newest_commit = git_tag_commit(newest) if newest else None
            tag = next_nightly(
                args.commit,
                tags,
                newest_commit,
                newest_commit is None or git_descends(args.commit, newest_commit),
                git_has_file(args.commit, TOOLING),
                today,
            )
            lines = [f"tag={tag}", f"previous={newest or ''}"]
    except ReleaseError as error:
        sys.stderr.write(f"::error::{error}\n")
        return 1
    except NoNightly as reason:
        sys.stderr.write(f"::notice::{reason}\n")
        return 0
    sys.stdout.write("".join(f"{line}\n" for line in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
