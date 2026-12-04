"""Worker process: owns one account's terminal connection.

Reads commands from cmd_q, pushes events to evt_q:
    {"acc", "kind": "status",   "state", "text"}
    {"acc", "kind": "symbols",  "names"}
    {"acc", "kind": "snapshot", "data"}
    {"acc", "kind": "result",   "id", "res"}
A snapshot taken right after a command is always sent *before* that command's
result, so the receiver's view already includes the command's effect.
"""
import queue
import time
import traceback

from .drivers import DriverError, make_driver

POLL = 0.05          # seconds between reads of the terminal
HEARTBEAT = 0.5      # max seconds between snapshots (prices/profit refresh)
RETRY_DELAY = 10.0   # wait before reconnecting after a non-fatal error


def _signature(snap):
    """Everything in a snapshot except the constantly moving numbers."""
    return (snap["connected"], snap["trade_allowed"],
            tuple(sorted((p["ticket"], p["volume"], p["sl"], p["tp"])
                         for p in snap["positions"])),
            tuple(sorted((o["ticket"], o["volume"], o["price"], o["sl"],
                          o["tp"]) for o in snap["orders"])))


def worker_main(cfg, cmd_q, evt_q):
    acc = cfg["id"]

    def emit(kind, **kw):
        evt_q.put(dict(kw, acc=acc, kind=kind))

    def status(state, text=""):
        emit("status", state=state, text=text)

    driver = make_driver(cfg, lambda text: status("starting", text))
    stop = False

    def reject(cmd, why):
        if "id" in cmd:
            emit("result", id=cmd["id"], res={"ok": False, "error": why})

    def idle(seconds, forever=False):
        """Wait while disconnected. Returns 'stop', 'retry' or 'timeout'."""
        end = time.time() + seconds
        while forever or time.time() < end:
            try:
                cmd = cmd_q.get(timeout=0.25)
            except queue.Empty:
                continue
            if cmd["kind"] == "stop":
                return "stop"
            if cmd["kind"] == "reconnect":
                return "retry"
            reject(cmd, "Account is not connected")
        return "timeout"

    while not stop:
        fatal = False
        try:
            status("starting", "Connecting…")
            driver.connect()
            if getattr(driver, "login_applied", False):
                driver.login_applied = False
                emit("login_applied")
            emit("symbols", names=driver.symbols())
            status("connected")
            last_sig, last_sent = None, 0.0
            while True:
                try:
                    cmd = cmd_q.get(timeout=POLL)
                except queue.Empty:
                    cmd = None
                results = []
                while cmd is not None:
                    kind = cmd["kind"]
                    if kind == "stop":
                        stop = True
                        break
                    if kind != "reconnect":  # (already connected)
                        try:
                            res = driver.execute(cmd)
                        except DriverError as e:
                            res = {"ok": False, "error": str(e)}
                        except Exception as e:  # never let one order kill us
                            res = {"ok": False, "error": f"unexpected error: {e}"}
                        results.append((cmd.get("id"), res))
                    try:
                        cmd = cmd_q.get_nowait()
                    except queue.Empty:
                        cmd = None
                if stop:
                    for cid, res in results:
                        emit("result", id=cid, res=res)
                    break
                snap = driver.snapshot()
                sig = _signature(snap)
                now = time.time()
                if results or sig != last_sig or now - last_sent >= HEARTBEAT:
                    emit("snapshot", data=snap)
                    last_sig, last_sent = sig, now
                for cid, res in results:
                    emit("result", id=cid, res=res)
        except DriverError as e:
            fatal = e.fatal
            status("error", str(e))
        except Exception as e:
            status("error", f"Unexpected error: {e}")
            traceback.print_exc()
        finally:
            driver.disconnect()
        if stop:
            break
        # A wrong password must not be retried in a loop (brokers lock
        # accounts after repeated failures): wait for the user instead.
        if idle(RETRY_DELAY, forever=fatal) == "stop":
            break
    try:
        driver.shutdown()
    except Exception:
        pass
    status("stopped")
