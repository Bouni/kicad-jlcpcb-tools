"""Regression tests for fabrication hook diagnostics and settings parsing."""

from __future__ import annotations

import locale
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

import generate_hooks


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        (b"building", b"waiting\xc3", ("building", "waiting\ufffd")),
        ("building", "waiting", ("building", "waiting")),
        (None, None, ("", "")),
    ],
)
def test_timeout_preserves_hook_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stdout: bytes | str | None,
    stderr: bytes | str | None,
    expected: tuple[str, str],
) -> None:
    """Keep partial diagnostics even when subprocess returns bytes in text mode."""
    script = tmp_path / "hook"
    script.touch()

    def time_out(command: list[str], *, timeout: int, **_options: object) -> None:
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", time_out)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _setlocale: "utf-8")
    result = generate_hooks.run_hook_script(str(script), 1, {}, str(tmp_path))

    assert not result.succeeded
    assert (result.stdout, result.stderr) == expected
    error = generate_hooks.format_hook_error(result)
    assert "timed out" in error
    _, expected_stderr = expected
    if expected_stderr:
        assert expected_stderr in error


@pytest.mark.parametrize("exit_code", [0, 2], ids=["ok", "nonzero"])
def test_completed_hook_replaces_undecodable_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exit_code: int,
) -> None:
    """Completed hooks decode invalid bytes with replacement instead of crashing."""
    script = tmp_path / "hook.py"
    script.write_text(
        "import sys\n"
        r'sys.stdout.buffer.write(b"ok\x81\r\n")' + "\n"
        r'sys.stderr.buffer.write(b"warn\x8d\r\n")' + "\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8",
    )
    run_process = subprocess.run

    def run_python_hook(
        command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        """Run the fixture through the active Python interpreter on every OS."""
        return run_process([sys.executable, *command], **kwargs)

    monkeypatch.setattr(generate_hooks.subprocess, "run", run_python_hook)
    monkeypatch.setattr(
        locale, "getpreferredencoding", lambda _setlocale=False: "utf-8"
    )

    result = generate_hooks.run_hook_script(str(script), 10, {}, str(tmp_path))

    assert result.succeeded is (exit_code == 0)
    assert result.returncode == exit_code
    assert result.stdout == "ok\ufffd\n"
    assert result.stderr == "warn\ufffd\n"
    if exit_code != 0:
        error = generate_hooks.format_hook_error(result)
        assert f"Hook exited with code {exit_code}." in error
        assert "warn\ufffd" in error


@pytest.mark.parametrize(
    "stderr",
    ["", "   ", "\n", " \r\n\t "],
    ids=["empty", "spaces", "newline", "mixed-whitespace"],
)
def test_format_hook_error_falls_back_to_stdout_when_stderr_is_whitespace(
    stderr: str,
) -> None:
    """Whitespace-only stderr does not hide diagnostic output written to stdout."""
    result = generate_hooks.HookRunResult(
        succeeded=False,
        command=["hook.sh"],
        returncode=1,
        stdout="fatal: bad revision\n",
        stderr=stderr,
    )

    error = generate_hooks.format_hook_error(result)

    assert "Output:\nfatal: bad revision" in error


def test_format_hook_error_prefers_non_empty_stderr_over_stdout() -> None:
    """Non-whitespace stderr still takes precedence over stdout."""
    result = generate_hooks.HookRunResult(
        succeeded=False,
        command=["hook.sh"],
        returncode=1,
        stdout="stdout detail\n",
        stderr="  stderr detail\n",
    )

    error = generate_hooks.format_hook_error(result)

    assert "Output:\nstderr detail" in error
    assert "stdout detail" not in error


@pytest.mark.parametrize(
    "raw_script",
    [None, False, 0, "", "   "],
    ids=["none", "false", "zero", "empty", "spaces"],
)
def test_run_configured_hook_treats_non_string_script_as_unconfigured(
    tmp_path: Path, raw_script: object
) -> None:
    """Non-string or blank script settings are ignored, matching settings.py."""
    result = generate_hooks.run_configured_hook(
        stage="pre",
        hooks_settings={"pre_script": raw_script},
        env_updates={},
        working_dir=str(tmp_path),
    )

    assert result.succeeded
    assert result.returncode == 0
    assert result.command == []
    assert result.error_message is None


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        (False, 30),
        (True, 30),
        (None, 30),
        ("", 30),
        ("abc", 30),
        (float("inf"), 30),
        (float("-inf"), 30),
        (float("nan"), 30),
        (0, 1),
        (-5, 1),
        (15, 15),
        ("20", 20),
    ],
    ids=[
        "false",
        "true",
        "none",
        "empty",
        "non-numeric",
        "pos-inf",
        "neg-inf",
        "nan",
        "zero",
        "negative",
        "positive-int",
        "numeric-str",
    ],
)
def test_parse_hook_timeout_rejects_booleans_and_non_finite_values(
    raw_timeout: Any, expected: int
) -> None:
    """Booleans and non-finite numbers fall back to the 30-second default."""
    assert generate_hooks.parse_hook_timeout(raw_timeout) == expected


@pytest.mark.parametrize("bad_timeout", [False, float("inf")], ids=["bool", "inf"])
def test_run_hook_script_normalizes_direct_timeout_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_timeout: Any
) -> None:
    """Direct run_hook_script calls use parse_hook_timeout instead of raw int()."""
    script = tmp_path / "hook"
    script.touch()
    recorded: list[int] = []

    def fake_run(
        command: list[str], *, timeout: int, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(timeout)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = generate_hooks.run_hook_script(str(script), bad_timeout, {}, str(tmp_path))

    assert result.succeeded
    assert recorded == [30]
