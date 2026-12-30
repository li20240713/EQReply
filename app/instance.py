"""A Windows session-local auto-reset event doubles as startup lock and wake signal."""
import ctypes
from ctypes import wintypes


class Instance:
    def __init__(self, name=r"Local\EQReply.Desktop"):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.argtypes = (ctypes.c_void_p,wintypes.BOOL,wintypes.BOOL,wintypes.LPCWSTR)
        k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.WaitForSingleObject.argtypes = (wintypes.HANDLE,wintypes.DWORD)
        self.kernel = k
        ctypes.set_last_error(0)
        self.handle = k.CreateEventW(None,False,False,name)
        error = ctypes.get_last_error()
        if not self.handle:
            raise ctypes.WinError(error)
        self.primary = error != 183
        if not self.primary:
            k.SetEvent(self.handle)
            self.close()

    def requested(self):
        return bool(self.handle and self.kernel.WaitForSingleObject(self.handle,0) == 0)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None
