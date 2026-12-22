"""Nightly and release version numbers keep each KiCad user on the track they chose."""

from datetime import date, datetime, timedelta
import io
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from scripts import release_versions as rv


def test_nightly_tag_becomes_a_development_version():
    """A nightly is published as YYYY.MMDD with status development."""
    assert rv.pcm_version("nightly-2026-12-16") == ("2026.1216", "development")
    assert rv.pcm_version("nightly-2027-01-05") == ("2027.0105", "development")


def test_release_tag_is_its_own_stable_version():
    """A three-part release tag that KiCad accepts is published as stable."""
    assert rv.pcm_version("2026.12.11") == ("2026.12.11", "stable")
    assert rv.pcm_version("2021.12.1") == ("2021.12.1", "stable")


@pytest.mark.parametrize(
    "tag",
    [
        "v1.0",
        "2026.12.16.99",  # four parts
        "992026.12.16",  # six-digit major
        "2026.1214",  # a nightly's version: publishing it stable moves its users
        "2026",
        "nightly-2026-13-01",  # no such month
        "nightly-2026-02-30",  # no such day
        "nightly-2026-1-1",
        "nightly-2026-12-16-2",
        "\uff12\uff10\uff12\uff16.\uff11\uff12.\uff11\uff11",  # full-width digits
        "nightly-\uff12\uff10\uff12\uff16-\uff11\uff12-\uff11\uff16",
    ],
)
def test_tags_kicad_would_reject_are_refused(tag):
    """Refused: tags KiCad's schema rejects, false dates, and nightly-shaped versions."""
    with pytest.raises(rv.ReleaseError):
        rv.pcm_version(tag)


def test_version_key_matches_kicads_parse():
    """Parts are decimal numbers (leading zeros ignored), missing parts are 0."""
    assert rv.version_key("2026.0105") == (2026, 105, 0)
    assert rv.version_key("2026.12.09") == (2026, 12, 9)
    assert rv.version_key("2026") == (2026, 0, 0)


def test_a_kicad_maximum_fills_missing_parts_with_999():
    """KiCad reads a maximum of 10.0 as 10.0.999, so it includes 10.0.1."""
    assert rv.version_key("10.0", 999) == (10, 0, 999)
    assert rv.version_key("10.0.0", 999) == (10, 0, 0)


def test_every_nightly_sorts_above_every_release_of_its_year():
    """No YYYY.MM.NN release of a year can outrank a nightly of the same year."""
    year = 2026
    nightlies = [date(year, 1, 1) + timedelta(days=n) for n in range(365)]
    top_release = rv.version_key(f"{year}.12.99")
    lowest_nightly = min(
        rv.version_key(rv.pcm_version(f"nightly-{day:%Y-%m-%d}")[0])
        for day in nightlies
    )
    assert lowest_nightly > top_release


def test_a_new_year_release_outranks_last_years_nightlies():
    """The year boundary is the one case the release check exists for."""
    december = rv.version_key(rv.pcm_version("nightly-2026-12-31")[0])
    assert rv.version_key("2027.01.01") > december


_KICAD = rv.KicadRange("7.0", "10.0")


def _published(*versions, kicad=_KICAD):
    """Nightlies as the plugin manager lists them, all for the same KiCad versions."""
    return [(version, kicad) for version in versions]


_DECEMBER = _published("2026.1214", "2026.1216")


def test_kicad_range_covers_only_what_it_holds_in_full():
    """A range covers another only if it installs on every KiCad version the other does."""
    assert _KICAD.covers(_KICAD)
    assert _KICAD.covers(rv.KicadRange("8.0", "9.0"))
    assert not rv.KicadRange("8.0", "10.0").covers(_KICAD)
    assert not rv.KicadRange("7.0", "9.0").covers(_KICAD)
    assert rv.KicadRange("7.0", None).covers(_KICAD)
    assert not _KICAD.covers(rv.KicadRange("7.0", None))
    # A maximum of 10.0.0 stops short of KiCad 10.0.1, which a maximum of 10.0 includes.
    assert not rv.KicadRange("7.0", "10.0.0").covers(_KICAD)
    assert _KICAD.covers(rv.KicadRange("7.0", "10.0.5"))


def test_kicad_range_reads_the_unfilled_template():
    """The template's placeholders make it invalid JSON, so the range is read as text."""
    template = (
        '{"versions": [{"version": "VERSION_HERE", "kicad_version_max": "10.0",\n'
        '  "kicad_version": "7.0", "download_size": DOWNLOAD_SIZE_HERE}]}'
    )
    assert rv.kicad_range(template) == _KICAD
    assert rv.kicad_range('"kicad_version": "8.0"') == rv.KicadRange("8.0", None)
    with pytest.raises(rv.ReleaseError, match="names no kicad_version"):
        rv.kicad_range('"kicad_version_max": "10.0"')


def test_kicad_range_reads_the_real_template():
    """The repository's own template yields the range it declares."""
    text = (Path(__file__).parents[1] / rv.TEMPLATE).read_text(encoding="utf-8")
    kicad = rv.kicad_range(text)
    assert f'"kicad_version": "{kicad.minimum}"' in text
    assert f'"kicad_version_max": "{kicad.maximum}"' in text


def test_check_release_allows_a_release_below_the_newest_nightly():
    """A release in the same year as the newest published nightly is allowed."""
    rv.check_release("2026.12.11", _KICAD, _DECEMBER)


def test_check_release_refuses_a_release_above_the_newest_nightly():
    """In January, before a nightly of the year is published, a release would move nightly users."""
    with pytest.raises(rv.ReleaseError, match="above 2026.1216, the newest nightly"):
        rv.check_release("2027.01.01", _KICAD, _DECEMBER)


def test_check_release_allows_any_release_before_the_first_nightly():
    """With no nightly published there is nobody on the development track."""
    rv.check_release("2027.01.01", _KICAD, [])


def test_check_release_needs_a_newer_nightly_for_every_kicad_version_it_supports():
    """A January nightly that drops KiCad 7 leaves KiCad 7's nightly users unprotected."""
    nightlies = _published("2026.1231") + _published(
        "2027.0105", kicad=rv.KicadRange("8.0", "10.0")
    )
    with pytest.raises(
        rv.ReleaseError,
        match="above 2026.1231, the newest nightly in the plugin manager for "
        "KiCad 7.0 to 10.0",
    ):
        rv.check_release("2027.01.01", _KICAD, nightlies)
    rv.check_release("2027.01.01", rv.KicadRange("8.0", "10.0"), nightlies)


def test_check_release_refuses_when_no_nightly_installs_on_all_its_kicad_versions():
    """The refusal says so when no published nightly covers the release's range."""
    nightlies = _published("2027.0105", kicad=rv.KicadRange("8.0", "10.0"))
    with pytest.raises(rv.ReleaseError, match="none installs on all of KiCad 7.0"):
        rv.check_release("2027.01.01", _KICAD, nightlies)


def _next_release(
    nightly,
    tags,
    published=_DECEMBER,
    today=date(2026, 12, 18),
    descends=lambda tag, ancestor: True,
):
    """Release a nightly whose commit follows every release, for KiCad 7 to 10."""
    return rv.next_release(
        nightly, tags, published, today, descends, lambda tag: _KICAD
    )


def test_next_release_numbers_on_from_this_months_releases():
    """The next number follows this month's highest, ignoring other months and nightlies."""
    tags = [
        "2026.11.07",
        "2026.12.09",
        "2026.12.10",
        "2026.12.1",
        "nightly-2026-12-14",
        "nightly-2026-12-16",
    ]
    assert _next_release("nightly-2026-12-14", tags) == "2026.12.11"


@pytest.mark.parametrize(
    ("release", "expected"),
    [("2026.12.1", "2026.12.02"), ("2026.12.100", "2026.12.101")],
)
def test_next_release_numbers_as_kicad_reads_them(release, expected):
    """2026.12.1 is 2026.12.01 to KiCad, so the next release must be 02, not 01 again."""
    tags = [release, "nightly-2026-12-14", "nightly-2026-12-16"]
    assert _next_release("nightly-2026-12-14", tags) == expected


def test_next_release_starts_a_month_at_01():
    """A month with no release yet starts at 01."""
    tags = ["2026.11.07", "nightly-2026-12-14", "nightly-2026-12-16"]
    assert _next_release("nightly-2026-12-14", tags) == "2026.12.01"


def test_next_release_refuses_the_newest_nightly():
    """Users who keep up with nightlies must already have something newer."""
    tags = ["nightly-2026-12-14", "nightly-2026-12-16"]
    with pytest.raises(
        rv.ReleaseError, match="No nightly newer than nightly-2026-12-16"
    ):
        _next_release("nightly-2026-12-16", tags)


def test_next_release_refuses_a_tag_that_sorts_below_the_newest_release():
    """A mistyped hand release such as 2027.01.01 in December would hide December's releases."""
    tags = ["2027.01.01", "nightly-2026-12-14", "nightly-2026-12-16"]
    with pytest.raises(rv.ReleaseError, match="2026.12.01 would sort below 2027.01.01"):
        _next_release("nightly-2026-12-14", tags)


def test_next_release_needs_a_newer_nightly_in_the_plugin_manager():
    """A newer tag whose build never reached the plugin manager gave nightly users nothing."""
    tags = ["nightly-2026-12-14", "nightly-2026-12-15", "nightly-2026-12-16"]
    published = _published("2026.1214")  # 15 and 16 failed to publish
    with pytest.raises(
        rv.ReleaseError, match="No nightly newer than nightly-2026-12-15"
    ):
        _next_release("nightly-2026-12-15", tags, published)
    published += _published("2026.1216")
    assert _next_release("nightly-2026-12-15", tags, published) == "2026.12.01"


def test_next_release_needs_the_newer_nightly_for_the_same_kicad_versions():
    """A newer nightly that dropped KiCad 7 gives KiCad 7's nightly users nothing newer."""
    tags = ["nightly-2026-12-14", "nightly-2026-12-16"]
    published = _published("2026.1214") + _published(
        "2026.1216", kicad=rv.KicadRange("8.0", "10.0")
    )
    with pytest.raises(rv.ReleaseError, match="for KiCad 7.0 to 10.0"):
        _next_release("nightly-2026-12-14", tags, published)


def test_next_release_refuses_a_missing_or_malformed_nightly():
    """Only an existing nightly tag can be released."""
    tags = ["nightly-2026-12-14", "nightly-2026-12-16"]
    with pytest.raises(rv.ReleaseError, match="no tag"):
        _next_release("nightly-2026-12-15", tags)
    with pytest.raises(rv.ReleaseError, match="not a nightly tag"):
        _next_release("2026.12.10", tags)


def test_next_release_waits_for_the_years_first_published_nightly():
    """A January release is refused until a January nightly is in the plugin manager.

    A nightly tag whose publication failed does not count: its users never got it.
    """
    tags = ["nightly-2026-12-20", "nightly-2026-12-28", "nightly-2027-01-04"]
    published = _published("2026.1220", "2026.1228")
    january = date(2027, 1, 5)
    with pytest.raises(rv.ReleaseError, match="Wait until a nightly"):
        _next_release("nightly-2026-12-20", tags, published, january)
    published += _published("2027.0104")
    assert _next_release("nightly-2026-12-20", tags, published, january) == "2027.01.01"


def test_next_release_refuses_a_nightly_older_than_the_newest_release():
    """Releasing 12-10 after 12-11 was released would offer stable users older code."""
    tags = [
        "2026.12.01",  # nightly-2026-12-11's commit
        "nightly-2026-12-10",
        "nightly-2026-12-11",
        "nightly-2026-12-14",
        "nightly-2026-12-16",
    ]
    order = {"2026.12.01": 11, "nightly-2026-12-10": 10, "nightly-2026-12-14": 14}

    def descends(tag, ancestor):
        return order[tag] >= order[ancestor]

    with pytest.raises(rv.ReleaseError, match="does not follow 2026.12.01, the newest"):
        _next_release("nightly-2026-12-10", tags, descends=descends)
    assert _next_release("nightly-2026-12-14", tags, descends=descends) == "2026.12.02"


def test_next_release_checks_the_nightlys_own_kicad_versions():
    """The release installs where its nightly does, so that range is what is checked."""
    tags = ["nightly-2026-12-14", "nightly-2026-12-16"]
    asked = []

    def kicad(tag):
        asked.append(tag)
        return _KICAD

    rv.next_release(
        "nightly-2026-12-14",
        tags,
        _DECEMBER,
        date(2026, 12, 18),
        lambda *_: True,
        kicad,
    )
    assert asked == ["nightly-2026-12-14"]


_NIGHTLIES = ["2026.12.10", "nightly-2026-12-14", "nightly-2026-12-15"]


def test_next_nightly_tags_a_new_commit():
    """A commit no nightly has yet gets tonight's tag."""
    assert rv.next_nightly(
        "bbb", _NIGHTLIES, "aaa", True, True, date(2026, 12, 16)
    ) == ("nightly-2026-12-16")


def test_next_nightly_tags_the_first_commit_ever():
    """With no nightly yet, the newest tested commit gets one."""
    assert rv.next_nightly(
        "aaa", ["2026.12.10"], None, True, True, date(2026, 12, 16)
    ) == ("nightly-2026-12-16")


def test_next_nightly_skips_a_commit_the_newest_nightly_has():
    """No new commit on main, no new nightly."""
    with pytest.raises(rv.NoNightly, match="nightly-2026-12-15 already has aaa"):
        rv.next_nightly("aaa", _NIGHTLIES, "aaa", True, True, date(2026, 12, 16))


def test_next_nightly_tags_an_unchanged_commit_in_a_new_year():
    """Releases wait for the year's first nightly, so it comes even if main has not moved."""
    tags = ["nightly-2026-12-30", "nightly-2026-12-31"]
    tag = rv.next_nightly("aaa", tags, "aaa", True, True, date(2027, 1, 1))
    assert tag == "nightly-2027-01-01"
    tags.append(tag)
    published = _published("2026.1231", "2027.0101")
    assert _next_release("nightly-2026-12-31", tags, published, date(2027, 1, 2)) == (
        "2027.01.01"
    )


def test_next_nightly_makes_one_a_night():
    """A second run on the same day makes nothing, even for a newer commit."""
    tags = [*_NIGHTLIES, "nightly-2026-12-16"]
    with pytest.raises(rv.NoNightly, match="exists already"):
        rv.next_nightly("ccc", tags, "bbb", True, True, date(2026, 12, 16))


def test_next_nightly_skips_a_commit_from_before_nightly_builds():
    """A commit without this module cannot be packaged, so it gets no tag."""
    with pytest.raises(rv.NoNightly, match="predates nightly builds"):
        rv.next_nightly("bbb", _NIGHTLIES, "aaa", True, False, date(2026, 12, 16))


def test_next_nightly_skips_an_older_commit():
    """A commit before the newest nightly's would publish older code as newer."""
    with pytest.raises(rv.NoNightly, match="does not follow nightly-2026-12-15"):
        rv.next_nightly("old", _NIGHTLIES, "aaa", False, True, date(2026, 12, 16))


def test_published_versions_reads_this_plugins_entries(monkeypatch):
    """Only this plugin's entries are read, and only its development ones are nightlies."""
    feed = {
        "packages": [
            {
                "identifier": "other.plugin",
                "versions": [
                    {
                        "version": "2027.0101",
                        "status": "development",
                        "kicad_version": "7.0",
                    }
                ],
            },
            {
                "identifier": rv.PACKAGE,
                "versions": [
                    {
                        "version": "2026.12.10",
                        "status": "stable",
                        "kicad_version": "7.0",
                    },
                    {
                        "version": "2026.1215",
                        "status": "development",
                        "kicad_version": "7.0",
                        "kicad_version_max": "10.0",
                    },
                    {
                        "version": "2026.1216",
                        "status": "development",
                        "kicad_version": "8.0",
                    },
                ],
            },
        ]
    }
    monkeypatch.setattr(
        rv.urllib.request,
        "urlopen",
        lambda url, timeout: io.BytesIO(json.dumps(feed).encode()),
    )
    entries = rv.published_versions()
    assert [entry["version"] for entry in entries] == [
        "2026.12.10",
        "2026.1215",
        "2026.1216",
    ]
    assert rv.nightlies_in(entries) == [
        ("2026.1215", _KICAD),
        ("2026.1216", rv.KicadRange("8.0", None)),
    ]


def test_published_versions_reports_an_unreadable_feed(monkeypatch):
    """No feed, no release: the check cannot be skipped."""

    def refuse(url, timeout):
        raise OSError("network down")

    monkeypatch.setattr(rv.urllib.request, "urlopen", refuse)
    with pytest.raises(rv.ReleaseError, match="Cannot read"):
        rv.published_versions()


def test_git_lookups_read_a_real_repository(tmp_path, monkeypatch):
    """The tag's commit and the file check read what git has, not the work tree."""
    if shutil.which("git") is None:
        pytest.skip("needs git")
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "before")
    before = git("rev-parse", "HEAD")
    Path("scripts").mkdir()
    Path(rv.TOOLING).write_text("", encoding="utf-8")
    Path("PCM").mkdir()
    Path(rv.TEMPLATE).write_text(
        '{"kicad_version_max": "10.0", "kicad_version": "7.0"}', encoding="utf-8"
    )
    git("add", rv.TOOLING, rv.TEMPLATE)
    git("commit", "-q", "-m", "after")
    after = git("rev-parse", "HEAD")
    git("tag", "-a", "-m", "annotated", "nightly-2026-12-15", before)
    git("tag", "nightly-2026-12-16", after)
    # Changes since the tag are not the tag's.
    Path(rv.TEMPLATE).write_text('{"kicad_version": "9.0"}', encoding="utf-8")

    assert rv.git_tags() == ["nightly-2026-12-15", "nightly-2026-12-16"]
    assert rv.git_kicad_range("nightly-2026-12-16") == _KICAD
    with pytest.raises(rv.ReleaseError, match="nightly-2026-12-15 has no"):
        rv.git_kicad_range("nightly-2026-12-15")
    assert rv.git_descends(
        "refs/tags/nightly-2026-12-16", "refs/tags/nightly-2026-12-15"
    )
    assert not rv.git_descends(
        "refs/tags/nightly-2026-12-15", "refs/tags/nightly-2026-12-16"
    )
    assert rv.git_tag_commit("nightly-2026-12-15") == before
    assert rv.git_has_file(after, rv.TOOLING)
    assert not rv.git_has_file(before, rv.TOOLING)
    assert rv.git_descends(after, before)
    assert rv.git_descends(before, before)
    assert not rv.git_descends(before, after)


def test_main_prints_the_nightly_tag_and_the_previous_one(monkeypatch, capsys):
    """next-nightly prints lines for GITHUB_OUTPUT, naming the previous nightly."""
    monkeypatch.setattr(rv, "git_tags", lambda: list(_NIGHTLIES))
    monkeypatch.setattr(rv, "git_tag_commit", lambda tag: "aaa")
    monkeypatch.setattr(rv, "git_has_file", lambda commit, path: True)
    monkeypatch.setattr(rv, "git_descends", lambda commit, ancestor: True)
    assert rv.main(["next-nightly", "bbb"]) == 0
    tag, previous = capsys.readouterr().out.splitlines()
    assert tag.startswith("tag=nightly-")
    assert previous == "previous=nightly-2026-12-15"


def test_main_reports_no_nightly_as_a_notice(monkeypatch, capsys):
    """Nothing new to build is not a failure: exit 0, print nothing, leave a notice."""
    monkeypatch.setattr(rv, "git_tags", lambda: list(_NIGHTLIES))
    monkeypatch.setattr(rv, "git_has_file", lambda commit, path: False)
    monkeypatch.setattr(rv, "git_tag_commit", lambda tag: "aaa")
    assert rv.main(["next-nightly", "bbb"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("::notice::bbb predates nightly builds")


def _feed(*versions, status="development"):
    """Feed entries for this plugin, all for KiCad 7 to 10."""
    return [
        {
            "version": version,
            "status": status,
            "kicad_version": "7.0",
            "kicad_version_max": "10.0",
        }
        for version in versions
    ]


def test_main_prints_output_lines(monkeypatch, capsys):
    """The info command prints lines for GITHUB_OUTPUT."""
    monkeypatch.setattr(rv, "git_tags", lambda: ["nightly-2026-12-16"])
    monkeypatch.setattr(rv, "published_versions", lambda: _feed("2026.1215"))
    assert rv.main(["info", "nightly-2026-12-16"]) == 0
    assert capsys.readouterr().out == "version=2026.1216\nstatus=development\n"


def test_main_refuses_to_package_a_listed_version_again(monkeypatch, capsys):
    """A second zip would replace the listed one under its checksum."""
    monkeypatch.setattr(rv, "git_tags", lambda: ["nightly-2026-12-16"])
    monkeypatch.setattr(rv, "published_versions", lambda: _feed("2026.1216"))
    assert rv.main(["info", "nightly-2026-12-16"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("::error::2026.1216 is in the plugin manager")


def _keep_list_feed(tmp_path, *packages):
    """Write a feed file with these packages; return its path."""
    path = tmp_path / "packages.json"
    path.write_text(json.dumps({"packages": list(packages)}), encoding="utf-8")
    return str(path)


def test_keep_list_reads_the_unfilled_template():
    """The template is not JSON until the archive script fills in its numbers."""
    template = (
        '{"keep_on_update": ["plugins/[^/]+/a\\\\.json$", "b"],'
        ' "versions": [{"version": "VERSION_HERE", "download_size": SIZE_HERE}]}'
    )
    assert rv.keep_list(template) == [r"plugins/[^/]+/a\.json$", "b"]
    with pytest.raises(rv.ReleaseError, match="has no keep_on_update"):
        rv.keep_list('{"versions": []}')


def test_check_keep_list_accepts_the_template_list(tmp_path, capsys):
    """The feed's list matches in any order; another plugin's list is not read."""
    wanted = rv.keep_list(Path(rv.TEMPLATE).read_text(encoding="utf-8"))
    feed = _keep_list_feed(
        tmp_path,
        {"identifier": "other.plugin", "keep_on_update": ["x"]},
        {"identifier": rv.PACKAGE, "keep_on_update": wanted[::-1]},
    )
    assert rv.main(["check-keep-list", feed]) == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("listed", [None, [], ["plugins/[^/]+/jlcpcb/"], ["x"]])
def test_check_keep_list_refuses_a_different_feed(tmp_path, capsys, listed):
    """A feed without the whole list lets an update delete the user's files."""
    package = {"identifier": rv.PACKAGE}
    if listed is not None:
        package["keep_on_update"] = listed
    assert rv.main(["check-keep-list", _keep_list_feed(tmp_path, package)]) == 1
    error = capsys.readouterr().err
    assert error.startswith("::error::")
    assert "KEEP_ON_UPDATE" in error


def test_check_keep_list_needs_the_plugin_in_a_readable_feed(tmp_path, capsys):
    """An empty or unreadable feed fails the check rather than passing it."""
    assert rv.main(["check-keep-list", _keep_list_feed(tmp_path)]) == 1
    assert rv.PACKAGE in capsys.readouterr().err
    (tmp_path / "packages.json").write_text("not json", encoding="utf-8")
    assert rv.main(["check-keep-list", str(tmp_path / "packages.json")]) == 1
    assert "Cannot read" in capsys.readouterr().err
    assert rv.main(["check-keep-list", str(tmp_path / "missing.json")]) == 1
    assert "::error::Cannot read" in capsys.readouterr().err


def test_nightly_workflow_checks_the_keep_list_after_publishing():
    """The check follows the rebuild that writes the list, and runs without one too."""
    job = (
        Path(".github/workflows/nightly.yml")
        .read_text(encoding="utf-8")
        .split("\n  keep-list:\n", 1)[1]
    )
    assert "    needs: publish\n" in job
    assert "!cancelled()" in job
    assert "scripts.release_versions check-keep-list" in job
    # Forks publish no feed, and the job must read the one users get.
    assert "github.repository == 'Bouni/kicad-jlcpcb-tools'" in job
    owner, repository, _branch, file = rv.FEED.split("/")[-4:]
    assert f"gh api repos/{owner}/{repository}/contents/{file} " in job


def test_check_unlisted_compares_versions_as_kicad_does():
    """2026.12.010 is 2026.12.10 to KiCad, so its users would not be offered it."""
    with pytest.raises(rv.ReleaseError, match="KiCad reads 2026.12.010 as 2026.12.10"):
        rv.check_unlisted("2026.12.010", _feed("2026.12.10", status="stable"))
    rv.check_unlisted("2026.12.11", _feed("2026.12.10", status="stable"))


def test_main_checks_a_release_against_the_published_nightlies(monkeypatch, capsys):
    """A release is checked against the feed, not against tags."""
    monkeypatch.setattr(rv, "git_tags", lambda: ["nightly-2027-01-01"])
    monkeypatch.setattr(rv, "git_kicad_range", lambda tag: _KICAD)
    monkeypatch.setattr(rv, "published_versions", lambda: _feed("2026.1231"))
    assert rv.main(["info", "2027.01.01"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(
        "::error::Release 2027.01.01 would sort above 2026.1231"
    )


class _December18:
    """A clock that reads 2026-12-18."""

    @staticmethod
    def now(tz):
        return datetime(2026, 12, 18, tzinfo=tz)


def test_main_releases_a_nightly_that_follows_the_newest_release(monkeypatch, capsys):
    """next-release compares the tags' commits and prints the new tag."""
    asked = []

    def descends(commit, ancestor):
        asked.append((commit, ancestor))
        return True

    monkeypatch.setattr(
        rv,
        "git_tags",
        lambda: ["2026.12.01", "nightly-2026-12-14", "nightly-2026-12-16"],
    )
    monkeypatch.setattr(rv, "git_descends", descends)
    monkeypatch.setattr(rv, "git_kicad_range", lambda tag: _KICAD)
    monkeypatch.setattr(
        rv, "published_versions", lambda: _feed("2026.1214", "2026.1216")
    )
    monkeypatch.setattr(rv, "datetime", _December18)
    assert rv.main(["next-release", "nightly-2026-12-14"]) == 0
    assert capsys.readouterr().out == "2026.12.02\n"
    assert asked == [("refs/tags/nightly-2026-12-14", "refs/tags/2026.12.01")]
