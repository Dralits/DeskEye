"""
core/elevate.py
---------------
Ejecutar un programa como administrador (UAC) y ESPERAR a que termine.

(setup/driver_installer._run_as_admin usa ShellExecuteW, que no espera; aquí
hace falta esperar al instalador de VB-CABLE para renombrar después sus
dispositivos.)
"""

import ctypes
import subprocess
import sys
from ctypes import wintypes
from typing import Optional, Sequence

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
ERROR_CANCELLED = 1223
INFINITE = 0xFFFFFFFF
WAIT_TIMEOUT = 0x00000102


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_elevated(exe: str, args: Sequence[str] = (), show: bool = True,
                 cwd: Optional[str] = None, timeout_s: Optional[float] = None) -> int:
    """
    Ejecuta `exe args` como administrador y devuelve su código de salida.
    Lanza PermissionError si el usuario cancela el UAC y TimeoutError si no
    termina a tiempo.
    """
    if sys.platform != "win32":
        raise OSError("Elevation is only implemented on Windows")

    if is_admin():
        return subprocess.run(
            [exe, *args], cwd=cwd, timeout=timeout_s,
            creationflags=0 if show else subprocess.CREATE_NO_WINDOW,
        ).returncode

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = subprocess.list2cmdline(list(args))
    info.lpDirectory = cwd
    info.nShow = 1 if show else 0      # SW_SHOWNORMAL / SW_HIDE

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error() or kernel32.GetLastError()
        if err == ERROR_CANCELLED:
            raise PermissionError("Administrator permission was not granted.")
        raise OSError(f"Could not start {exe} as administrator (error {err}).")

    try:
        wait_ms = INFINITE if timeout_s is None else int(timeout_s * 1000)
        if kernel32.WaitForSingleObject(info.hProcess, wait_ms) == WAIT_TIMEOUT:
            raise TimeoutError(f"{exe} did not finish in time.")
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)
