"""Read NT file change time and identity from the same Windows file handle."""

import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
from typing import BinaryIO


class _BasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation_time", ctypes.c_longlong), ("atime", ctypes.c_longlong),
        ("mtime", ctypes.c_longlong), ("change_time", ctypes.c_longlong),
        ("attributes", wintypes.DWORD),
    ]


class _StandardInfo(ctypes.Structure):
    _fields_ = [
        ("allocated", ctypes.c_longlong), ("size", ctypes.c_longlong), ("links", wintypes.DWORD),
        ("delete_pending", ctypes.c_ubyte), ("directory", ctypes.c_ubyte),
    ]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_ulonglong), ("file_id", ctypes.c_ubyte * 16)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_create_file = _kernel.CreateFileW
_create_file.argtypes = (
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
)
_create_file.restype = wintypes.HANDLE
_close_handle = _kernel.CloseHandle
_close_handle.argtypes = (wintypes.HANDLE,)
_close_handle.restype = wintypes.BOOL
_get_info = _kernel.GetFileInformationByHandleEx
_get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
_get_info.restype = wintypes.BOOL


_GENERIC_READ = 0x80000000
_SHARE_READ_DELETE = 5
_OPEN_EXISTING = 3
_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_REPARSE_POINT = 0x400
_FILE_BASIC_INFO = 0
_FILE_STANDARD_INFO = 1
_FILE_ID_INFO = 18
_WINDOWS_EPOCH = 116444736000000000


def _identity(handle: int) -> tuple[int, int, int, int, int]:
    basic = _BasicInfo()
    standard = _StandardInfo()
    identifier = _FileIdInfo()
    for info_class, info in ((_FILE_BASIC_INFO, basic), (_FILE_STANDARD_INFO, standard), (_FILE_ID_INFO, identifier)):
        if not _get_info(handle, info_class, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    inode = int.from_bytes(identifier.file_id, "little")
    if (
        not inode or not basic.change_time or standard.directory or standard.delete_pending
        or basic.attributes & _REPARSE_POINT
    ):
        raise OSError("无法确认普通文件的身份或修改状态")
    # Keep Windows-epoch ChangeTime distinct from legacy stat creation times in stored identities.
    return identifier.volume, inode, basic.change_time * 100, standard.size, (basic.mtime - _WINDOWS_EPOCH) * 100


def path_identity(path: Path, *, follow_symlinks: bool) -> tuple[int, int, int, int, int]:
    flags = 0 if follow_symlinks else _OPEN_REPARSE_POINT
    filename = os.path.abspath(path)
    if not filename.startswith("\\\\?\\"):
        filename = "\\\\?\\UNC\\" + filename[2:] if filename.startswith("\\\\") else "\\\\?\\" + filename
    handle = _create_file(filename, _GENERIC_READ, _SHARE_READ_DELETE, None, _OPEN_EXISTING, flags, None)
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _identity(handle)
    finally:
        _close_handle(handle)


def stream_identity(stream: BinaryIO) -> tuple[int, int, int, int, int]:
    return _identity(msvcrt.get_osfhandle(stream.fileno()))
