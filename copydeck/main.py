"""Program entry: single-instance guard, core start-up and the window."""
import ctypes
import os
import sys
import time

from . import APP_NAME
from .app import App, serve


def _already_running() -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # One instance per data folder (a custom COPYDECK_HOME gets its own).
    home = "".join(c for c in os.environ.get("COPYDECK_HOME", "default")
                   if c.isalnum())[-40:]
    kernel32.CreateMutexW(None, False, "Local\\CopyDeck.SingleInstance." + home)
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def main():
    args = sys.argv[1:]
    if _already_running():
        ctypes.windll.user32.MessageBoxW(
            None, "CopyDeck is already running.", APP_NAME, 0x40)
        return
    sim = "--sim" in args or os.environ.get("COPYDECK_SIM") == "1"
    app = App(sim=sim)
    app.start()
    if "--headless" in args:
        # Development mode: serve the UI for a normal browser.
        port = int(os.environ.get("COPYDECK_PORT", "0"))
        _, url = serve(app, port, os.environ.get("COPYDECK_TOKEN"))
        print(url, flush=True)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        app.shutdown()
        return
    _, url = serve(app, int(os.environ.get("COPYDECK_PORT", "0")),
                   os.environ.get("COPYDECK_TOKEN"))
    import threading
    import webview
    from .dock import find_host
    window = webview.create_window(
        APP_NAME, url, width=1360, height=860, min_size=(1100, 680),
        background_color="#0f1419")
    released = threading.Event()

    def finish():
        app.dock.release_all()
        released.set()
        window.destroy()

    def on_closing():
        # The terminals live inside this window and would be destroyed with
        # it. Cancel the first close, hand them their windows back off the
        # UI thread, then close for real.
        if released.is_set():
            return True
        threading.Thread(target=finish, daemon=True).start()
        return False

    def on_started():
        host = find_host(APP_NAME)
        if host:
            app.dock.start(host)

    window.events.closing += on_closing
    webview.start(on_started)
    app.shutdown()
