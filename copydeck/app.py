"""Application core: accounts, worker processes, copy links and the UI API."""
import json
import multiprocessing as mp
import os
import queue
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import VERSION, store, terminals
from .copier import Copier, resolve_symbol
from .dock import Dock
from .worker import worker_main

CMD_TIMEOUT = 60.0


class ApiError(Exception):
    pass


def _num(value, default=0.0):
    try:
        return float(str(value).replace(",", ".")) if value not in (None, "") \
            else default
    except ValueError:
        raise ApiError(f"Invalid number: {value}")


class App:
    def __init__(self, sim=False):
        self.sim = sim
        self.lock = threading.RLock()
        self.evt_q = mp.Queue()
        self.cfg = store.load_json(
            "config.json", {"accounts": [], "links": [], "copy_enabled": True})
        self.cfg.setdefault("accounts", [])
        self.cfg.setdefault("links", [])
        self.rt = {}            # account id -> runtime dict
        self.callbacks = {}     # command id -> (account id, callback, deadline)
        self.logs = deque(maxlen=400)
        self._seq = 0
        self._stopping = False
        self._last_save = 0.0
        self.dock = Dock()
        self.copier = Copier(self._send, self.log, self._snap, self._symbols,
                             self._name)
        self.copier.enabled = bool(self.cfg.get("copy_enabled", True))

    # ------------------------------------------------------------ lifecycle
    def start(self):
        with self.lock:
            for link in self.cfg["links"]:
                self.copier.set_link(link)
            self.copier.load_state(store.load_json("state.json", {}))
            for acc in self.cfg["accounts"]:
                self._spawn(acc)
        self.log("info", f"CopyDeck {VERSION} started")
        threading.Thread(target=self._loop, daemon=True).start()

    def shutdown(self):
        self._stopping = True
        self.dock.release_all()  # terminals need their own window to close
        with self.lock:
            runtimes = list(self.rt.values())
            for rt in runtimes:
                rt["stopping"] = True
                try:
                    rt["cmd_q"].put({"kind": "stop"})
                except Exception:
                    pass
            self._save_state(force=True)
        deadline = time.time() + 20
        for rt in runtimes:
            rt["proc"].join(max(0.1, deadline - time.time()))
            if rt["proc"].is_alive():
                rt["proc"].terminate()
                self._close_terminal(rt["cfg"])
            if rt["cfg"].get("inst_dir"):
                # A login cut short must not leave its password file behind.
                terminals.remove_start_config(rt["cfg"]["inst_dir"])

    @staticmethod
    def _close_terminal(acc):
        if acc.get("type") != "sim" and acc.get("inst_dir"):
            try:
                terminals.close(os.path.join(acc["inst_dir"], terminals.EXE), 3)
            except Exception:
                pass

    def _spawn(self, acc):
        cfg = dict(acc)
        if acc.get("type") != "sim":
            try:
                cfg["password"] = store.unprotect(acc.get("password_enc", ""))
            except OSError:
                cfg["password"] = ""
        cmd_q = mp.Queue()
        proc = mp.Process(target=worker_main, args=(cfg, cmd_q, self.evt_q),
                          daemon=True, name=f"copydeck-{acc['id']}")
        proc.start()
        if acc.get("type") != "sim":
            self.dock.set_account(
                acc["id"], os.path.join(acc["inst_dir"], terminals.EXE))
        self.rt[acc["id"]] = {
            "cfg": acc, "proc": proc, "cmd_q": cmd_q, "online": False,
            "status": {"state": "starting", "text": "Starting…"},
            "snap": None, "symbols": [], "symset": frozenset(),
            "stopping": False, "spawned": time.time()}

    def _stop(self, acc_id, remove_dir=False):
        rt = self.rt.pop(acc_id, None)
        if not rt:
            return
        rt["stopping"] = True
        self.dock.release(acc_id)
        rt["cmd_q"].put({"kind": "stop"})
        self._fail_callbacks(acc_id, "Account stopped")

        def reap():
            rt["proc"].join(20)
            if rt["proc"].is_alive():
                rt["proc"].terminate()
                self._close_terminal(rt["cfg"])
            if rt["cfg"].get("inst_dir"):
                terminals.remove_start_config(rt["cfg"]["inst_dir"])
            if remove_dir and rt["cfg"].get("inst_dir"):
                terminals.remove_instance(rt["cfg"]["inst_dir"])
        t = threading.Thread(target=reap, daemon=True)
        t.start()
        return t

    # ------------------------------------------------------------ event loop
    def _loop(self):
        while not self._stopping:
            try:
                ev = self.evt_q.get(timeout=0.5)
            except queue.Empty:
                ev = None
            except (EOFError, OSError):
                break
            with self.lock:
                if ev is not None:
                    try:
                        self._handle(ev)
                    except Exception as e:  # keep the loop alive
                        self.log("error", f"Internal error: {e!r}")
                self._tick()

    def _handle(self, ev):
        acc, kind = ev["acc"], ev["kind"]
        if kind == "result":
            entry = self.callbacks.pop(ev["id"], None)
            if entry:
                entry[1](ev["res"])
                self.copier.on_account(acc)
            return
        rt = self.rt.get(acc)
        if not rt:
            return
        if kind == "snapshot":
            login = ev["data"]["account"]["login"]
            last = rt["cfg"].get("last_login")
            if last != login:
                if last is not None:
                    self.copier.forget(acc)
                    self.log("warn", f"{self._name(acc)}: account changed in the "
                                     f"terminal ({last} → {login}); its earlier "
                                     f"copies are no longer tracked")
                rt["cfg"]["last_login"] = login
                self._save_cfg()
            rt["snap"], rt["online"] = ev["data"], True
            self.copier.on_account(acc)
        elif kind == "login_applied":
            rt["cfg"]["apply_login"] = False
            self._save_cfg()
        elif kind == "symbols":
            rt["symbols"] = ev["names"]
            rt["symset"] = frozenset(ev["names"])
        elif kind == "status":
            old = rt["status"]
            rt["status"] = {"state": ev["state"], "text": ev.get("text", "")}
            if ev["state"] == "connected":
                self.copier.unprime(acc)
                self.log("info", f"{self._name(acc)}: connected")
            else:
                rt["online"] = False
                if ev["state"] == "error" and old != rt["status"]:
                    self.log("error", f"{self._name(acc)}: {ev.get('text')}")
                    self._fail_callbacks(acc, "Account connection lost")

    def _tick(self):
        now = time.time()
        for cid, (acc, cb, deadline) in list(self.callbacks.items()):
            if now > deadline:
                del self.callbacks[cid]
                cb({"ok": False, "error": "timed out (the terminal did not respond)"})
        for acc_id, rt in list(self.rt.items()):
            if rt["stopping"] or rt["proc"].is_alive():
                continue
            # The worker died on its own: report, then bring it back.
            rt["online"] = False
            self._fail_callbacks(acc_id, "Account process ended")
            if rt["status"]["state"] != "error":
                rt["status"] = {"state": "error",
                                "text": "The connection process ended unexpectedly"}
                self.log("error", f"{self._name(acc_id)}: connection process ended, "
                                  f"restarting")
            if now - rt["spawned"] > 15:
                self._spawn(rt["cfg"])
        self._save_state()

    def _save_state(self, force=False):
        if self.copier.dirty and (force or time.time() - self._last_save > 1.0):
            self.copier.dirty = False
            self._last_save = time.time()
            try:
                store.save_json("state.json", self.copier.state)
            except OSError:
                pass

    def _save_cfg(self):
        store.save_json("config.json", self.cfg)

    # ------------------------------------------------------------ plumbing
    def log(self, level, text):
        with self.lock:
            self._seq += 1
            self.logs.append({"id": self._seq, "t": time.time(),
                              "level": level, "text": text})

    def _name(self, acc_id):
        rt = self.rt.get(acc_id)
        return rt["cfg"].get("name") or str(rt["cfg"].get("login")) if rt else acc_id

    def _snap(self, acc_id):
        rt = self.rt.get(acc_id)
        return rt["snap"] if rt and rt["online"] else None

    def _symbols(self, acc_id):
        rt = self.rt.get(acc_id)
        return rt["symset"] if rt else frozenset()

    def _send(self, acc_id, cmd, cb):
        self._seq += 1
        cid = f"c{self._seq}"
        rt = self.rt.get(acc_id)
        self.callbacks[cid] = (acc_id, cb, time.time() + CMD_TIMEOUT)
        if not rt or not rt["online"]:
            # Deliver the failure through the queue so callbacks never run
            # in the middle of the caller's own bookkeeping.
            self.evt_q.put({"acc": acc_id, "kind": "result", "id": cid,
                            "res": {"ok": False, "error": "Account is not connected"}})
            return
        rt["cmd_q"].put(dict(cmd, id=cid))

    def _fail_callbacks(self, acc_id, why):
        for cid, (acc, cb, _) in list(self.callbacks.items()):
            if acc == acc_id:
                del self.callbacks[cid]
                try:
                    cb({"ok": False, "error": why})
                except Exception:
                    pass

    def _acc(self, acc_id):
        rt = self.rt.get(acc_id)
        if not rt:
            raise ApiError("Account not found")
        return rt

    # ------------------------------------------------------------ API: read
    def api_state(self, args):
        with self.lock:
            sources = {l["source"] for l in self.cfg["links"]}
            targets = {l["target"] for l in self.cfg["links"]}
            accounts = []
            for acc in self.cfg["accounts"]:
                rt = self.rt.get(acc["id"])
                if not rt:
                    continue
                snap = rt["snap"] if rt["online"] else None
                accounts.append({
                    "id": acc["id"], "name": acc.get("name", ""),
                    "type": acc.get("type", "mt5"), "login": acc.get("login"),
                    "server": acc.get("server", ""),
                    "base_path": acc.get("base_path", ""),
                    "shared_ea": bool(acc.get("shared_ea")),
                    "status": rt["status"], "online": bool(snap),
                    "connected": bool(snap and snap["connected"]),
                    "trade_allowed": bool(snap and snap["trade_allowed"]),
                    "account": snap["account"] if snap else None,
                    "positions": snap["positions"] if snap else [],
                    "orders": snap["orders"] if snap else [],
                    "is_source": acc["id"] in sources,
                    "is_target": acc["id"] in targets})
            links = [dict(l, open=self.copier.open_count(l["id"]))
                     for l in self.cfg["links"]]
            since = int(args.get("since", 0))
            return {"accounts": accounts, "links": links,
                    "logs": [x for x in self.logs if x["id"] > since],
                    "copy_enabled": self.copier.enabled, "sim": self.sim,
                    "ui": self.cfg.get("ui", {}),
                    "version": VERSION}

    def api_installs(self, args):
        """MT5 installs to clone from, each with the servers it knows, plus
        servers already used inside this app."""
        with self.lock:
            used = {a["server"] for a in self.cfg["accounts"] if a.get("server")}
        used.update(terminals.instance_servers())
        return {"installs": terminals.find_installs(),
                "servers": sorted(used, key=str.lower)}

    def api_open_ea_folder(self, args):
        """Open one account's MQL5 folder (its own, or the shared set when
        the account uses it)."""
        with self.lock:
            acc = self._acc(args["id"])["cfg"]
        if acc.get("type") == "sim":
            raise ApiError("Simulated accounts have no terminal")
        path = os.path.join(acc["inst_dir"], "MQL5")
        if not os.path.isdir(path):
            raise ApiError("The terminal folder is not ready yet; wait for the first connection")
        os.startfile(path)
        return {}

    def api_set_ui(self, args):
        with self.lock:
            ui = self.cfg.setdefault("ui", {})
            if "sidebar" in args:
                ui["sidebar"] = bool(args["sidebar"])
            if isinstance(args.get("sizes"), dict):
                # Splitter positions: {"1x2": {"c": [0.6, 0.4], "r": [1]}, …}
                clean = {}
                for key, val in list(args["sizes"].items())[:8]:
                    try:
                        clean[str(key)[:8]] = {
                            axis: [round(float(v), 4) for v in val[axis]][:6]
                            for axis in ("c", "r")}
                    except (KeyError, TypeError, ValueError):
                        continue
                ui["sizes"] = clean
            self._save_cfg()
        return {}

    def api_symbols(self, args):
        with self.lock:
            return list(self._acc(args["account"])["symbols"])

    # ------------------------------------------------------------ API: accounts
    def api_save_account(self, args):
        with self.lock:
            acc_id = args.get("id")
            existing = next((a for a in self.cfg["accounts"]
                             if a["id"] == acc_id), None) if acc_id else None
            kind = (existing or args).get("type", "mt5")
            if kind == "sim" and not self.sim:
                raise ApiError("Simulated accounts are not available in this mode")
            acc = dict(existing or {"id": uuid.uuid4().hex[:8], "type": kind})
            acc["name"] = (args.get("name") or "").strip()
            if kind == "sim":
                acc["login"] = acc.get("login") or secrets.randbelow(900000) + 100000
                acc["sim_balance"] = _num(args.get("sim_balance"), 10000)
                acc["sim_suffix"] = (args.get("sim_suffix") or "").strip()
                acc["name"] = acc["name"] or f"Sim {acc['login']}"
            else:
                login = str(args.get("login") or "").strip()
                server = (args.get("server") or "").strip()
                password = args.get("password") or ""
                base = (args.get("base_path") or "").strip()
                if not os.path.isfile(os.path.join(base, terminals.EXE)):
                    raise ApiError("MetaTrader 5 was not found in the selected folder")
                if login or server or password:
                    # Login details are optional, but not half-filled.
                    if not login.isdigit():
                        raise ApiError("The login must contain digits only")
                    if not server:
                        raise ApiError("A server name is required")
                    if not password and not (
                            acc.get("password_enc")
                            and str(acc.get("login")) == login
                            and acc.get("server", "").lower() == server.lower()):
                        raise ApiError("A password is required")
                changed = bool(password) or str(acc.get("login") or "") != login \
                    or (acc.get("server") or "").lower() != server.lower()
                if password:
                    acc["password_enc"] = store.protect(password)
                elif not login:
                    acc.pop("password_enc", None)
                if changed and login:
                    acc["apply_login"] = True
                acc.update(login=login, server=server, base_path=base,
                           shared_ea=bool(args.get("shared_ea")))
                if not acc["name"]:
                    n = sum(1 for a in self.cfg["accounts"]
                            if a.get("type") != "sim") + (0 if existing else 1)
                    acc["name"] = login or f"Terminal {n}"
                acc.setdefault("inst_dir", os.path.join(
                    terminals.instances_root(), acc["id"]))
            if existing:
                self.cfg["accounts"][self.cfg["accounts"].index(existing)] = acc
                self._stop(acc["id"])
                self.log("info", f"{acc['name']}: terminal updated")
            else:
                self.cfg["accounts"].append(acc)
                self.log("info", f"{acc['name']}: terminal added")
            self._save_cfg()
            pending = existing is not None
        if pending:
            # Give the old worker a moment to release the terminal.
            threading.Timer(3.0, self._respawn, args=(acc["id"],)).start()
        else:
            with self.lock:
                self._spawn(acc)
        return {"id": acc["id"]}

    def _respawn(self, acc_id):
        with self.lock:
            acc = next((a for a in self.cfg["accounts"] if a["id"] == acc_id), None)
            if acc and acc_id not in self.rt and not self._stopping:
                self._spawn(acc)

    def api_remove_account(self, args):
        with self.lock:
            rt = self._acc(args["id"])
            name = self._name(args["id"])
            for link in [l for l in self.cfg["links"]
                         if args["id"] in (l["source"], l["target"])]:
                self.cfg["links"].remove(link)
                self.copier.remove_link(link["id"])
            self.cfg["accounts"] = [a for a in self.cfg["accounts"]
                                    if a["id"] != args["id"]]
            self._save_cfg()
            self._stop(args["id"], remove_dir=rt["cfg"].get("type") != "sim")
            self.log("info", f"{name}: terminal removed")
        return {}

    def api_reconnect(self, args):
        with self.lock:
            self._acc(args["id"])["cmd_q"].put({"kind": "reconnect"})
        return {}

    def api_layout(self, args):
        """Where each terminal window goes, in host-window pixels. Accounts
        that are not listed are hidden."""
        rects = {}
        for acc_id, r in (args.get("rects") or {}).items():
            if acc_id in self.rt and len(r) == 4:
                x, y, w, h = (int(v) for v in r)
                if w > 0 and h > 0:
                    rects[acc_id] = (x, y, w, h)
        self.dock.set_rects(rects)
        return {}

    # ------------------------------------------------------------ API: links
    def api_save_link(self, args):
        with self.lock:
            lid = args.get("id")
            existing = next((l for l in self.cfg["links"] if l["id"] == lid),
                            None) if lid else None
            source, target = args.get("source"), args.get("target")
            if source not in self.rt or target not in self.rt:
                raise ApiError("Pick a source and a target account")
            if source == target:
                raise ApiError("Source and target cannot be the same account")
            for l in self.cfg["links"]:
                if l is not existing and l["source"] == source \
                        and l["target"] == target:
                    raise ApiError("These two accounts are already linked")
            if self.copier.would_cycle(source, target, ignore=lid):
                raise ApiError("This link would create a loop: trades would be "
                               "copied back to the source")
            mode = args.get("mode", "multiplier")
            if mode not in ("multiplier", "balance", "fixed"):
                raise ApiError("Invalid lot mode")
            value = _num(args.get("value"), 1.0)
            if value <= 0:
                raise ApiError("The lot value must be greater than zero")
            symbol_map = {}
            for line in str(args.get("symbol_map_text") or "").splitlines():
                if "=" in line:
                    k, v = (x.strip() for x in line.split("=", 1))
                    if k and v:
                        symbol_map[k] = v
            link = {
                "id": lid if existing else uuid.uuid4().hex[:8],
                "source": source, "target": target,
                "enabled": bool(args.get("enabled", True)),
                "mode": mode, "value": value,
                "max_lot": _num(args.get("max_lot")),
                "min_equity": _num(args.get("min_equity")),
                "max_dev_points": _num(args.get("max_dev_points")),
                "copy_sltp": bool(args.get("copy_sltp", True)),
                "copy_pending": bool(args.get("copy_pending", True)),
                "force_min": bool(args.get("force_min", True)),
                "symbols": str(args.get("symbols") or "").strip(),
                "symbol_map": symbol_map}
            if existing:
                self.cfg["links"][self.cfg["links"].index(existing)] = link
            else:
                self.cfg["links"].append(link)
                self.log("info", f"Link added: {self._name(source)} → "
                                 f"{self._name(target)}")
            self.copier.set_link(link)
            self._save_cfg()
            return {"id": link["id"]}

    def api_toggle_link(self, args):
        with self.lock:
            link = next((l for l in self.cfg["links"] if l["id"] == args["id"]),
                        None)
            if not link:
                raise ApiError("Link not found")
            new = dict(link, enabled=bool(args["enabled"]))
            self.cfg["links"][self.cfg["links"].index(link)] = new
            self.copier.set_link(new)
            self._save_cfg()
        return {}

    def api_remove_link(self, args):
        with self.lock:
            self.cfg["links"] = [l for l in self.cfg["links"]
                                 if l["id"] != args["id"]]
            self.copier.remove_link(args["id"])
            self._save_cfg()
        return {}

    def api_set_copy(self, args):
        with self.lock:
            on = bool(args["enabled"])
            if on and not self.copier.enabled:
                self.copier.unprime()
            self.copier.enabled = on
            self.cfg["copy_enabled"] = on
            self._save_cfg()
            self.log("info", "Copying turned on" if on else "Copying paused")
        return {}

    # ------------------------------------------------------------ API: trading
    def _report(self, acc_id, what):
        def cb(res):
            if res.get("ok"):
                extra = ""
                if res.get("volume") and res.get("price"):
                    extra = f" — {res['volume']} lot @ {res['price']}"
                self.log("info", f"{self._name(acc_id)}: {what}{extra}")
            else:
                self.log("error", f"{self._name(acc_id)}: {what} failed: "
                                  f"{res.get('error')}")
        return cb

    def api_order(self, args):
        side = args.get("side")
        if side not in ("buy", "sell"):
            raise ApiError("Invalid side")
        symbol = (args.get("symbol") or "").strip()
        volume = _num(args.get("volume"))
        if not symbol:
            raise ApiError("Enter a symbol")
        if volume <= 0:
            raise ApiError("Lot must be greater than zero")
        sl, tp = _num(args.get("sl")), _num(args.get("tp"))
        with self.lock:
            ids = [a for a in args.get("accounts") or [] if a in self.rt]
            if not ids:
                raise ApiError("Select at least one account")
            sent = 0
            for acc_id in ids:
                rt = self.rt[acc_id]
                label = f"{symbol} {'BUY' if side == 'buy' else 'SELL'}"
                if not rt["online"]:
                    self.log("error", f"{self._name(acc_id)}: {label} "
                                      f"not sent: account is not connected")
                    continue
                sym = resolve_symbol(symbol, rt["symset"])
                if sym is None:
                    self.log("error", f"{self._name(acc_id)}: {symbol} not found "
                                      f"on this account")
                    continue
                self._send(acc_id, {
                    "kind": "open", "symbol": sym, "side": side,
                    "volume": volume, "sl": sl, "tp": tp, "comment": "CopyDeck",
                    "force_min": False}, self._report(acc_id, label))
                sent += 1
            return {"sent": sent, "total": len(ids)}

    def api_close_position(self, args):
        with self.lock:
            self._acc(args["account"])
            self._send(args["account"],
                       {"kind": "close", "ticket": int(args["ticket"])},
                       self._report(args["account"],
                                    f"#{args['ticket']} close"))
        return {}

    def api_close_all(self, args):
        with self.lock:
            ids = args.get("accounts") or list(self.rt)
            n = 0
            for acc_id in ids:
                snap = self._snap(acc_id)
                for p in (snap["positions"] if snap else []):
                    self._send(acc_id, {"kind": "close", "ticket": p["ticket"]},
                               self._report(acc_id, f"{p['symbol']} "
                                                    f"#{p['ticket']} close"))
                    n += 1
            return {"sent": n}

    def api_cancel_order(self, args):
        with self.lock:
            self._acc(args["account"])
            self._send(args["account"],
                       {"kind": "cancel_order", "ticket": int(args["ticket"])},
                       self._report(args["account"],
                                    f"cancel pending order #{args['ticket']}"))
        return {}

    def api_clear_logs(self, args):
        with self.lock:
            self.logs.clear()
        return {}


# ====================================================================== HTTP
def _ui_file():
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "copydeck", "ui", "index.html")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui",
                        "index.html")


def serve(app: App, port=0, token=None):
    """Start the local UI server. Returns (server, url)."""
    token = token or secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _reply(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.split("?")[0] != "/" or f"k={token}" not in self.path:
                return self._reply(404, b"not found", "text/plain")
            with open(_ui_file(), "r", encoding="utf-8") as f:
                html = f.read().replace("__TOKEN__", token)
            self._reply(200, html.encode("utf-8"), "text/html; charset=utf-8")

        def do_POST(self):
            # The token keeps other local programs and web pages out.
            if self.path != "/api" or not secrets.compare_digest(
                    self.headers.get("X-Token", ""), token):
                return self._reply(403, b"forbidden", "text/plain")
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                fn = getattr(app, "api_" + str(req.get("method")), None)
                if fn is None:
                    raise ApiError("Unknown action")
                out = {"ok": True, "result": fn(req.get("args") or {})}
            except ApiError as e:
                out = {"ok": False, "error": str(e)}
            except Exception as e:
                app.log("error", f"Internal error: {e!r}")
                out = {"ok": False, "error": f"Unexpected error: {e}"}
            self._reply(200, json.dumps(out).encode("utf-8"),
                        "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/?k={token}"
