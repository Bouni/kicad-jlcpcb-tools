"""Many can share a lock, but only one can have it alone."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from core import file_lock as locking
from core.file_lock import NoLocksHere, lock_file

ROOT = Path(__file__).resolve().parents[1]


class WindowsLocks:
    """The part of msvcrt that locks bytes of a file, for handles in one process."""

    LK_NBLCK = 2

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.handles: dict[int, Any] = {}
        self.position: dict[int, int] = {}
        self.locked: list[tuple[Any, set[int]]] = []
        attempt = locking._try_shared_lock

        def record_handle(handle: Any, shared: bool) -> None:
            """Remember it, as a closed file's number goes to the next one."""
            self.handles[handle.fileno()] = handle
            attempt(handle, shared)

        fake_os = SimpleNamespace(name="nt", lseek=self.lseek, SEEK_SET=os.SEEK_SET)
        monkeypatch.setattr(locking, "os", fake_os)
        monkeypatch.setattr(locking, "msvcrt", self, raising=False)
        monkeypatch.setattr(locking, "_try_shared_lock", record_handle)

    def lseek(self, number: int, position: int, _whence: int) -> None:
        """Move to where the next lock begins."""
        self.position[number] = position

    def locking(self, number: int, _mode: int, size: int) -> None:
        """Lock bytes, unless a handle that is still open has locked one of them."""
        start = self.position[number]
        wanted = set(range(start, start + size))
        if any(wanted & taken for by, taken in self.locked if not by.closed):
            raise PermissionError(errno.EACCES, "Permission denied")
        self.locked.append((self.handles[number], wanted))


@pytest.fixture(params=["here", "windows"])
def system(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Use this system's locks, or those of Windows."""
    if request.param == "windows":
        WindowsLocks(monkeypatch)
    return request.param


@pytest.mark.usefixtures("system")
def test_a_shared_lock_keeps_out_whoever_wants_it_alone(tmp_path: Path) -> None:
    """Each of those who share it counts, in any order."""
    path = tmp_path / "lock"
    held = [lock_file(path, "", shared=True) for _ in range(3)]
    for index in (1, 0, 2):
        with pytest.raises(TimeoutError, match="in use"):
            lock_file(path, "in use")
        held[index].close()

    with lock_file(path, "in use"):
        for shared in (False, True):
            with pytest.raises(TimeoutError, match="taken"):
                lock_file(path, "taken", shared=shared)

    lock_file(path, "free again", shared=True).close()


def test_one_too_many_on_windows_goes_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has to wait, rather than go on as if it had a lock."""
    WindowsLocks(monkeypatch)
    monkeypatch.setattr(locking, "_SHARES", 2)
    path = tmp_path / "lock"
    held = [lock_file(path, "", shared=True) for _ in range(2)]
    with pytest.raises(TimeoutError):
        lock_file(path, "", shared=True)
    for handle in held:
        handle.close()
    lock_file(path, "").close()


@pytest.mark.usefixtures("system")
def test_a_lock_can_be_waited_for(tmp_path: Path) -> None:
    """Whoever wants it gets it as soon as it is free."""
    path = tmp_path / "lock"
    held = lock_file(path, "")
    timer = threading.Timer(0.2, held.close)
    timer.start()
    lock_file(path, "", shared=True, timeout=10).close()
    timer.join()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (errno.EACCES, TimeoutError),
        (errno.ENOTSUP, NoLocksHere),
        (errno.EOPNOTSUPP, NoLocksHere),
        (errno.ENOSYS, NoLocksHere),
        # The next attempt can succeed, or another process have one.
        (errno.ENOLCK, OSError),
        (errno.ENOMEM, OSError),
        # Windows says this for whatever it has no other number for.
        (errno.EINVAL, OSError),
    ],
)
def test_a_file_that_is_not_locked_is_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: int,
    expected: type[OSError],
) -> None:
    """Only a lock that another has is worth waiting for."""
    seen = []

    def refuse(handle: Any, _shared: bool) -> None:
        seen.append(handle)
        raise OSError(error, "no")

    monkeypatch.setattr(locking, "_try_shared_lock", refuse)
    with pytest.raises(OSError) as raised:
        lock_file(tmp_path / "lock", "wait", timeout=0.1)
    assert type(raised.value) is expected
    assert len(seen) > 1 if error == errno.EACCES else len(seen) == 1
    assert seen[0].closed


def test_a_process_that_ends_lets_go(tmp_path: Path) -> None:
    """Even one that is killed, as KiCad is when it crashes."""
    code = (
        "import sys; from core.file_lock import lock_file; "
        "held = lock_file(sys.argv[1], '', shared=True); "
        "print('locked', flush=True); sys.stdin.read()"
    )
    path = tmp_path / "lock"
    with subprocess.Popen(
        [sys.executable, "-c", code, str(path)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdout is not None
        assert other.stdout.readline() == "locked\n"
        with pytest.raises(TimeoutError):
            lock_file(path, "")
        other.kill()
        lock_file(path, "", timeout=10).close()
