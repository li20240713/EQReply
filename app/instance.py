"""A Windows session-local auto-reset event doubles as startup lock and wake signal."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os

DEFAULT_INSTANCE_NAME = r"Local\EQReply.Desktop"
INSTANCE_ENV = "EQREPLY_INSTANCE_NAME"


def resolve_instance_name(name: str | None = None) -> str:
    if name:
        return name
    return (os.environ.get(INSTANCE_ENV) or "").strip() or DEFAULT_INSTANCE_NAME


class Instance:
    def __init__(self, name: str | None = None):
        resolved = resolve_instance_name(name)
        self.name = resolved
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel = k
        ctypes.set_last_error(0)
        self.handle = k.CreateEventW(None, False, False, resolved)
        error = ctypes.get_last_error()
        if not self.handle:
            raise ctypes.WinError(error)
        self.primary = error != 183
        if not self.primary:
            k.SetEvent(self.handle)
            self.close()

    def requested(self) -> bool:
        return self.wait_requested(0)

    def wait_requested(self, timeout_ms: int = 0) -> bool:
        return bool(self.handle and self.kernel.WaitForSingleObject(self.handle, max(0, int(timeout_ms))) == 0)

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
