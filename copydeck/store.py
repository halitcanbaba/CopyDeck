"""Disk persistence: config/state JSON files and DPAPI password protection."""
import base64
import ctypes
import json
import os
import threading
from ctypes import wintypes

from . import APP_NAME


def data_dir() -> str:
    """Roaming folder for config and copy state."""
    base = os.environ.get("COPYDECK_HOME") or os.path.join(
        os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
    os.makedirs(base, exist_ok=True)
    return base


def local_dir() -> str:
    """Local (non-roaming) folder for the per-account terminal copies."""
    base = os.environ.get("COPYDECK_LOCAL") or os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_NAME)
    os.makedirs(base, exist_ok=True)
    return base


# ---------------------------------------------------------------- DPAPI
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.c_void_p)]


def _dpapi(func_name: str, data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    func = getattr(crypt32, func_name)
    func.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.POINTER(_Blob)]
    func.restype = wintypes.BOOL
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.c_void_p))
    blob_out = _Blob()
    if not func(ctypes.byref(blob_in), None, None, None, None, 0,
                ctypes.byref(blob_out)):
        raise OSError(ctypes.get_last_error(), f"{func_name} failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect(text: str) -> str:
    """Encrypt for the current Windows user; only this user can decrypt."""
    return base64.b64encode(
        _dpapi("CryptProtectData", text.encode("utf-8"))).decode("ascii")


def unprotect(token: str) -> str:
    if not token:
        return ""
    return _dpapi("CryptUnprotectData", base64.b64decode(token)).decode("utf-8")


# ---------------------------------------------------------------- JSON
_lock = threading.Lock()


def load_json(name: str, default):
    path = os.path.join(data_dir(), name)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(name: str, obj) -> None:
    path = os.path.join(data_dir(), name)
    tmp = path + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
