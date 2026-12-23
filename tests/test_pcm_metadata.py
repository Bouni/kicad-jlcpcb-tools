"""Keep the supported KiCad range consistent in both PCM metadata forms."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from zipfile import ZipFile

import pytest

from core.settings_defaults import DEFAULTS_FILENAME, SETTINGS_FILENAME
from dblib import LIBRARY_CONFIGS

_ROOT = Path(__file__).resolve().parent.parent
_PCM = _ROOT / "PCM"
_WORKFLOW = _ROOT / ".github" / "workflows" / "kicad-pcm.yml"
_RANGE_STEP = "Read the KiCad version range from the archive metadata"
_PRESERVED_FILES = [
    r"plugins/[^/]+/settings\.json$",
    r"plugins/[^/]+/jlcpcb/",
]


def _repository_metadata() -> dict[str, Any]:
    """Supply numeric release values so the repository template is valid JSON."""
    template = (_PCM / "metadata.template.json").read_text(encoding="utf-8")
    for placeholder in ("DOWNLOAD_SIZE_HERE", "INSTALL_SIZE_HERE"):
        template = template.replace(placeholder, "123")
    return json.loads(template)


def _shell() -> str:
    """Find the POSIX shell the archive script and the workflow step run under."""
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("PCM metadata transformation requires a POSIX shell")
    return shell


def _write_archive_metadata(template: str, metadata_path: Path) -> dict[str, Any]:
    """Apply only create_pcm_archive.sh's metadata edits to the template."""
    metadata_path.write_text(template, encoding="utf-8")
    script = (_PCM / "create_pcm_archive.sh").read_text(encoding="utf-8")
    helper_body = script.split("sed_inplace() {\n", 1)[1].split("\n}", 1)[0]
    helper = f"sed_inplace() {{\n{helper_body}\n}}\n"
    edits = script.split('echo "Modify archive metadata.json"\n', 1)[1].split(
        'echo "Zip PCM archive"', 1
    )[0]
    subprocess.run(
        [_shell(), "-eu", "-c", helper + edits],
        env={
            **os.environ,
            "VERSION": "2026.09.15",
            "STATUS": "stable",
            "METADATA_FILE": str(metadata_path),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(metadata_path.read_text(encoding="utf-8"))


def _dispatch_inputs() -> dict[str, str]:
    """Parse the JSON object kicad-pcm.yml hands to the repository rebuild."""
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    match = re.search(r"^\s+inputs: '(\{.*\})'$", workflow, re.MULTILINE)
    assert match, "kicad-pcm.yml has no single-line dispatch inputs object"
    return json.loads(match.group(1))


def _step_script(name: str) -> str:
    """Return the `run: |` block of the kicad-pcm.yml step with this name."""
    lines = _WORKFLOW.read_text(encoding="utf-8").splitlines()
    run = lines.index(f"      - name: {name}") + 1
    assert lines[run].strip() == "run: |"
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body)


def _kept(path: str) -> bool:
    """Say whether KiCad spares a file in the plugin's folder when it updates it.

    It searches for each expression, not anchored, in the file's path below the
    3rd-party folder (deletePackageDirectories in kicad/pcm/pcm_task_manager.cpp).
    That path starts with a slash in some KiCad versions and not in others.
    """
    installed = f"plugins/com_github_bouni_kicad-jlcpcb-tools/{path}"
    keep_list = _repository_metadata()["keep_on_update"]
    kept = {
        any(re.search(expression, form) for expression in keep_list)
        for form in (installed, f"/{installed}")
    }
    assert len(kept) == 1, f"{path} is kept by some KiCad versions only"
    return kept.pop()


def test_repository_metadata_requires_kicad7() -> None:
    """The new release requires KiCad 7."""
    assert _repository_metadata()["versions"][0]["kicad_version"] == "7.0"


def test_template_declares_the_keep_list() -> None:
    """The template's list is what "Install from File" reads, out of the zip.

    An update from the repository reads the list in Bouni's feed instead, which
    the nightly workflow compares with this one (check-keep-list).
    """
    assert _repository_metadata()["keep_on_update"] == _PRESERVED_FILES


@pytest.mark.parametrize(
    "path",
    [
        SETTINGS_FILENAME,
        "jlcpcb/global.db",
        "jlcpcb/corrections.db",
        "jlcpcb/mappings.db",
        *(f"jlcpcb/{config.name}" for config in LIBRARY_CONFIGS.values()),
        "jlcpcb/a-later-folder/file.json",
    ],
)
def test_keep_list_spares_user_files(path: str) -> None:
    """Settings, corrections, preferences and parts databases outlive an update."""
    assert _kept(path)


@pytest.mark.parametrize(
    "path",
    [DEFAULTS_FILENAME, f"{SETTINGS_FILENAME}.damaged", "plugin.py", "lib/x.py"],
)
def test_keep_list_lets_other_files_go(path: str) -> None:
    """The plugin's own files go, and so does a settings file it could not read."""
    assert not _kept(path)


def test_repository_metadata_stops_at_kicad10() -> None:
    """A SWIG release is never offered to KiCad 10.99 nightlies or KiCad 11."""
    assert _repository_metadata()["versions"][0]["kicad_version_max"] == "10.0"


@pytest.mark.parametrize("minimum_version", ["7.0", "8.0"])
def test_archive_metadata_keeps_minimum_without_release_download_fields(
    tmp_path: Path, minimum_version: str
) -> None:
    """Execute only the script's metadata edits, including a future minimum."""
    current_minimum = _repository_metadata()["versions"][0]["kicad_version"]
    template = (_PCM / "metadata.template.json").read_text(encoding="utf-8")
    template = template.replace(
        f'"kicad_version": "{current_minimum}"',
        f'"kicad_version": "{minimum_version}"',
    )
    archive = _write_archive_metadata(template, tmp_path / "metadata.json")

    assert archive["versions"] == [
        {
            "version": "2026.09.15",
            "status": "stable",
            "kicad_version": minimum_version,
            "kicad_version_max": "10.0",
        }
    ]
    assert archive["keep_on_update"] == _PRESERVED_FILES


def test_archive_metadata_without_a_maximum_stays_valid(tmp_path: Path) -> None:
    """A template with no maximum still builds valid metadata that omits it."""
    minimum = _repository_metadata()["versions"][0]["kicad_version"]
    template = (_PCM / "metadata.template.json").read_text(encoding="utf-8")
    without_maximum = "".join(
        line
        for line in template.splitlines(keepends=True)
        if '"kicad_version_max":' not in line
    )
    assert without_maximum != template

    archive = _write_archive_metadata(without_maximum, tmp_path / "metadata.json")

    assert archive["versions"] == [
        {
            "version": "2026.09.15",
            "status": "stable",
            "kicad_version": minimum,
        }
    ]


def test_release_dispatch_passes_the_pcm_version_and_status() -> None:
    """The repository rebuild lists the PCM version, not the tag, with its status."""
    inputs = _dispatch_inputs()

    assert inputs["VERSION"] == "${{env.VERSION}}"
    assert inputs["STATUS"] == "${{env.STATUS}}"


def _source_tree(tmp_path: Path) -> None:
    """Lay out the smallest source tree the archive script packages."""
    required = ("zip", "unzip", "shasum", "sed", "awk", "grep")
    missing = [command for command in required if shutil.which(command) is None]
    if missing:
        pytest.skip(f"PCM build tools unavailable: {', '.join(missing)}")
    script = (_PCM / "create_pcm_archive.sh").read_text(encoding="utf-8")
    files = script.split("for file in ", 1)[1].split(";", 1)[0].split()
    directories = script.split("for dir in ", 1)[1].split(";", 1)[0].split()
    # The smallest source tree the script packages: one file of each kind.
    for name in files:
        if "*" not in name:
            (tmp_path / name).write_text("{}\n", encoding="utf-8")
    (tmp_path / "plugin.py").write_text("", encoding="utf-8")
    for name in directories:
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/example_post_generate_git_checkpoint.sh").write_text(
        "", encoding="utf-8"
    )
    shutil.copytree(
        _PCM, tmp_path / "PCM", ignore=shutil.ignore_patterns("archive", "*.zip")
    )


def _archive(
    tmp_path: Path, version: str = "2026.1216", reuse: bool = False
) -> dict[str, str]:
    """Run the archive script for nightly-2026-12-16; return what it exports."""
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    subprocess.run(
        [
            _shell(),
            "PCM/create_pcm_archive.sh",
            "nightly-2026-12-16",
            version,
            "development",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_ENV": str(github_env),
            "REUSE_ZIP": "true" if reuse else "false",
        },
        check=True,
        capture_output=True,
        text=True,
    )
    return dict(
        line.split("=", 1)
        for line in github_env.read_text(encoding="utf-8").splitlines()
    )


def test_nightly_archive_is_named_by_tag_and_listed_by_pcm_version(
    tmp_path: Path,
) -> None:
    """A nightly's zip and download URL use its tag; KiCad sees YYYY.MMDD, development."""
    _source_tree(tmp_path)
    exported = _archive(tmp_path)

    with ZipFile(tmp_path / "PCM" / "KiCAD-PCM-nightly-2026-12-16.zip") as archive:
        metadata = json.loads(archive.read("metadata.json"))
        version_file = archive.read("plugins/VERSION").decode().strip()
    assert metadata["versions"][0]["version"] == "2026.1216"
    assert metadata["versions"][0]["status"] == "development"
    assert version_file == "nightly-2026-12-16"
    assert exported["VERSION"] == "2026.1216"
    assert exported["STATUS"] == "development"
    # The URL goes into a JSON string, so its slashes come escaped.
    assert json.loads(f'"{exported["DOWNLOAD_URL"]}"') == (
        "https://github.com/Bouni/kicad-jlcpcb-tools/releases/download/"
        "nightly-2026-12-16/KiCAD-PCM-nightly-2026-12-16.zip"
    )


def test_archive_ships_no_file_the_keep_list_spares(tmp_path: Path) -> None:
    """KiCad unpacks the zip over the kept files, so a shipped one replaces the user's."""
    _source_tree(tmp_path)
    _archive(tmp_path)

    with ZipFile(tmp_path / "PCM" / "KiCAD-PCM-nightly-2026-12-16.zip") as archive:
        files = [
            name.split("/", 1)[1]
            for name in archive.namelist()
            if name.startswith("plugins/") and not name.endswith("/")
        ]
    assert DEFAULTS_FILENAME in files
    assert not [name for name in files if _kept(name)]


def test_a_retry_reuses_the_zip_already_on_the_release(tmp_path: Path) -> None:
    """A zip uploaded before the plugin manager lists it keeps its checksum on a retry.

    A rebuild would differ (zip records when each file was checked out), and
    the feed would then name one zip's checksum while the URL served another.
    """
    _source_tree(tmp_path)
    first = _archive(tmp_path)
    zip_file = tmp_path / "PCM" / "KiCAD-PCM-nightly-2026-12-16.zip"
    published = zip_file.read_bytes()
    # A fresh checkout: anything rebuilt now would come out different.
    (tmp_path / "plugin.py").write_text("# checked out again\n", encoding="utf-8")
    shutil.rmtree(tmp_path / "PCM" / "archive")

    retry = _archive(tmp_path, reuse=True)

    assert zip_file.read_bytes() == published
    assert retry == first
    assert retry["DOWNLOAD_SHA256"] == hashlib.sha256(published).hexdigest()
    # The range step reads the published zip's metadata.
    metadata = json.loads(
        (tmp_path / "PCM" / "archive" / "metadata.json").read_text(encoding="utf-8")
    )
    assert metadata["versions"][0]["version"] == "2026.1216"


def test_a_reused_zip_must_carry_this_tags_version(tmp_path: Path) -> None:
    """A zip on the release built as another version is refused, not republished."""
    _source_tree(tmp_path)
    _archive(tmp_path)
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _archive(tmp_path, version="2026.1217", reuse=True)
    assert 'does not have "version": "2026.1217"' in refused.value.stdout


def _step(name: str) -> str:
    """Return the text of the kicad-pcm.yml step with this name."""
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    return workflow.split(f"      - name: {name}\n", 1)[1].split("\n      - name: ", 1)[
        0
    ]


def test_the_release_zip_is_never_replaced() -> None:
    """Runs for one tag take turns and reuse the zip; none replaces it on upload."""
    assert "REUSE_ZIP: ${{ steps.zip.outputs.reused == 'true' }}" in _step(
        "Create archive"
    )
    upload = _step("Upload zip as asset to release")
    assert "if: steps.zip.outputs.reused != 'true'" in upload
    assert "overwrite: false" in upload
    assert "overwrite: true" not in _WORKFLOW.read_text(encoding="utf-8")
    # Runs for one tag take turns, so a retry beside a running call reuses its zip.
    job = _WORKFLOW.read_text(encoding="utf-8").split("  create_archive:\n", 1)[1]
    assert (
        "    concurrency:\n"
        "      group: kicad-pcm-${{ inputs.tag || github.event.release.tag_name }}\n"
        "      cancel-in-progress: false\n"
    ) in job.split("\n    steps:\n", 1)[0]


def test_release_dispatch_passes_the_archive_kicad_range(tmp_path: Path) -> None:
    """The repository rebuild receives the range the archive's metadata declares."""
    inputs = _dispatch_inputs()

    assert inputs["KICAD_VERSION"] == "${{env.KICAD_VERSION}}"
    assert inputs["KICAD_VERSION_MAX"] == "${{env.KICAD_VERSION_MAX}}"

    if shutil.which("jq") is None:
        pytest.skip("reading the range back needs jq, which GitHub's runners provide")
    archive_dir = tmp_path / "PCM" / "archive"
    archive_dir.mkdir(parents=True)
    template = (_PCM / "metadata.template.json").read_text(encoding="utf-8")
    archive = _write_archive_metadata(template, archive_dir / "metadata.json")
    github_env = tmp_path / "github_env"
    subprocess.run(
        [_shell(), "-eu", "-c", _step_script(_RANGE_STEP)],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_ENV": str(github_env)},
        check=True,
        capture_output=True,
        text=True,
    )

    version = archive["versions"][0]
    assert github_env.read_text(encoding="utf-8").splitlines() == [
        f"KICAD_VERSION={version['kicad_version']}",
        f"KICAD_VERSION_MAX={version['kicad_version_max']}",
    ]


# Packages in the repository that the plugin does not import yet, so the
# archive leaves them out until it does.
_NOT_YET_IMPORTED = {"jlcfootprint"}


def test_archive_copies_every_plugin_package() -> None:
    """A package the plugin imports but the archive leaves out breaks a PCM install.

    The plugin's registration swallows ImportError, so a missing package only
    shows as a plugin that never appears in KiCad. A package nothing in the
    plugin imports may stay out, until the plugin first imports it.
    """
    script = (_PCM / "create_pcm_archive.sh").read_text(encoding="utf-8")
    copied = set(script.split("for dir in ", 1)[1].split(";", 1)[0].split())
    packages = {path.parent.name for path in _ROOT.glob("*/__init__.py")}
    sources = [
        *_ROOT.glob("*.py"),
        *(path for name in copied - {"lib"} for path in (_ROOT / name).rglob("*.py")),
    ]
    imports = re.compile(
        rf"^\s*(?:from\s+\.*|import\s+)({'|'.join(sorted(_NOT_YET_IMPORTED))})\b",
        re.MULTILINE,
    )

    assert packages - {"tests", "db_build"} - _NOT_YET_IMPORTED <= copied
    assert "kicad_backend" in copied
    assert not [
        path.relative_to(_ROOT).as_posix()
        for path in sources
        if imports.search(path.read_text(encoding="utf-8"))
    ]
