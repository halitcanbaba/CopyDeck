"""Hosts the real MT5 terminal windows inside the application window.

Each account's terminal main window is re-parented into the host window and
placed on the rectangle the UI reserves for it; terminals that are not part
of the current layout stay hidden but keep running.
"""
import ctypes
import os
import threading
import time
from ctypes import wintypes

from . import terminals

_u = terminals._user32
_LP = ctypes.c_ssize_t
_u.GetWindowLongPtrW.restype = _LP
_u.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_u.SetWindowLongPtrW.restype = _LP
_u.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, _LP]
_u.SetParent.restype = wintypes.HWND
_u.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
_u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 \
    + [wintypes.UINT]
_u.IsWindow.argtypes = [wintypes.HWND]
_u.IsZoomed.argtypes = [wintypes.HWND]
_u.IsIconic.argtypes = [wintypes.HWND]
_u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

GWL_STYLE = -16
WS_VISIBLE, WS_POPUP, WS_CAPTION = 0x10000000, 0x80000000, 0x00C00000
WS_THICKFRAME, WS_MINMAX, WS_SYSMENU = 0x00040000, 0x00030000, 0x00080000
WS_CLIPCHILDREN = 0x02000000
# The frame is removed but the window is deliberately not made WS_CHILD:
# a child window cannot own a menu bar, and the terminal's menu must stay.
_STRIP = WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_MINMAX | WS_SYSMENU
SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED, SWP_SHOWWINDOW = 4, 0x10, 0x20, 0x40


def find_host(title: str, timeout: float = 30.0):
    """Our own visible top-level window with the given title."""
    pid = os.getpid()
    end = time.time() + timeout
    while time.time() < end:
        found = []

        def cb(hwnd, _):
            p = wintypes.DWORD()
            _u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            if p.value == pid and _u.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(128)
                _u.GetWindowTextW(hwnd, buf, 128)
                r = wintypes.RECT()
                _u.GetWindowRect(hwnd, ctypes.byref(r))
                if buf.value == title and r.right - r.left > 300:
                    found.append(hwnd)
            return True

        _u.EnumWindows(terminals._ENUM(cb), 0)
        if found:
            return found[0]
        time.sleep(0.2)
    return None


class Dock:
    def __init__(self):
        self.host = None
        self._lock = threading.Lock()
        self._exes = {}    # account id -> terminal exe path
        self._rects = {}   # account id -> (x, y, w, h) in host client pixels
        self._wins = {}    # account id -> {"hwnd", "style", "rect"}
        self._wake = threading.Event()
        self._stop = False
        self._thread = None

    # ------------------------------------------------------------ control
    def start(self, host):
        self.host = host
        style = _u.GetWindowLongPtrW(host, GWL_STYLE)
        _u.SetWindowLongPtrW(host, GWL_STYLE, style | WS_CLIPCHILDREN)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_account(self, acc_id, exe):
        with self._lock:
            self._exes[acc_id] = exe
        self._wake.set()

    def set_rects(self, rects: dict):
        with self._lock:
            self._rects = dict(rects)
        self._wake.set()

    def release(self, acc_id):
        """Give one terminal its own (hidden) top-level window back, so it
        can be closed normally."""
        with self._lock:
            self._exes.pop(acc_id, None)
            win = self._wins.pop(acc_id, None)
        if win:
            self._detach(win)

    def release_all(self):
        """Must run before the host window is destroyed: child windows die
        with their parent, which would kill the terminals' main windows."""
        self._stop = True
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2)
        with self._lock:
            wins, self._wins, self._exes = list(self._wins.values()), {}, {}
        for win in wins:
            self._detach(win)

    # ------------------------------------------------------------ internals
    @staticmethod
    def _detach(win):
        hwnd = win["hwnd"]
        if not _u.IsWindow(hwnd):
            return
        _u.ShowWindow(hwnd, terminals.SW_HIDE)
        _u.SetParent(hwnd, None)
        _u.SetWindowLongPtrW(hwnd, GWL_STYLE, win["style"] & ~WS_VISIBLE)

    def _attach(self, acc_id, hwnd):
        style = _u.GetWindowLongPtrW(hwnd, GWL_STYLE)
        _u.SetWindowLongPtrW(hwnd, GWL_STYLE, style & ~_STRIP & ~WS_VISIBLE)
        _u.SetParent(hwnd, self.host)
        if _u.IsZoomed(hwnd) or _u.IsIconic(hwnd):
            _u.ShowWindow(hwnd, terminals.SW_RESTORE)
            _u.ShowWindow(hwnd, terminals.SW_HIDE)
        self._wins[acc_id] = {"hwnd": hwnd, "style": style, "rect": "new"}

    def _loop(self):
        scanned = 0.0
        while not self._stop:
            with self._lock:
                exes, rects = dict(self._exes), dict(self._rects)
                for acc_id, win in list(self._wins.items()):
                    if not _u.IsWindow(win["hwnd"]):
                        del self._wins[acc_id]  # terminal exited
                missing = [a for a in exes if a not in self._wins]
                now = time.time()
                if missing and now - scanned > 0.4:
                    scanned = now
                    pids = terminals.find_pids_multi([exes[a] for a in missing])
                    for acc_id in missing:
                        mains = terminals._main_windows(
                            pids.get(os.path.normcase(
                                os.path.normpath(exes[acc_id])), []))
                        if mains:
                            self._attach(acc_id, mains[0])
                for acc_id, win in self._wins.items():
                    want = rects.get(acc_id)
                    if want == win["rect"]:
                        continue
                    win["rect"] = want
                    if want:
                        x, y, w, h = want
                        _u.SetWindowPos(win["hwnd"], 0, x, y, w, h,
                                        SWP_NOACTIVATE | SWP_FRAMECHANGED
                                        | SWP_SHOWWINDOW)
                    else:
                        _u.ShowWindow(win["hwnd"], terminals.SW_HIDE)
            self._wake.wait(0.15)
            self._wake.clear()
