import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic, sleep


LOCK_RETRY_SECONDS = 0.05
LOCK_TIMEOUT_SECONDS = 30


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("internal", ctypes.c_size_t),
            ("internal_high", ctypes.c_size_t),
            ("offset", wintypes.DWORD),
            ("offset_high", wintypes.DWORD),
            ("event", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _lock_file = _kernel32.LockFileEx
    _lock_file.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_Overlapped),
    ]
    _lock_file.restype = wintypes.BOOL
    _unlock_file = _kernel32.UnlockFileEx
    _unlock_file.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _unlock_file.restype = wintypes.BOOL

    _FAIL_IMMEDIATELY = 0x1
    _EXCLUSIVE_LOCK = 0x2
    _LOCK_VIOLATION = 33

    def _try_lock(handle, shared: bool) -> bool:
        flags = _FAIL_IMMEDIATELY if shared else _FAIL_IMMEDIATELY | _EXCLUSIVE_LOCK
        if _lock_file(msvcrt.get_osfhandle(handle.fileno()), flags, 0, 1, 0, ctypes.byref(_Overlapped())):
            return True
        error = ctypes.get_last_error()
        if error == _LOCK_VIOLATION:
            return False
        raise ctypes.WinError(error)

    def _unlock(handle) -> None:
        if not _unlock_file(msvcrt.get_osfhandle(handle.fileno()), 0, 1, 0, ctypes.byref(_Overlapped())):
            raise ctypes.WinError(ctypes.get_last_error())

else:
    import fcntl

    def _try_lock(handle, shared: bool) -> bool:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def classification_result_lock(
    result_directory: str | Path,
    *,
    shared: bool = False,
    timeout_seconds: float = LOCK_TIMEOUT_SECONDS,
):
    directory = Path(result_directory).resolve()
    lock_directory = directory.parent / ".locks"
    lock_directory.mkdir(parents=True, exist_ok=True)
    lock_path = lock_directory / f"{directory.name}.lock"
    with lock_path.open("a+b") as handle:
        deadline = monotonic() + timeout_seconds
        while not _try_lock(handle, shared):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("等待识别结果文件锁超时")
            sleep(min(LOCK_RETRY_SECONDS, remaining))
        try:
            yield
        finally:
            _unlock(handle)


@contextmanager
def classification_raster_read_lock(
    *paths: str | Path | None, timeout_seconds: float = LOCK_TIMEOUT_SECONDS,
):
    """Hold one shared lock per physical directory until all raster reads finish."""
    directories = sorted({Path(path).parent.resolve() for path in paths if path is not None})
    deadline = monotonic() + timeout_seconds
    with ExitStack() as locks:
        for directory in directories:
            locks.enter_context(classification_result_lock(
                directory, shared=True, timeout_seconds=max(0, deadline - monotonic()),
            ))
        yield
