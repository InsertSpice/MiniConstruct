"""Low-level checks shared by local staging paths."""
import os
from pathlib import Path
import stat


def is_link_or_reparse(info):
    """Do not use symlink status alone: Windows junctions are reparse points."""
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def opened_path(stream):
    """Resolve the opened Windows handle, including junction/reparse redirection."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        function = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
        function.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        function.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = function(msvcrt.get_osfhandle(stream.fileno()), buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise OSError("Cannot resolve staged file handle")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value)
    # On Linux, the open handle rather than a subsequently replaced pathname.
    return Path(os.readlink(f"/proc/self/fd/{stream.fileno()}"))
