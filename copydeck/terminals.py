"""Finding MT5 installs, cloning one per account, and controlling its window."""
import ctypes
import os
import shutil
import subprocess
import time
from ctypes import wintypes

import psutil

from . import store

EXE = "terminal64.exe"
# Folders/files copied from an install into a per-account instance. The big
# optional pieces (MetaEditor, tester, history bases) are left out on purpose.
_COPY_DIRS = ("Config", "Profiles", "Sounds")
_COPY_FILES = (EXE, "Terminal.ico")

_COMMON_INI = """[Common]
NewsEnable=0
[Experts]
AllowLiveTrading=1
AllowDllImport=0
Enabled=1
Account=0
Profile=0
"""


def instances_root() -> str:
    path = os.path.join(store.local_dir(), "terminals")
    os.makedirs(path, exist_ok=True)
    return path


def _data_dirs() -> dict:
    """Map install path (lowercase) -> its roaming data folder."""
    out = {}
    root = os.path.join(os.environ.get("APPDATA", ""), "MetaQuotes", "Terminal")
    if not os.path.isdir(root):
        return out
    for name in os.listdir(root):
        origin = os.path.join(root, name, "origin.txt")
        try:
            with open(origin, "r", encoding="utf-16") as f:
                out[f.read().strip().lower()] = os.path.join(root, name)
        except (OSError, UnicodeError):
            continue
    return out


_NOT_SERVERS = {"custom", "default", "signals"}


def _servers_in(data_dir: str) -> list:
    """Servers a terminal has connected to: it keeps one history folder per
    server. (The terminal's own server list file is not readable.)"""
    bases = os.path.join(data_dir, "bases")
    try:
        return sorted((d for d in os.listdir(bases)
                       if d.lower() not in _NOT_SERVERS
                       and os.path.isdir(os.path.join(bases, d))),
                      key=str.lower)
    except OSError:
        return []


# MQL5 program folders. By default every terminal has its own private copies,
# so Expert Advisors are installed and run independently per terminal. An
# account can opt in to the shared set instead (one install for all of them).
SHARED_DIRS =("Experts", "Indicators", "Scripts", "Include", "Libraries",
               "Services", "Presets", "Images")


def shared_mql5() -> str:
    path = os.path.join(store.local_dir(), "shared", "MQL5")
    os.makedirs(path, exist_ok=True)
    return path


def _copy_missing(src: str, dst: str) -> None:
    """Copy files from src to dst without overwriting anything."""
    for folder, _, files in os.walk(src):
        out = os.path.join(dst, os.path.relpath(folder, src))
        os.makedirs(out, exist_ok=True)
        for name in files:
            target = os.path.join(out, name)
            if not os.path.exists(target):
                try:
                    shutil.copy2(os.path.join(folder, name), target)
                except OSError:
                    pass


def _junction(target: str, link: str) -> None:
    try:
        import _winapi
        _winapi.CreateJunction(target, link)
    except Exception:
        subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                       capture_output=True, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)


def link_shared(inst_dir: str, base_path: str, status=lambda t: None) -> None:
    """Point the instance's MQL5 program folders at the shared ones. Must be
    called while that terminal is not running."""
    shared = shared_mql5()
    # First use of an MT5 install: bring in the EAs the user already has there.
    marker = os.path.join(shared, ".imported")
    try:
        with open(marker, "r", encoding="utf-8") as f:
            done = set(f.read().splitlines())
    except OSError:
        done = set()
    key = os.path.normcase(os.path.normpath(base_path))
    if key not in done:
        data = _data_dirs().get(os.path.normpath(base_path).lower())
        if data:
            status("Mevcut EA ve göstergeler içe aktarılıyor…")
            for name in SHARED_DIRS:
                src = os.path.join(data, "MQL5", name)
                if os.path.isdir(src):
                    _copy_missing(src, os.path.join(shared, name))
        with open(marker, "a", encoding="utf-8") as f:
            f.write(key + "\n")
    mql = os.path.join(inst_dir, "MQL5")
    os.makedirs(mql, exist_ok=True)
    for name in SHARED_DIRS:
        target, link = os.path.join(shared, name), os.path.join(mql, name)
        os.makedirs(target, exist_ok=True)
        if os.path.isjunction(link):
            continue
        if os.path.isdir(link):
            # A private folder from before sharing existed: keep its files.
            _copy_missing(link, target)
            shutil.rmtree(link)
        _junction(target, link)


def _unlink_shared(inst_dir: str) -> list:
    """Remove the junctions themselves (never what they point to). Returns
    the names that were linked."""
    removed = []
    for name in SHARED_DIRS:
        link = os.path.join(inst_dir, "MQL5", name)
        if os.path.isjunction(link):
            os.rmdir(link)
            removed.append(name)
    return removed


def setup_mql5(inst_dir: str, base_path: str, shared: bool,
               status=lambda t: None) -> None:
    """Prepare the instance's MQL5 program folders, private or shared. Must
    be called while that terminal is not running."""
    if shared:
        link_shared(inst_dir, base_path, status)
        return
    mql = os.path.join(inst_dir, "MQL5")
    # Switching back from shared: keep what the terminal was using, as its
    # own copy.
    for name in _unlink_shared(inst_dir):
        _copy_missing(os.path.join(shared_mql5(), name), os.path.join(mql, name))
    marker = os.path.join(inst_dir, ".seeded")
    if os.path.exists(marker):
        return
    # New terminal: give it its own copy of the EAs, indicators and scripts
    # already installed in the MT5 it was cloned from.
    data = _data_dirs().get(os.path.normpath(base_path).lower())
    if data:
        status("Mevcut EA ve göstergeler kopyalanıyor…")
        for name in SHARED_DIRS:
            src = os.path.join(data, "MQL5", name)
            if os.path.isdir(src):
                _copy_missing(src, os.path.join(mql, name))
    with open(marker, "w", encoding="utf-8") as f:
        f.write("1")


def find_installs() -> list:
    """MT5 installations on this machine that can serve as a clone source."""
    seen, out = set(), []
    own = instances_root().lower()
    temp = os.environ.get("TEMP", "").lower()
    candidates = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(env)
        if base and os.path.isdir(base):
            candidates += [os.path.join(base, d) for d in os.listdir(base)]
    data_dirs = _data_dirs()
    candidates += list(data_dirs.keys())
    for path in candidates:
        key = os.path.normpath(path).lower()
        if key in seen or key.startswith(own) or (temp and key.startswith(temp)) \
                or "\\copydeck\\terminals\\" in key:
            continue
        seen.add(key)
        # MetaEditor is part of every real install but is left out of the
        # per-account copies, which must not be offered as a source.
        if os.path.isfile(os.path.join(path, EXE)) and \
                os.path.isfile(os.path.join(path, "MetaEditor64.exe")):
            data = data_dirs.get(key)
            out.append({"path": os.path.normpath(path),
                        "name": os.path.basename(os.path.normpath(path)),
                        "servers": _servers_in(data) if data else []})
    out.sort(key=lambda x: x["name"].lower())
    return out


def instance_servers() -> list:
    """Servers used by the terminals this app created."""
    found = set()
    root = instances_root()
    for name in os.listdir(root):
        found.update(_servers_in(os.path.join(root, name)))
    return sorted(found, key=str.lower)


def prepare_instance(base_path: str, inst_dir: str, status=lambda t: None) -> str:
    """Create (once) a portable copy of the terminal for one account."""
    exe = os.path.join(inst_dir, EXE)
    src_exe = os.path.join(base_path, EXE)
    remove_start_config(inst_dir)  # left behind only if a start was cut short
    if os.path.isfile(exe):
        return exe
    if not os.path.isfile(src_exe):
        raise FileNotFoundError(
            f"MetaTrader 5 kurulumu bulunamadı: {base_path}")
    status("Terminal kopyası hazırlanıyor…")
    os.makedirs(inst_dir, exist_ok=True)
    for d in _COPY_DIRS:
        src = os.path.join(base_path, d)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(inst_dir, d), dirs_exist_ok=True)
    cfg_dir = os.path.join(inst_dir, "Config")
    os.makedirs(cfg_dir, exist_ok=True)
    # The broker server list lives in the install's data folder; without it a
    # fresh terminal cannot resolve the server name.
    data = _data_dirs().get(os.path.normpath(base_path).lower())
    for cand in ([os.path.join(data, "config")] if data else []) + [
            os.path.join(base_path, "Config")]:
        srv = os.path.join(cand, "servers.dat")
        if os.path.isfile(srv):
            shutil.copy2(srv, os.path.join(cfg_dir, "servers.dat"))
            break
    with open(os.path.join(cfg_dir, "common.ini"), "w", encoding="utf-16") as f:
        f.write(_COMMON_INI)
    for name in _COPY_FILES:
        src = os.path.join(base_path, name)
        if name != EXE and os.path.isfile(src):
            shutil.copy2(src, os.path.join(inst_dir, name))
    # The exe goes last, under a temp name, so a half-finished copy is never
    # mistaken for a ready instance.
    tmp = exe + ".part"
    shutil.copy2(src_exe, tmp)
    os.replace(tmp, exe)
    return exe


def remove_instance(inst_dir: str) -> None:
    root = instances_root()
    if not os.path.normpath(inst_dir).lower().startswith(root.lower() + os.sep):
        return  # never delete anything outside our own folder
    for _ in range(10):
        try:
            _unlink_shared(inst_dir)
        except OSError:
            time.sleep(1)
            continue  # still in use; the shared folders must not be touched
        shutil.rmtree(inst_dir, ignore_errors=True)
        if not os.path.exists(inst_dir):
            return
        time.sleep(1)


# ---------------------------------------------------------------- processes
def find_pids(exe: str) -> list:
    target = os.path.normcase(os.path.normpath(exe))
    pids = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info["name"] or "").lower() == EXE and \
                    os.path.normcase(os.path.normpath(p.exe())) == target:
                pids.append(p.info["pid"])
        except (psutil.Error, OSError):
            continue
    return pids


def find_pids_multi(exes) -> dict:
    """One pass over the process list for several terminals:
    {normcased exe path: [pids]}."""
    targets = {os.path.normcase(os.path.normpath(e)) for e in exes}
    out = {}
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info["name"] or "").lower() == EXE:
                path = os.path.normcase(os.path.normpath(p.exe()))
                if path in targets:
                    out.setdefault(path, []).append(p.info["pid"])
        except (psutil.Error, OSError):
            continue
    return out


def kill(exe: str) -> None:
    for pid in find_pids(exe):
        try:
            psutil.Process(pid).kill()
        except psutil.Error:
            pass


START_INI = "start.ini"


def write_start_config(inst_dir: str, login, password: str, server: str) -> str:
    """Startup file that makes the terminal log in by itself. Without it a
    terminal that has no saved account opens a modal Login dialog and stops
    answering API calls. The file holds the password, so the caller deletes
    it as soon as the terminal is up."""
    path = os.path.join(inst_dir, START_INI)
    with open(path, "w", encoding="utf-16") as f:
        f.write(f"[Common]\nLogin={login}\nPassword={password}\n"
                f"Server={server}\nKeepPrivate=1\nNewsEnable=0\n"
                "[Experts]\nAllowLiveTrading=1\nAllowDllImport=0\nEnabled=1\n"
                "Account=0\nProfile=0\n")
    return path


def wait_start_config_read(inst_dir: str, since: float, timeout: float = 15.0):
    """Wait until the terminal's log confirms it has read the start file."""
    path = os.path.join(inst_dir, "logs", time.strftime("%Y%m%d") + ".log")
    start = time.strftime("%H:%M:%S", time.localtime(since))
    end = time.time() + timeout
    while time.time() < end:
        try:
            with open(path, "r", encoding="utf-16", errors="replace") as f:
                for line in f.readlines()[-60:]:
                    parts = line.split("\t")
                    if len(parts) >= 5 and parts[2][:8] >= start and \
                            "start config" in parts[4]:
                        return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def has_saved_account(inst_dir: str) -> bool:
    """True once the terminal itself remembers an account to log in to."""
    return os.path.isfile(os.path.join(inst_dir, "Config", "accounts.dat"))


def remove_start_config(inst_dir: str) -> None:
    try:
        os.remove(os.path.join(inst_dir, START_INI))
    except OSError:
        pass


def launch(exe: str, hidden: bool = True, config: str = None) -> None:
    """Start the terminal in portable mode unless it is already running."""
    if find_pids(exe):
        return
    si = subprocess.STARTUPINFO()
    if hidden:
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
    args = [exe, "/portable"]
    if config:
        args.append("/config:" + config)
    subprocess.Popen(args, cwd=os.path.dirname(exe), startupinfo=si,
                     close_fds=True)


def wait_main_window(exe: str, timeout: float = 60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if _main_windows(find_pids(exe)):
            return True
        time.sleep(0.3)
    return False


def auth_failure(inst_dir: str, since: float):
    """Reason of a failed login as written in today's terminal log, if any."""
    path = os.path.join(inst_dir, "logs", time.strftime("%Y%m%d") + ".log")
    start = time.strftime("%H:%M:%S", time.localtime(since))
    try:
        with open(path, "r", encoding="utf-16", errors="replace") as f:
            lines = f.readlines()[-200:]
    except OSError:
        return None
    for line in reversed(lines):
        parts = line.split("\t")
        if len(parts) < 5 or parts[2][:8] < start:
            continue
        text = parts[4].strip()
        if "authorization" in text and "failed" in text:
            return text[text.rfind("(") + 1:].rstrip(") ") if "(" in text else text
    return None


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_ENUM = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_ENUM, wintypes.LPARAM]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                             ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetWindow.restype = wintypes.HWND
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]

SW_HIDE, SW_SHOW, SW_RESTORE = 0, 5, 9
WM_CLOSE = 0x0010
GW_OWNER = 4


def _windows(pids, top_only=False) -> list:
    """Top-level windows of the given processes. With top_only, unowned ones
    (the main frame) only."""
    found = []
    pidset = set(pids)

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pidset:
            if not top_only or not _user32.GetWindow(hwnd, GW_OWNER):
                found.append(hwnd)
        return True

    _user32.EnumWindows(_ENUM(cb), 0)
    return found


def _main_windows(pids) -> list:
    out = []
    for hwnd in _windows(pids, top_only=True):
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, buf, 256)
        if buf.value.startswith("MetaQuotes::MetaTrader"):
            out.append(hwnd)
    return out


def set_visible(exe: str, visible: bool) -> None:
    pids = find_pids(exe)
    if visible:
        for hwnd in _main_windows(pids):
            _user32.ShowWindow(hwnd, SW_SHOW)
            _user32.ShowWindow(hwnd, SW_RESTORE)
            _user32.SetForegroundWindow(hwnd)
    else:
        hide_windows(pids)


def hide_windows(pids) -> None:
    for hwnd in _windows(pids):
        if _user32.IsWindowVisible(hwnd):
            _user32.ShowWindow(hwnd, SW_HIDE)


def close(exe: str, timeout: float = 8.0) -> None:
    """Ask the terminal to exit; kill it if it does not."""
    pids = find_pids(exe)
    if not pids:
        return
    mains = _main_windows(pids)
    if not mains:
        timeout = 0.5  # no window to ask (it was lost): just end the process
    for hwnd in mains:
        _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    procs = []
    for pid in pids:
        try:
            procs.append(psutil.Process(pid))
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=timeout)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass
