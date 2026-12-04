"""Account drivers. Each runs inside its own worker process.

Both drivers expose the same surface:
    connect(), snapshot(), symbols(), execute(cmd), disconnect(), shutdown()
Snapshots and command results are plain dicts so they can cross processes.
"""
import math
import os
import random
import time

from . import MAGIC, terminals

PENDING_TYPES = {"buy_limit": 2, "sell_limit": 3, "buy_stop": 4,
                 "sell_stop": 5, "buy_stop_limit": 6, "sell_stop_limit": 7}
PENDING_NAMES = {v: k for k, v in PENDING_TYPES.items()}


class DriverError(Exception):
    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal  # fatal: do not retry automatically (bad login…)


def floor_step(volume: float, step: float) -> float:
    if step <= 0:
        return volume
    n = math.floor(volume / step + 1e-7)
    return round(n * step, 8)


def make_driver(cfg, status):
    if cfg.get("type") == "sim":
        return SimDriver(cfg, status)
    return MT5Driver(cfg, status)


# =====================================================================  MT5
_RET_DONE = (10008, 10009, 10010)  # placed, done, done partial
_RET_REQUOTE = (10004, 10020, 10021)
_RET_INVALID_STOPS = 10016
_RET_NO_CHANGES = 10025
_RET_INVALID_FILL = 10030
_RET_TEXT = {
    10006: "order rejected", 10013: "invalid order", 10014: "invalid lot",
    10015: "invalid price", 10016: "invalid SL/TP", 10017: "trading disabled",
    10018: "market closed", 10019: "not enough money", 10024: "too many requests",
    10026: "algo trading disabled by server", 10027: "Algo Trading is off in the terminal",
    10031: "no connection to the server", 10033: "pending order limit reached",
    10034: "symbol volume limit reached", 10044: "only closing is allowed",
}
_INIT_TEXT = {
    -6: "Login failed: wrong login, password or server",
    -10005: "The terminal did not respond (timeout)",
    -10003: "The terminal could not be started",
    -10004: "Could not connect to the terminal",
}


class MT5Driver:
    HOLD_SECONDS = 3.0

    def __init__(self, cfg, status):
        self.cfg = cfg
        self.status = status
        self.mt5 = None
        self.exe = None
        self._prev_pos = {}
        self._prev_ord = {}
        self._missing = {}
        self._first = True
        self._login = None
        self._gave_up = False       # a given password was rejected once
        self.login_applied = False  # set after the given login succeeded

    # ---------------------------------------------------------- lifecycle
    def connect(self):
        import MetaTrader5 as mt5
        self.mt5 = mt5
        inst = self.cfg["inst_dir"]
        try:
            self.exe = terminals.prepare_instance(
                self.cfg["base_path"], inst, self.status)
        except OSError as e:
            raise DriverError(str(e), fatal=True)
        # Credentials are optional. They are applied once (when given or
        # changed); after that the terminal keeps whichever account the user
        # last logged in to inside it, exactly like a normal MT5.
        login_text = str(self.cfg.get("login") or "").strip()
        password = self.cfg.get("password") or ""
        server = (self.cfg.get("server") or "").strip()
        apply = bool(login_text and password and server) \
            and not self._gave_up and (
                self.cfg.get("apply_login", False)
                or not terminals.has_saved_account(inst))
        login = 0
        if apply:
            try:
                login = int(login_text)
            except ValueError:
                raise DriverError("The login must be a number", fatal=True)
        if self._first:
            self._first = False
            pids = terminals.find_pids(self.exe)
            if pids and not terminals._main_windows(pids):
                # Left over from a previous run that ended badly: it has no
                # window any more, so it can never be shown. Start fresh.
                terminals.kill(self.exe)
                time.sleep(1)
        started = time.time()
        try:
            if not terminals.find_pids(self.exe):
                try:
                    terminals.setup_mql5(inst, self.cfg["base_path"],
                                         bool(self.cfg.get("shared_ea")),
                                         self.status)
                except Exception:
                    pass  # the terminal still works with the stock MQL5 set
                self.status("Starting terminal…")
                # Started hidden; the app window picks it up and shows it.
                if apply:
                    ini = terminals.write_start_config(inst, login, password,
                                                       server)
                    terminals.launch(self.exe, hidden=True, config=ini)
                    # The file holds the password: delete it the moment the
                    # terminal has read it.
                    terminals.wait_start_config_read(inst, started)
                    terminals.remove_start_config(inst)
                else:
                    terminals.launch(self.exe, hidden=True)
                time.sleep(3)
            if apply:
                self.status("Logging in…")
                ok = mt5.initialize(path=self.exe, login=login,
                                    password=password, server=server,
                                    portable=True, timeout=120000)
            else:
                self.status("Waiting for the terminal…")
                ok = mt5.initialize(path=self.exe, portable=True, timeout=30000)
            if not ok:
                code, msg = mt5.last_error()
                mt5.shutdown()
                if not apply:
                    raise DriverError(
                        "Log in to an account inside the terminal (File › Login "
                        "or Open an Account); it connects by itself")
                reason = terminals.auth_failure(inst, started)
                if reason or code == -6:
                    # Never repeat a rejected password (brokers lock accounts):
                    # from here on just wait for a login made in the terminal.
                    self.cfg["apply_login"] = False
                    self._gave_up = True
                    detail = f" ({reason})" if reason else ""
                    raise DriverError(
                        _INIT_TEXT[-6] + detail + ". Correct the details or "
                        "log in inside the terminal")
                raise DriverError(_INIT_TEXT.get(code, f"{msg} ({code})"))
        finally:
            terminals.remove_start_config(inst)
        if apply:
            self.cfg["apply_login"] = False
            self.login_applied = True
        self._prev_pos, self._prev_ord, self._missing = {}, {}, {}
        self._login = None

    def disconnect(self):
        if self.mt5 is not None:
            try:
                self.mt5.shutdown()
            except Exception:
                pass

    def shutdown(self):
        self.disconnect()
        if self.exe:
            terminals.close(self.exe)

    # ---------------------------------------------------------- reading
    def symbols(self):
        syms = self.mt5.symbols_get()
        return [s.name for s in syms] if syms else []

    def snapshot(self):
        mt5 = self.mt5
        ti, ai = mt5.terminal_info(), mt5.account_info()
        if ti is None or ai is None:
            raise DriverError("Lost connection to the terminal")
        pos, ords = mt5.positions_get(), mt5.orders_get()
        if pos is None or ords is None:
            raise DriverError("Could not read data from the terminal")
        if ai.login != self._login:
            # The user switched accounts inside the terminal: nothing from
            # the previous account may be carried over.
            self._login = ai.login
            self._prev_pos, self._prev_ord, self._missing = {}, {}, {}
        now = time.time()
        cur_pos = {p.ticket: self._pos(p) for p in pos}
        cur_ord = {o.ticket: self._ord(o) for o in ords}
        self._hold(cur_pos, self._prev_pos, "p", now)
        self._hold(cur_ord, self._prev_ord, "o", now)
        self._prev_pos, self._prev_ord = cur_pos, cur_ord
        return {
            "connected": bool(ti.connected),
            "trade_allowed": bool(ti.trade_allowed and ai.trade_allowed),
            "account": {
                "login": ai.login, "name": ai.name, "server": ai.server,
                "currency": ai.currency, "balance": ai.balance,
                "equity": ai.equity, "margin": ai.margin,
                "margin_free": ai.margin_free, "profit": ai.profit,
                "leverage": ai.leverage, "hedging": ai.margin_mode == 2,
            },
            "positions": list(cur_pos.values()),
            "orders": list(cur_ord.values()),
        }

    def _hold(self, cur, prev, kind, now):
        """Keep reporting a vanished position/order until the trade history
        confirms it is really gone (or a short timeout passes). This protects
        the copier from closing trades because of a momentary empty read."""
        for key in [k for k in self._missing if k[0] == kind and k[1] in cur]:
            self._missing.pop(key, None)  # it came back for real
        for t, old in prev.items():
            if t in cur:
                continue
            first = self._missing.setdefault((kind, t), now)
            if now - first < self.HOLD_SECONDS and not self._confirmed(kind, t):
                cur[t] = old
            else:
                self._missing.pop((kind, t), None)

    def _confirmed(self, kind, ticket) -> bool:
        try:
            if kind == "p":
                deals = self.mt5.history_deals_get(position=ticket)
                return bool(deals) and any(d.entry in (1, 2, 3) for d in deals)
            return bool(self.mt5.history_orders_get(ticket=ticket))
        except Exception:
            return False

    @staticmethod
    def _pos(p):
        return {"ticket": p.ticket, "symbol": p.symbol,
                "side": "buy" if p.type == 0 else "sell", "volume": p.volume,
                "price_open": p.price_open, "price_current": p.price_current,
                "sl": p.sl, "tp": p.tp, "profit": p.profit, "swap": p.swap,
                "time": p.time, "magic": p.magic, "comment": p.comment}

    @staticmethod
    def _ord(o):
        return {"ticket": o.ticket, "symbol": o.symbol,
                "otype": PENDING_NAMES.get(o.type, str(o.type)),
                "volume": o.volume_current, "price": o.price_open,
                "sl": o.sl, "tp": o.tp, "stoplimit": o.price_stoplimit,
                "time": o.time_setup, "magic": o.magic, "comment": o.comment}

    # ---------------------------------------------------------- trading
    def execute(self, cmd):
        handler = getattr(self, "_do_" + cmd["kind"], None)
        if handler is None:
            raise DriverError(f"bilinmeyen komut: {cmd['kind']}")
        return handler(cmd)

    def _sym(self, name):
        mt5 = self.mt5
        info = mt5.symbol_info(name)
        if info is None:
            raise DriverError(f"symbol not found: {name}")
        if not info.visible:
            mt5.symbol_select(name, True)
            info = mt5.symbol_info(name) or info
        return info

    def _tick(self, name):
        for _ in range(10):
            tick = self.mt5.symbol_info_tick(name)
            if tick is not None and tick.ask > 0 and tick.bid > 0:
                return tick
            time.sleep(0.05)
        raise DriverError(f"no price available for {name}")

    @staticmethod
    def _norm_volume(info, raw, force_min=True):
        vol = floor_step(raw, info.volume_step)
        if vol < info.volume_min - 1e-9:
            if not force_min:
                raise DriverError(
                    f"lot ({raw:.4f}) is below the minimum ({info.volume_min})")
            vol = info.volume_min
        if info.volume_max > 0:
            vol = min(vol, info.volume_max)
        return vol

    def _send(self, req, info):
        """order_send with the filling mode the symbol accepts."""
        mt5 = self.mt5
        fm = getattr(info, "filling_mode", 0)
        order = []
        if fm & 1:
            order.append(mt5.ORDER_FILLING_FOK)
        if fm & 2:
            order.append(mt5.ORDER_FILLING_IOC)
        for f in (mt5.ORDER_FILLING_RETURN, mt5.ORDER_FILLING_IOC,
                  mt5.ORDER_FILLING_FOK):
            if f not in order:
                order.append(f)
        res = None
        for f in order:
            req["type_filling"] = f
            res = mt5.order_send(req)
            if res is None:
                code, msg = mt5.last_error()
                raise DriverError(f"order could not be sent: {msg} ({code})")
            if res.retcode != _RET_INVALID_FILL:
                break
        return res

    @staticmethod
    def _fail(res):
        text = _RET_TEXT.get(res.retcode) or res.comment or "error"
        return {"ok": False, "error": f"{text} ({res.retcode})",
                "retcode": res.retcode}

    def _deal(self, req, info, buy):
        """Send a market deal, refreshing the price on requotes."""
        res = None
        for _ in range(3):
            tick = self._tick(req["symbol"])
            req["price"] = tick.ask if buy else tick.bid
            res = self._send(req, info)
            if res.retcode not in _RET_REQUOTE:
                break
        return res

    def _do_open(self, c):
        mt5 = self.mt5
        sym = c["symbol"]
        info = self._sym(sym)
        vol = self._norm_volume(info, c["volume"], c.get("force_min", True))
        buy = c["side"] == "buy"
        ref, max_dev = c.get("ref_price"), c.get("max_dev_points")
        if ref and max_dev and info.point > 0:
            tick = self._tick(sym)
            dev = abs((tick.ask if buy else tick.bid) - ref) / info.point
            if dev > max_dev:
                return {"ok": False, "error":
                        f"price deviation too high ({dev:.0f} points)"}
        comment = (c.get("comment") or "")[:31]
        req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": sym, "volume": vol,
               "type": mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
               "deviation": int(c.get("deviation", 30)), "magic": MAGIC,
               "comment": comment, "type_time": mt5.ORDER_TIME_GTC}
        sl, tp = c.get("sl") or 0.0, c.get("tp") or 0.0
        if sl:
            req["sl"] = round(sl, info.digits)
        if tp:
            req["tp"] = round(tp, info.digits)
        res = self._deal(req, info, buy)
        warn = None
        if res.retcode == _RET_INVALID_STOPS and (sl or tp):
            req.pop("sl", None)
            req.pop("tp", None)
            res = self._deal(req, info, buy)
            warn = "The broker rejected the SL/TP; the trade was opened without them"
        if res.retcode not in _RET_DONE:
            return self._fail(res)
        out = {"ok": True, "ticket": self._find_position(res, sym, comment),
               "volume": res.volume or vol, "price": res.price}
        if warn:
            out["warning"] = warn
        return out

    def _find_position(self, res, sym, comment):
        mt5 = self.mt5
        for _ in range(15):
            if res.order and mt5.positions_get(ticket=res.order):
                return res.order
            ps = mt5.positions_get(symbol=sym) or ()
            if comment:
                match = [p for p in ps if p.comment == comment]
                if match:
                    return max(match, key=lambda p: p.time_msc).ticket
            if len(ps) == 1:
                return ps[0].ticket  # netting account
            time.sleep(0.02)
        return res.order

    def _do_close(self, c):
        mt5 = self.mt5
        ps = mt5.positions_get(ticket=int(c["ticket"]))
        if not ps:
            return {"ok": True, "gone": True}
        p = ps[0]
        info = self._sym(p.symbol)
        frac = float(c.get("fraction", 1.0))
        if frac >= 0.999:
            vol = p.volume
        else:
            vol = floor_step(p.volume * frac, info.volume_step)
            if vol < info.volume_min - 1e-9:
                return {"ok": True, "skipped": True}
            vol = min(vol, p.volume)
        buy = p.type == 1  # closing a sell means buying
        req = {"action": mt5.TRADE_ACTION_DEAL, "position": p.ticket,
               "symbol": p.symbol, "volume": vol,
               "type": mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
               "deviation": int(c.get("deviation", 50)), "magic": MAGIC,
               "comment": (c.get("comment") or "")[:31],
               "type_time": mt5.ORDER_TIME_GTC}
        res = self._deal(req, info, buy)
        if res.retcode not in _RET_DONE:
            return self._fail(res)
        return {"ok": True, "volume": vol, "price": res.price}

    def _do_modify(self, c):
        mt5 = self.mt5
        ps = mt5.positions_get(ticket=int(c["ticket"]))
        if not ps:
            return {"ok": True, "gone": True}
        p = ps[0]
        info = self._sym(p.symbol)
        req = {"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket,
               "symbol": p.symbol,
               "sl": round(c.get("sl") or 0.0, info.digits),
               "tp": round(c.get("tp") or 0.0, info.digits)}
        res = mt5.order_send(req)
        if res is None:
            code, msg = mt5.last_error()
            raise DriverError(f"order could not be sent: {msg} ({code})")
        if res.retcode in _RET_DONE or res.retcode == _RET_NO_CHANGES:
            return {"ok": True}
        return self._fail(res)

    def _do_pending(self, c):
        mt5 = self.mt5
        sym = c["symbol"]
        info = self._sym(sym)
        vol = self._norm_volume(info, c["volume"], c.get("force_min", True))
        req = {"action": mt5.TRADE_ACTION_PENDING, "symbol": sym,
               "volume": vol, "type": PENDING_TYPES[c["otype"]],
               "price": round(c["price"], info.digits), "magic": MAGIC,
               "comment": (c.get("comment") or "")[:31],
               "type_time": mt5.ORDER_TIME_GTC}
        for key in ("sl", "tp", "stoplimit"):
            if c.get(key):
                req[key] = round(c[key], info.digits)
        res = self._send(req, info)
        if res.retcode not in _RET_DONE:
            return self._fail(res)
        return {"ok": True, "ticket": res.order, "volume": vol}

    def _do_modify_order(self, c):
        mt5 = self.mt5
        os_ = mt5.orders_get(ticket=int(c["ticket"]))
        if not os_:
            return {"ok": False, "gone": True, "error": "order not found"}
        o = os_[0]
        info = self._sym(o.symbol)
        req = {"action": mt5.TRADE_ACTION_MODIFY, "order": o.ticket,
               "symbol": o.symbol, "price": round(c["price"], info.digits),
               "sl": round(c.get("sl") or 0.0, info.digits),
               "tp": round(c.get("tp") or 0.0, info.digits),
               "type_time": mt5.ORDER_TIME_GTC}
        if c.get("stoplimit"):
            req["stoplimit"] = round(c["stoplimit"], info.digits)
        res = mt5.order_send(req)
        if res is None:
            code, msg = mt5.last_error()
            raise DriverError(f"order could not be sent: {msg} ({code})")
        if res.retcode in _RET_DONE or res.retcode == _RET_NO_CHANGES:
            return {"ok": True}
        return self._fail(res)

    def _do_cancel_order(self, c):
        mt5 = self.mt5
        if not mt5.orders_get(ticket=int(c["ticket"])):
            return {"ok": True, "gone": True}
        res = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE,
                              "order": int(c["ticket"])})
        if res is None:
            code, msg = mt5.last_error()
            raise DriverError(f"order could not be sent: {msg} ({code})")
        if res.retcode not in _RET_DONE:
            return self._fail(res)
        return {"ok": True}


# =====================================================================  SIM
class SimDriver:
    """A tiny in-memory broker. Used by the test-suite and by the app's
    practice mode so the interface can be tried without a real account."""

    SPECS = {  # name: (price, digits, contract size)
        "EURUSD": (1.08500, 5, 100000), "GBPUSD": (1.27000, 5, 100000),
        "USDJPY": (151.200, 3, 100000), "XAUUSD": (2650.00, 2, 100),
        "BTCUSD": (97000.00, 2, 1), "US30": (44500.0, 1, 1),
    }
    VOL_MIN, VOL_STEP, VOL_MAX = 0.01, 0.01, 100.0

    def __init__(self, cfg, status=lambda t: None):
        self.cfg = cfg
        self.suffix = cfg.get("sim_suffix", "")
        self.balance = float(cfg.get("sim_balance", 10000))
        self.frozen = bool(cfg.get("sim_frozen", False))
        seed = sum(ord(ch) for ch in str(cfg.get("id", "sim")))
        self._rng = random.Random(seed)
        self._ticket = 100000 + (seed % 800) * 1000
        self.prices = {n + self.suffix: s[0] for n, s in self.SPECS.items()}
        self.positions = {}
        self.orders = {}
        self.connected = True

    def connect(self):
        if self.cfg.get("sim_fail"):
            raise DriverError(self.cfg["sim_fail"], fatal=True)

    def disconnect(self):
        pass

    def shutdown(self):
        pass

    def show(self, visible):
        pass

    def symbols(self):
        return list(self.prices)

    def _spec(self, sym):
        if sym not in self.prices:
            raise DriverError(f"symbol not found: {sym}")
        base = sym[:len(sym) - len(self.suffix)] if self.suffix else sym
        return self.SPECS[base]

    def _point(self, sym):
        return 10 ** -self._spec(sym)[1]

    def _bid_ask(self, sym):
        mid, half = self.prices[sym], self._point(sym) * 5
        return mid - half, mid + half

    def set_price(self, sym, price):
        self.prices[sym] = price
        self._fill_pending()

    def _next(self):
        self._ticket += 1
        return self._ticket

    def _profit(self, p):
        bid, ask = self._bid_ask(p["symbol"])
        cur = bid if p["side"] == "buy" else ask
        diff = cur - p["price_open"] if p["side"] == "buy" else p["price_open"] - cur
        value = diff * p["volume"] * self._spec(p["symbol"])[2]
        if p["symbol"].startswith("USD"):
            value /= cur
        return cur, round(value, 2)

    def _fill_pending(self):
        for t, o in list(self.orders.items()):
            bid, ask = self._bid_ask(o["symbol"])
            kind, price = o["otype"], o["price"]
            hit = ((kind == "buy_limit" and ask <= price) or
                   (kind == "sell_limit" and bid >= price) or
                   (kind == "buy_stop" and ask >= price) or
                   (kind == "sell_stop" and bid <= price))
            if hit:
                del self.orders[t]
                self.positions[t] = {
                    "ticket": t, "symbol": o["symbol"],
                    "side": "buy" if kind.startswith("buy") else "sell",
                    "volume": o["volume"], "price_open": price,
                    "sl": o["sl"], "tp": o["tp"], "time": int(time.time()),
                    "magic": o["magic"], "comment": o["comment"], "swap": 0.0}

    def _check_stops(self):
        for t, p in list(self.positions.items()):
            bid, ask = self._bid_ask(p["symbol"])
            if p["side"] == "buy":
                hit = (p["sl"] and bid <= p["sl"]) or (p["tp"] and bid >= p["tp"])
            else:
                hit = (p["sl"] and ask >= p["sl"]) or (p["tp"] and ask <= p["tp"])
            if hit:
                self.balance += self._profit(p)[1]
                del self.positions[t]

    def snapshot(self):
        if not self.frozen:
            for sym in self.prices:
                self.prices[sym] *= 1 + self._rng.gauss(0, 0.00004)
        self._fill_pending()
        self._check_stops()
        positions, total = [], 0.0
        for p in self.positions.values():
            cur, profit = self._profit(p)
            total += profit
            positions.append(dict(p, price_current=cur, profit=profit))
        return {
            "connected": self.connected, "trade_allowed": True,
            "account": {
                "login": self.cfg.get("login", 0),
                "name": self.cfg.get("name", "Sim"),
                "server": "Simulation", "currency": "USD",
                "balance": round(self.balance, 2),
                "equity": round(self.balance + total, 2), "margin": 0.0,
                "margin_free": round(self.balance + total, 2),
                "profit": round(total, 2), "leverage": 100, "hedging": True},
            "positions": positions,
            "orders": [dict(o) for o in self.orders.values()],
        }

    def execute(self, cmd):
        handler = getattr(self, "_do_" + cmd["kind"], None)
        if handler is None:
            raise DriverError(f"bilinmeyen komut: {cmd['kind']}")
        return handler(cmd)

    def _norm_volume(self, raw, force_min=True):
        vol = floor_step(raw, self.VOL_STEP)
        if vol < self.VOL_MIN - 1e-9:
            if not force_min:
                raise DriverError(
                    f"lot ({raw:.4f}) is below the minimum ({self.VOL_MIN})")
            vol = self.VOL_MIN
        return min(vol, self.VOL_MAX)

    def _do_open(self, c):
        sym = c["symbol"]
        self._spec(sym)
        vol = self._norm_volume(c["volume"], c.get("force_min", True))
        bid, ask = self._bid_ask(sym)
        price = ask if c["side"] == "buy" else bid
        ref, max_dev = c.get("ref_price"), c.get("max_dev_points")
        if ref and max_dev and abs(price - ref) / self._point(sym) > max_dev:
            return {"ok": False, "error": "price deviation too high"}
        t = self._next()
        self.positions[t] = {
            "ticket": t, "symbol": sym, "side": c["side"], "volume": vol,
            "price_open": price, "sl": c.get("sl") or 0.0,
            "tp": c.get("tp") or 0.0, "time": int(time.time()),
            "magic": MAGIC, "comment": c.get("comment") or "", "swap": 0.0}
        return {"ok": True, "ticket": t, "volume": vol, "price": price}

    def _do_close(self, c):
        p = self.positions.get(int(c["ticket"]))
        if p is None:
            return {"ok": True, "gone": True}
        frac = float(c.get("fraction", 1.0))
        if frac >= 0.999:
            vol = p["volume"]
        else:
            vol = floor_step(p["volume"] * frac, self.VOL_STEP)
            if vol < self.VOL_MIN - 1e-9:
                return {"ok": True, "skipped": True}
        cur, profit = self._profit(p)
        self.balance += profit * (vol / p["volume"])
        p["volume"] = round(p["volume"] - vol, 8)
        if p["volume"] < self.VOL_MIN - 1e-9:
            del self.positions[p["ticket"]]
        return {"ok": True, "volume": vol, "price": cur}

    def _do_modify(self, c):
        p = self.positions.get(int(c["ticket"]))
        if p is None:
            return {"ok": True, "gone": True}
        p["sl"], p["tp"] = c.get("sl") or 0.0, c.get("tp") or 0.0
        return {"ok": True}

    def _do_pending(self, c):
        sym = c["symbol"]
        self._spec(sym)
        vol = self._norm_volume(c["volume"], c.get("force_min", True))
        t = self._next()
        self.orders[t] = {
            "ticket": t, "symbol": sym, "otype": c["otype"], "volume": vol,
            "price": c["price"], "sl": c.get("sl") or 0.0,
            "tp": c.get("tp") or 0.0, "stoplimit": c.get("stoplimit") or 0.0,
            "time": int(time.time()), "magic": MAGIC,
            "comment": c.get("comment") or ""}
        return {"ok": True, "ticket": t, "volume": vol}

    def _do_modify_order(self, c):
        o = self.orders.get(int(c["ticket"]))
        if o is None:
            return {"ok": False, "gone": True, "error": "order not found"}
        o["price"] = c["price"]
        o["sl"], o["tp"] = c.get("sl") or 0.0, c.get("tp") or 0.0
        o["stoplimit"] = c.get("stoplimit") or 0.0
        return {"ok": True}

    def _do_cancel_order(self, c):
        if self.orders.pop(int(c["ticket"]), None) is None:
            return {"ok": True, "gone": True}
        return {"ok": True}
