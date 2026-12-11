"""Cross-process lock for the factory's shared files (board.json, the job-id counter, backlog.md, queue.json).

Several factory processes (a `run` in one terminal, a `worker` in another, `approve` in a third) may touch the
same files. A read-modify-write on them must therefore be exclusive across processes, not just across threads.

The lock is a file created with O_CREAT|O_EXCL (atomic on every platform; standard library only). It holds the
owner's pid, so a lock left behind by a crashed process is detected (dead pid, or older than `stale_seconds`:
real holds last milliseconds) and taken over. It is re-entrant inside one process.
"""
import os
import subprocess
import threading
import time


class LockTimeout(Exception):
    pass


def _windows_pid_alive(pid):
    """Ask the OS directly (no subprocess, so it cannot fail under load and wrongly report a live process as dead)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists, we may not look inside; anything else: no such process
    try:
        code = wintypes.DWORD()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == "nt":
            return _windows_pid_alive(pid)
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # POSIX: the process exists but belongs to someone else
    except (OSError, ValueError, TypeError, AttributeError):
        return False


_guard = threading.Lock()
_held = {}  # absolute path -> [RLock, depth]


class FileLock:
    def __init__(self, path, timeout=30.0, stale_seconds=60.0):
        self.path = os.path.abspath(path)
        self.timeout, self.stale = float(timeout), float(stale_seconds)

    def _entry(self):
        with _guard:
            return _held.setdefault(self.path, [threading.RLock(), 0])

    def _is_stale(self):
        try:
            age = time.time() - os.path.getmtime(self.path)
            with open(self.path, "r", encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            return False  # vanished: just retry
        if age > self.stale:
            return True
        if text.isdigit():
            pid = int(text)
            return pid == os.getpid() or not pid_alive(pid)  # our own pid here means a leftover: we hold the thread lock
        return False  # empty: its owner is between create and write

    def _create(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        deadline = time.monotonic() + self.timeout
        next_check = 0.0
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if time.monotonic() >= next_check:      # judging staleness is the expensive part: not on every spin
                    next_check = time.monotonic() + 0.25
                    if self._is_stale():
                        time.sleep(0.05)                # confirm: the same dead owner is still there, not a new one
                        if self._is_stale():
                            try:
                                os.remove(self.path)
                            except OSError:
                                pass
                            continue
                if time.monotonic() > deadline:
                    raise LockTimeout("could not get the lock %s within %.0fs (held by another factory process)" % (self.path, self.timeout))
                time.sleep(0.02)
                continue
            except PermissionError:  # Windows: the file is mid-delete by its owner
                if time.monotonic() > deadline:
                    raise LockTimeout("could not get the lock %s within %.0fs" % (self.path, self.timeout))
                time.sleep(0.02)
                continue
            try:
                os.write(fd, str(os.getpid()).encode())
            finally:
                os.close(fd)
            return

    def __enter__(self):
        entry = self._entry()
        if not entry[0].acquire(timeout=self.timeout):
            raise LockTimeout("could not get the in-process lock for %s within %.0fs" % (self.path, self.timeout))
        try:
            if entry[1] == 0:
                self._create()
            entry[1] += 1
        except BaseException:
            entry[0].release()
            raise
        return self

    def __exit__(self, *exc):
        entry = self._entry()
        entry[1] -= 1
        if entry[1] == 0:
            for _ in range(50):
                try:
                    os.remove(self.path)
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(0.02)
        entry[0].release()
        return False
