"""Version numbers for nightly builds and releases in KiCad's Plugin and Content Manager.

Run from the repository root, in a checkout with its tags:

    python3 -m scripts.release_versions info TAG
    python3 -m scripts.release_versions next-release NIGHTLY_TAG
    python3 -m scripts.release_versions next-nightly COMMIT
    python3 -m scripts.release_versions check-keep-list FEED_FILE

A nightly build is tagged ``nightly-YYYY-MM-DD`` and published as version
``YYYY.MMDD`` with status "development". A release is tagged with its own
three-part version, normally ``YYYY.MM.NN``, and published as "stable"; two-part
versions are left to nightlies. KiCad offers an update only when it is newer
and at least as stable as the installed version, so stable users never see
nightlies, and a nightly user is offered a release only if it sorts above
every nightly their KiCad can install. Within a year ``YYYY.MMDD`` always does
(any month and day is at least 101, any month at most 12). Across a new year it
does not, so a release must wait until that year's first nightly for its KiCad
versions is in the plugin manager: ``info`` and ``next-release`` refuse it until
then, and ``next-nightly`` makes one on a year's first night even when main has
not changed.

``check-keep-list`` compares the files an update must not delete, as the feed and
the metadata template name them. KiCad reads the template's list, out of the zip,
only for "Install from File"; for an update from the repository it reads the feed's.
"""

import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable, NamedTuple, Optional
import urllib.request

# ASCII digits only: Python's \d also matches other scripts' digits, which
# KiCad's schema and bouni-kicad-repository refuse.
NIGHTLY_TAG = re.compile(r"nightly-([0-9]{4})-([0-9]{2})-([0-9]{2})")
# A release version as KiCad's schema accepts it, with all three parts.
RELEASE_VERSION = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}")
# kicad-pcm.yml packages a tag with the tag's own copy of this module.
TOOLING = "scripts/release_versions.py"
# Declares the KiCad versions a commit's build installs on.
TEMPLATE = "PCM/metadata.template.json"
# The plugin manager's view of what is published.
FEED = (
    "https://raw.githubusercontent.com/Bouni/bouni-kicad-repository/main/packages.json"
)
PACKAGE = "com.github.bouni.kicad-jlcpcb-tools"


class ReleaseError(Exception):
    """A tag that cannot be published, with the reason to show."""


class NoNightly(Exception):
    """Tonight gets no nightly build, with the reason to show."""


def version_key(version: str, missing: int = 0) -> tuple[int, int, int]:
    """Sort key KiCad uses: each part as a number, a missing part as ``missing``.

    That is 0 for a package version and for the minimum of a KiCad range, and
    999 for the maximum: a maximum of 10.0 includes KiCad 10.0.1.
    """
    parts = [int(part) for part in version.split(".")] + [missing, missing]
    return parts[0], parts[1], parts[2]


class KicadRange(NamedTuple):
    """The KiCad versions a build installs on; no maximum means no limit."""

    minimum: str
    maximum: Optional[str]

    def covers(self, other: "KicadRange") -> bool:
        """Say whether this range holds every KiCad version ``other`` does."""
        if version_key(self.minimum) > version_key(other.minimum):
            return False
        if self.maximum is None:
            return True
        return other.maximum is not None and version_key(
            self.maximum, 999
        ) >= version_key(other.maximum, 999)

    def __str__(self) -> str:
        """Name the range as a sentence would."""
        return f"KiCad {self.minimum} to {self.maximum or 'any newer'}"


def kicad_range(template: str) -> KicadRange:
    """Read the KiCad versions from the PCM metadata template's text.

    The template is not JSON until the archive script fills it in.
    """

    def field(name: str) -> str:
        match = re.search(rf'"{name}"\s*:\s*"([^"]*)"', template)
        return match.group(1) if match else ""

    minimum = field("kicad_version")
    if not minimum:
        raise ReleaseError(f"{TEMPLATE} names no kicad_version")
    return KicadRange(minimum, field("kicad_version_max") or None)


def keep_list(template: str) -> list[str]:
    """Read the files an update must not delete from the PCM metadata template's text.

    The template is JSON except for the numbers the archive script fills in.
    """
    metadata = json.loads(re.sub(r":\s*[A-Z0-9_]+_HERE\b", ": 0", template))
    if not metadata.get("keep_on_update"):
        raise ReleaseError(f"{TEMPLATE} has no keep_on_update")
    return metadata["keep_on_update"]


def check_keep_list(wanted: list[str], feed: dict) -> None:
    """Refuse a feed that names other files to keep than the template does.

    An update from the repository deletes every file in the plugin's folder that
    the feed's list does not match, the user's settings and databases included.
    """
    packages = [p for p in feed["packages"] if p["identifier"] == PACKAGE]
    if not packages:
        raise ReleaseError(f"The plugin manager's feed does not list {PACKAGE}")
    listed = packages[0].get("keep_on_update", [])
    if sorted(listed) != sorted(wanted):
        raise ReleaseError(
            f"The plugin manager's feed keeps {listed} on an update, but {TEMPLATE} "
            f"keeps {wanted}. Set KEEP_ON_UPDATE in bouni-kicad-repository's "
            "generate.py to the template's list; the next rebuild there publishes it."
        )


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


def newest_release(tags: list[str]) -> Optional[str]:
    """Return the release tag KiCad sorts highest, or None when there is none."""
    releases = [tag for tag in tags if RELEASE_VERSION.fullmatch(tag)]
    return max(releases, key=version_key) if releases else None


def newest_covering(
    kicad: KicadRange, nightlies: list[tuple[str, KicadRange]]
) -> Optional[str]:
    """Return the newest nightly that installs on every KiCad version in ``kicad``."""
    covering = [nightly for nightly, range_ in nightlies if range_.covers(kicad)]
    return max(covering, key=version_key) if covering else None


def check_release(
    version: str, kicad: KicadRange, nightlies: list[tuple[str, KicadRange]]
) -> None:
    """Refuse a release that would sort above every nightly its users can have.

    ``kicad`` is the release's KiCad versions, and ``nightlies`` are the
    development versions in the plugin manager with theirs. A nightly user is
    offered the newest version their KiCad can install, of any status, and
    installing a release puts them on the stable track for good. So a newer
    nightly must install on every KiCad version the release does. With no
    nightly published there is nobody to protect.
    """
    if not nightlies:
        return
    newest = newest_covering(kicad, nightlies)
    if newest is not None and version_key(newest) > version_key(version):
        return
    above = (
        f"{newest}, the newest nightly in the plugin manager for {kicad}"
        if newest
        else f"every nightly in the plugin manager, and none installs on all of {kicad}"
    )
    raise ReleaseError(
        f"Release {version} would sort above {above}, so nightly users would be "
        "moved to it. Wait until a nightly from this year for those KiCad "
        "versions is published, then run this again, or release a newer nightly."
    )


def next_release(
    nightly: str,
    tags: list[str],
    nightlies: list[tuple[str, KicadRange]],
    today: date,
    descends: Callable[[str, str], bool],
    kicad: Callable[[str], KicadRange],
) -> str:
    """Return the tag for releasing a nightly: the next YYYY.MM.NN for today's month.

    The nightly must exist, and a newer one for the same KiCad versions must
    be in the plugin manager, so that users who keep up with nightlies already
    have a newer build than the one released: a newer tag whose publication
    failed does not count. It must be or follow the newest release, or stable
    users would be offered
    older code. ``nightlies`` are the development versions in the plugin
    manager with their KiCad versions, ``descends(tag, ancestor)`` says whether
    one tag's commit is or follows another's, and ``kicad(tag)`` gives the
    KiCad versions a tag's build installs on.
    """
    if not NIGHTLY_TAG.fullmatch(nightly):
        raise ReleaseError(f"{nightly!r} is not a nightly tag (nightly-YYYY-MM-DD)")
    if nightly not in tags:
        raise ReleaseError(f"There is no tag {nightly}")
    range_ = kicad(nightly)
    newer = newest_covering(range_, nightlies)
    if newer is None or version_key(newer) <= version_key(pcm_version(nightly)[0]):
        raise ReleaseError(
            f"No nightly newer than {nightly} is in the plugin manager for {range_}, "
            "so nightly users have nothing newer than the release. Release an "
            "older nightly, or wait until a newer one is published."
        )
    release = newest_release(tags)
    if release is not None and not descends(nightly, release):
        raise ReleaseError(
            f"{nightly} does not follow {release}, the newest release, so stable "
            "users would be offered older code. Release a newer nightly."
        )
    # Numbered as KiCad reads them, so 2026.12.1 and 2026.12.01 are one number.
    numbers = [
        version_key(tag)[2]
        for tag in tags
        if RELEASE_VERSION.fullmatch(tag)
        and version_key(tag)[:2] == (today.year, today.month)
    ]
    tag = f"{today.year:04d}.{today.month:02d}.{max(numbers, default=0) + 1:02d}"
    if release is not None and version_key(tag) <= version_key(release):
        raise ReleaseError(
            f"{tag} would sort below {release}, the newest release, so stable users "
            f"would not be offered it. Check that {release} is the version it "
            "should be."
        )
    check_release(tag, range_, nightlies)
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


def published_versions() -> list[dict]:
    """Return this plugin's entries in the plugin manager's feed now."""
    try:
        with urllib.request.urlopen(FEED, timeout=30) as response:
            feed = json.load(response)
    except (OSError, ValueError) as error:
        raise ReleaseError(f"Cannot read {FEED}: {error}") from error
    return [
        version
        for package in feed["packages"]
        if package["identifier"] == PACKAGE
        for version in package["versions"]
    ]


def nightlies_in(entries: list[dict]) -> list[tuple[str, KicadRange]]:
    """Return the development versions among feed entries, with their KiCad versions."""
    return [
        (
            entry["version"],
            KicadRange(entry["kicad_version"], entry.get("kicad_version_max") or None),
        )
        for entry in entries
        if entry["status"] == "development"
    ]


def check_unlisted(version: str, entries: list[dict]) -> None:
    """Refuse to package a version the plugin manager lists already.

    A listed version needs nothing more, so a run for one is a mistake to show.
    (kicad-pcm.yml reuses the zip on the release and never replaces it, so the
    listed checksum stays right either way.)
    """
    if any(entry["version"] == version for entry in entries):
        raise ReleaseError(
            f"{version} is in the plugin manager already, so there is nothing to "
            "publish."
        )
    # KiCad compares versions by number, so 2026.12.010 is 2026.12.10 to it,
    # and users who have that would never be offered this build.
    for entry in entries:
        if version_key(entry["version"]) == version_key(version):
            raise ReleaseError(
                f"KiCad reads {version} as {entry['version']}, which the plugin "
                "manager lists already. Publish this build under a new version."
            )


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


def git_kicad_range(tag: str) -> KicadRange:
    """Return the KiCad versions a tag's build installs on."""
    result = subprocess.run(
        ["git", "show", f"refs/tags/{tag}:{TEMPLATE}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ReleaseError(f"{tag} has no {TEMPLATE}")
    return kicad_range(result.stdout)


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
    keep_command = commands.add_parser(
        "check-keep-list",
        help="fail when a copy of the feed keeps other files on an update than "
        "the metadata template",
    )
    keep_command.add_argument("feed")
    args = parser.parse_args(argv)

    if args.command == "check-keep-list":
        try:
            template = Path(TEMPLATE).read_text(encoding="utf-8")
            try:
                feed = json.loads(Path(args.feed).read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise ReleaseError(f"Cannot read {args.feed}: {error}") from error
            check_keep_list(keep_list(template), feed)
        except ReleaseError as error:
            sys.stderr.write(f"::error::{error}\n")
            return 1
        return 0

    tags = git_tags()
    today = datetime.now(timezone.utc).date()
    # The ::error:: and ::notice:: prefixes make GitHub Actions show annotations.
    try:
        if args.command == "info":
            version, status = pcm_version(args.tag)
            entries = published_versions()
            check_unlisted(version, entries)
            if status == "stable":
                check_release(version, git_kicad_range(args.tag), nightlies_in(entries))
            lines = [f"version={version}", f"status={status}"]
        elif args.command == "next-release":
            lines = [
                next_release(
                    args.nightly,
                    tags,
                    nightlies_in(published_versions()),
                    today,
                    lambda tag, ancestor: git_descends(
                        f"refs/tags/{tag}", f"refs/tags/{ancestor}"
                    ),
                    git_kicad_range,
                )
            ]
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
