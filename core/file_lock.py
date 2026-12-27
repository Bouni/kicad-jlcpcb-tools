"""Coordinate short file update sections across threads and KiCad processes."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import errno
import os
from pathlib import Path
from threading import Lock
import time
from typing import BinaryIO, Optional, Union

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_LOCKS: dict[str, Lock] = {}
_REGISTRY_LOCK = Lock()
# How many can share a lock on Windows.
_SHARES = 100
# What a system says about a drive that has no file locks. Any other error can be
# gone a moment later, such as ENOLCK, which Linux gives when it is out of them.
_NO_LOCKS = (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


def _try_file_lock(handle: BinaryIO) -> None:
    """Acquire an OS lock without blocking beyond the caller's deadline."""
    if os.name == "nt":
        # locking() permits a region beyond EOF, including an empty lock file:
        # https://docs.python.org/3.9/library/msvcrt.html#msvcrt.locking
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle: BinaryIO) -> None:
    """Release exactly the region acquired by _try_file_lock()."""
    if os.name == "nt":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _try_shared_lock(handle: BinaryIO, shared: bool) -> None:
    """Acquire a lock that many can share, or that nobody else has, without waiting."""
    if os.name != "nt":
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
        return
    # locking() knows no shared locks. So whoever shares this one locks a byte of
    # their own, and it takes all of them to have it alone.
    size = 1 if shared else _SHARES
    for start in range(0, _SHARES, size):
        os.lseek(handle.fileno(), start, os.SEEK_SET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, size)
        except OSError:
            if start + size == _SHARES:
                raise
        else:
            return


class NoLocksHere(OSError):
    """The drive has no file locks, so no other process can have one there either."""


def _open_to_lock(path: Path) -> BinaryIO:
    """Open a lock file, which another account can have made for itself only."""
    try:
        return path.open("a+b", buffering=0)
    except OSError:
        # Reading it is enough to lock it.
        with suppress(OSError):
            return path.open("rb", buffering=0)
        raise


def _wait_for_lock(attempt: Callable[[], None], deadline: float, message: str) -> None:
    """Repeat an attempt to lock a file for as long as another has it."""
    while True:
        try:
            attempt()
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(message) from error
            time.sleep(min(0.05, remaining))


def lock_file(
    path: Union[str, Path], message: str, shared: bool = False, timeout: float = 0.0
) -> BinaryIO:
    """Lock a file until the returned handle is closed, or the process ends.

    Many can share a lock, and nobody can have one alone in the meantime. Raise
    TimeoutError with ``message`` if it is not to be had, NoLocksHere if nobody can
    ever have it, and another OSError if only this attempt failed. Never use this for
    a file that ``file_lock`` locks, or remove that file.
    """
    deadline = time.monotonic() + timeout
    handle = _open_to_lock(Path(path))
    try:
        _wait_for_lock(lambda: _try_shared_lock(handle, shared), deadline, message)
    except BaseException as error:
        handle.close()
        if isinstance(error, OSError) and error.errno in _NO_LOCKS:
            raise NoLocksHere(error.errno, error.strerror, str(path)) from error
        raise
    return handle


@contextmanager
def file_lock(
    path: Union[str, Path],
    timeout: float = 5.0,
    timeout_message: Optional[str] = None,
) -> Iterator[None]:
    """Hold a stable sidecar lock, with one deadline for thread and process waits.

    The caller creates the containing directory. Never remove or replace the
    lock file: its stable inode keeps all processes on the same OS lock.
    """
    if timeout < 0:
        raise ValueError("File lock timeout must be nonnegative.")
    path = Path(path).resolve()
    key = os.path.normcase(str(path))
    with _REGISTRY_LOCK:
        process_lock = _LOCKS.setdefault(key, Lock())
    message = timeout_message or f"Timed out waiting for file lock: {path}"
    deadline = time.monotonic() + timeout
    if not process_lock.acquire(timeout=timeout):
        raise TimeoutError(message)
    try:
        with path.open("a+b") as handle:
            _wait_for_lock(lambda: _try_file_lock(handle), deadline, message)
            try:
                yield
            finally:
                # Closing also releases the lock. An unlock failure must not
                # misreport a committed operation as a failed operation.
                with suppress(OSError):
                    _unlock_file(handle)
    finally:
        process_lock.release()
