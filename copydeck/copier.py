"""Copy engine: mirrors a source account's trades onto a target account.

The engine is pure logic. It reads account snapshots through callbacks and
issues commands through `send(account_id, cmd, callback)`; the callback is
invoked later with the command result. All calls happen on one thread.

Per link it keeps two maps (persisted by the app):
    pos[master_ticket] = {state, slave:[tickets], mvol, sl, tp, busy, ts, fail}
    ord[master_ticket] = {state, slave:ticket,  price, sl, tp, stoplimit, busy}
states: opening | open | ignored | failed | detached
"""
import re
import time

GRACE = 2.0        # seconds a fresh mapping is trusted over the snapshot
FILL_WAIT = 3.0    # how long to wait for a target pending order to fill


def core(name: str) -> str:
    """Broker-independent part of a symbol name: EURUSD.m / EURUSDm -> EURUSD."""
    parts = re.sub(r"[^A-Za-z0-9]+", " ", name).split()
    if not parts:
        return name.upper()
    first = parts[0]
    return (re.sub(r"[a-z]+$", "", first) or first).upper()


def resolve_symbol(name: str, target_symbols, explicit=None):
    """Find the target account's name for a source symbol, or None."""
    explicit = explicit or {}
    if name in explicit:
        return explicit[name]
    c = core(name)
    for k, v in explicit.items():
        if core(k) == c:
            return v
    if not target_symbols:
        return name
    if name in target_symbols:
        return name
    matches = [s for s in target_symbols if core(s) == c]
    if not matches:
        return None
    return min(matches, key=len)


def _diff(a, b) -> bool:
    return abs((a or 0.0) - (b or 0.0)) > 1e-9


class Copier:
    def __init__(self, send, log, snapshot, symbols, name=lambda a: a,
                 now=time.time):
        self._send = send
        self._log = log
        self._snapshot = snapshot
        self._symbols = symbols
        self._name = name
        self._now = now
        self.links = {}
        self.state = {}
        self.primed = set()
        self.enabled = True
        self.dirty = False

    # ------------------------------------------------------------ links
    def set_link(self, link: dict):
        lid = link["id"]
        old = self.links.get(lid)
        self.links[lid] = link
        self.state.setdefault(lid, {"pos": {}, "ord": {}})
        if old is None or not old.get("enabled") or \
                old.get("source") != link["source"] or \
                old.get("target") != link["target"]:
            self.primed.discard(lid)

    def remove_link(self, lid):
        self.links.pop(lid, None)
        self.state.pop(lid, None)
        self.primed.discard(lid)
        self.dirty = True

    def would_cycle(self, source, target, ignore=None) -> bool:
        """True if adding source->target would let trades loop back."""
        if source == target:
            return True
        edges = {}
        for lid, l in self.links.items():
            if lid != ignore:
                edges.setdefault(l["source"], set()).add(l["target"])
        stack, seen = [target], set()
        while stack:
            a = stack.pop()
            if a == source:
                return True
            if a in seen:
                continue
            seen.add(a)
            stack.extend(edges.get(a, ()))
        return False

    def unprime(self, acc_id=None):
        """Forget what is 'already known' so the next pass re-syncs. Called
        when an account (re)connects or copying is switched back on."""
        for lid, l in self.links.items():
            if acc_id is None or acc_id in (l["source"], l["target"]):
                self.primed.discard(lid)

    def forget(self, acc_id):
        """The account behind acc_id changed: its old tickets mean nothing
        now. Drop the mappings of its links without touching any trade."""
        for lid, l in self.links.items():
            if acc_id in (l["source"], l["target"]):
                self.state[lid] = {"pos": {}, "ord": {}}
                self.primed.discard(lid)
                self.dirty = True

    def load_state(self, saved: dict):
        for lid, st in (saved or {}).items():
            if lid in self.links:
                for kind in ("pos", "ord"):
                    for e in st.get(kind, {}).values():
                        e["busy"] = False  # nothing is in flight after a restart
                        if e.get("state") == "opening":
                            e["state"] = "failed"
                self.state[lid] = {"pos": st.get("pos", {}),
                                   "ord": st.get("ord", {})}

    def open_count(self, lid) -> int:
        st = self.state.get(lid)
        if not st:
            return 0
        return sum(1 for e in st["pos"].values() if e.get("state") == "open")

    # ------------------------------------------------------------ helpers
    def _label(self, link):
        return f"{self._name(link['source'])} → {self._name(link['target'])}"

    def _info(self, link, text):
        self._log("info", f"[{self._label(link)}] {text}")

    def _warn(self, link, text):
        self._log("warn", f"[{self._label(link)}] {text}")

    def _err(self, link, text):
        self._log("error", f"[{self._label(link)}] {text}")

    def _scale(self, link, mvol, m, s):
        mode = link.get("mode", "multiplier")
        val = float(link.get("value") or 1.0)
        if mode == "fixed":
            vol = val
        elif mode == "balance":
            me = m["account"]["equity"]
            vol = mvol * (s["account"]["equity"] / me if me > 0 else 0) * val
        else:
            vol = mvol * val
        mx = float(link.get("max_lot") or 0)
        if mx > 0:
            vol = min(vol, mx)
        return vol

    def _allowed(self, link, symbol) -> bool:
        raw = (link.get("symbols") or "").strip()
        if not raw:
            return True
        allow = {core(x) for x in re.split(r"[,;\s]+", raw) if x}
        return core(symbol) in allow

    def _resolve(self, link, symbol):
        return resolve_symbol(symbol, self._symbols(link["target"]),
                              link.get("symbol_map"))

    def _live(self, lid, kind, key, e) -> bool:
        st = self.state.get(lid)
        return bool(st) and st[kind].get(key) is e

    # ------------------------------------------------------------ driving
    def on_account(self, acc_id):
        if not self.enabled:
            return
        for lid, l in list(self.links.items()):
            if l.get("enabled") and acc_id in (l["source"], l["target"]):
                self.process(lid)

    def process(self, lid):
        link = self.links.get(lid)
        if not link or not link.get("enabled") or not self.enabled:
            return
        m, s = self._snapshot(link["source"]), self._snapshot(link["target"])
        if not m or not s or not m.get("connected") or not s.get("connected"):
            return
        st = self.state.setdefault(lid, {"pos": {}, "ord": {}})
        now = self._now()
        mpos = {str(p["ticket"]): p for p in m["positions"]}
        mord = {str(o["ticket"]): o for o in m["orders"]}
        spos = {p["ticket"]: p for p in s["positions"]}
        sord = {o["ticket"]: o for o in s["orders"]}

        if lid not in self.primed:
            # Trades that existed before the link became active are left alone.
            for t in mpos:
                if t not in st["pos"] and t not in st["ord"]:
                    st["pos"][t] = {"state": "ignored"}
            for t in mord:
                if t not in st["ord"]:
                    st["ord"][t] = {"state": "ignored"}
            self.primed.add(lid)
            self.dirty = True

        self._orders(lid, link, st, m, s, mpos, mord, spos, sord, now)
        self._positions(lid, link, st, m, s, mpos, spos, now)

    # ------------------------------------------------------------ pending
    def _orders(self, lid, link, st, m, s, mpos, mord, spos, sord, now):
        target = link["target"]
        if link.get("copy_pending", True):
            for t, o in mord.items():
                e = st["ord"].get(t)
                if e is None:
                    self._place_pending(lid, link, st, t, o, m, s, now)
                elif e.get("state") == "open" and not e.get("busy") \
                        and e.get("slave"):
                    if _diff(o["price"], e["price"]) or _diff(o["sl"], e["sl"]) \
                            or _diff(o["tp"], e["tp"]) \
                            or _diff(o.get("stoplimit"), e.get("stoplimit")):
                        self._modify_pending(lid, link, t, e, o)

        for t, e in list(st["ord"].items()):
            if t in mord or e.get("busy"):
                continue
            filled = t in mpos and t not in st["pos"]
            if e.get("state") != "open" or not e.get("slave"):
                del st["ord"][t]
                if filled:
                    st["pos"][t] = {"state": "ignored"}
                self.dirty = True
                continue
            slave = e["slave"]
            fresh = now - e.get("ts", 0) < GRACE
            if filled:
                if slave in spos:
                    st["pos"][t] = {
                        "state": "open", "slave": [slave], "busy": False,
                        "mvol": mpos[t]["volume"], "sl": e["sl"], "tp": e["tp"],
                        "ts": now, "fail": 0}
                    del st["ord"][t]
                    self.dirty = True
                    self._info(link, f"bekleyen emir gerçekleşti: "
                                     f"{mpos[t]['symbol']} #{slave}")
                elif slave in sord or fresh:
                    wait = e.setdefault("fill_wait", now)
                    if now - wait > FILL_WAIT:
                        # Target never filled: drop its order and let the
                        # position be copied at market on the next pass.
                        self._cancel_pending(lid, link, t, e, slave, None)
                else:
                    st["pos"][t] = {"state": "ignored"}
                    del st["ord"][t]
                    self.dirty = True
            else:
                if slave in sord or fresh:
                    self._cancel_pending(lid, link, t, e, slave, "iptal edildi")
                elif slave in spos:
                    # Source order filled and closed between two reads.
                    e["busy"] = True

                    def done(res, e=e, t=t):
                        if self._live(lid, "ord", t, e):
                            del self.state[lid]["ord"][t]
                            self.dirty = True
                    self._send(target, {"kind": "close", "ticket": slave,
                                        "comment": f"CD:{t}"}, done)
                else:
                    del st["ord"][t]
                    self.dirty = True

    def _place_pending(self, lid, link, st, t, o, m, s, now):
        if not self._allowed(link, o["symbol"]):
            st["ord"][t] = {"state": "ignored"}
            return
        sym = self._resolve(link, o["symbol"])
        if sym is None:
            st["ord"][t] = {"state": "failed"}
            self._err(link, f"{o['symbol']} hedef hesapta bulunamadı")
            return
        sltp = link.get("copy_sltp", True)
        e = {"state": "opening", "busy": True, "slave": None,
             "price": o["price"], "sl": o["sl"] if sltp else 0.0,
             "tp": o["tp"] if sltp else 0.0,
             "stoplimit": o.get("stoplimit") or 0.0, "ts": now}
        st["ord"][t] = e
        self.dirty = True

        def done(res):
            if not self._live(lid, "ord", t, e):
                return
            e["busy"] = False
            e["ts"] = self._now()
            self.dirty = True
            if res.get("ok"):
                e["state"], e["slave"] = "open", res["ticket"]
                self._info(link, f"bekleyen emir kopyalandı: {sym} "
                                 f"{o['otype']} {res.get('volume')} lot")
            else:
                e["state"] = "failed"
                self._err(link, f"bekleyen emir kopyalanamadı ({sym}): "
                                f"{res.get('error')}")
        self._send(link["target"], {
            "kind": "pending", "symbol": sym, "otype": o["otype"],
            "volume": self._scale(link, o["volume"], m, s),
            "price": o["price"], "sl": e["sl"], "tp": e["tp"],
            "stoplimit": e["stoplimit"], "comment": f"CD:{t}",
            "force_min": link.get("force_min", True)}, done)

    def _modify_pending(self, lid, link, t, e, o):
        sltp = link.get("copy_sltp", True)
        new = {"price": o["price"], "sl": o["sl"] if sltp else 0.0,
               "tp": o["tp"] if sltp else 0.0,
               "stoplimit": o.get("stoplimit") or 0.0}
        e["busy"] = True

        def done(res):
            if not self._live(lid, "ord", t, e):
                return
            e["busy"] = False
            self.dirty = True
            if res.get("ok") or e.get("fail", 0) >= 2:
                e.update(new)
                e["fail"] = 0
                if not res.get("ok"):
                    self._err(link, f"bekleyen emir güncellenemedi: "
                                    f"{res.get('error')}")
            else:
                e["fail"] = e.get("fail", 0) + 1
        self._send(link["target"], dict(new, kind="modify_order",
                                        ticket=e["slave"]), done)

    def _cancel_pending(self, lid, link, t, e, slave, note):
        e["busy"] = True

        def done(res):
            if not self._live(lid, "ord", t, e):
                return
            e["busy"] = False
            self.dirty = True
            if res.get("ok"):
                del self.state[lid]["ord"][t]
                if note:
                    self._info(link, f"bekleyen emir {note} #{slave}")
            else:
                e["fail"] = e.get("fail", 0) + 1
                if e["fail"] >= 5:
                    del self.state[lid]["ord"][t]
                    self._err(link, f"bekleyen emir #{slave} iptal edilemedi: "
                                    f"{res.get('error')} — elle iptal edin")
        self._send(link["target"], {"kind": "cancel_order", "ticket": slave},
                   done)

    # ------------------------------------------------------------ positions
    def _positions(self, lid, link, st, m, s, mpos, spos, now):
        for t, p in mpos.items():
            if t in st["ord"]:
                continue  # a pending-order fill is still being resolved
            e = st["pos"].get(t)
            if e is None:
                self._open(lid, link, st, t, p, m, s, now)
                continue
            if e.get("state") != "open" or e.get("busy"):
                continue
            alive = self._alive(e, spos, now)
            if not alive:
                e["state"] = "detached"
                self.dirty = True
                self._warn(link, f"{p['symbol']} hedef hesapta kapanmış; "
                                 f"bu işlem artık takip edilmiyor")
                continue
            e["slave"] = alive
            if p["volume"] < e["mvol"] - 1e-9:
                self._partial(lid, link, t, e, p, alive)
            elif p["volume"] > e["mvol"] + 1e-9:
                self._increase(lid, link, t, e, p, m, s)
            elif link.get("copy_sltp", True) and \
                    (_diff(p["sl"], e.get("sl")) or _diff(p["tp"], e.get("tp"))):
                self._sltp(lid, link, t, e, p, alive)

        for t, e in list(st["pos"].items()):
            if t in mpos or e.get("busy"):
                continue
            if e.get("state") != "open":
                del st["pos"][t]
                self.dirty = True
                continue
            if e.get("retry_at", 0) > now:
                continue
            alive = self._alive(e, spos, now)
            if not alive:
                del st["pos"][t]
                self.dirty = True
                continue
            self._close(lid, link, t, e, alive)

    @staticmethod
    def _alive(e, spos, now):
        if now - e.get("ts", 0) < GRACE:
            return list(e["slave"])
        return [x for x in e["slave"] if x in spos]

    def _open(self, lid, link, st, t, p, m, s, now):
        self.dirty = True
        if not self._allowed(link, p["symbol"]):
            st["pos"][t] = {"state": "ignored"}
            return
        sym = self._resolve(link, p["symbol"])
        if sym is None:
            st["pos"][t] = {"state": "failed"}
            self._err(link, f"{p['symbol']} hedef hesapta bulunamadı; "
                            f"bağlantıya sembol eşleştirmesi ekleyin")
            return
        floor = float(link.get("min_equity") or 0)
        if floor > 0 and s["account"]["equity"] < floor:
            st["pos"][t] = {"state": "ignored"}
            self._warn(link, f"{sym} kopyalanmadı: hedef varlık "
                             f"{s['account']['equity']:.2f}, sınır {floor:.2f}")
            return
        sltp = link.get("copy_sltp", True)
        e = {"state": "opening", "busy": True, "slave": [],
             "mvol": p["volume"], "sl": p["sl"] if sltp else 0.0,
             "tp": p["tp"] if sltp else 0.0, "ts": now, "fail": 0}
        st["pos"][t] = e
        sent = time.perf_counter()

        def done(res):
            if not self._live(lid, "pos", t, e):
                return
            e["busy"] = False
            e["ts"] = self._now()
            self.dirty = True
            if res.get("ok"):
                e["state"], e["slave"] = "open", [res["ticket"]]
                ms = (time.perf_counter() - sent) * 1000
                side = "AL" if p["side"] == "buy" else "SAT"
                self._info(link, f"kopyalandı: {sym} {side} "
                                 f"{res.get('volume')} lot @ {res.get('price')} "
                                 f"({ms:.0f} ms)")
                if res.get("warning"):
                    self._warn(link, res["warning"])
            else:
                e["state"] = "failed"
                self._err(link, f"kopyalanamadı ({sym}): {res.get('error')}")
        self._send(link["target"], {
            "kind": "open", "symbol": sym, "side": p["side"],
            "volume": self._scale(link, p["volume"], m, s),
            "sl": e["sl"], "tp": e["tp"], "comment": f"CD:{t}",
            "ref_price": p["price_open"],
            "max_dev_points": float(link.get("max_dev_points") or 0),
            "force_min": link.get("force_min", True)}, done)

    def _fanout(self, lid, t, e, tickets, make_cmd, finish, target):
        """Send one command per target ticket; call finish(all_ok, errors)
        once every result is in."""
        e["busy"] = True
        left, errors = [len(tickets)], []

        def done(res):
            left[0] -= 1
            if not res.get("ok"):
                errors.append(res.get("error") or "hata")
            if left[0] == 0 and self._live(lid, "pos", t, e):
                e["busy"] = False
                e["ts"] = self._now()
                self.dirty = True
                finish(not errors, errors)
        for tk in tickets:
            self._send(target, make_cmd(tk), done)

    def _partial(self, lid, link, t, e, p, alive):
        new_vol = p["volume"]
        frac = (e["mvol"] - new_vol) / e["mvol"]

        def finish(ok, errors):
            e["mvol"] = new_vol
            if ok:
                self._info(link, f"kısmi kapanış kopyalandı: {p['symbol']} "
                                 f"(%{frac * 100:.0f})")
            else:
                self._err(link, f"kısmi kapanış kopyalanamadı "
                                f"({p['symbol']}): {errors[0]}")
        self._fanout(lid, t, e, alive, lambda tk: {
            "kind": "close", "ticket": tk, "fraction": frac,
            "comment": f"CD:{t}"}, finish, link["target"])

    def _increase(self, lid, link, t, e, p, m, s):
        new_vol = p["volume"]
        if link.get("mode") == "fixed":
            e["mvol"] = new_vol
            return
        sym = self._resolve(link, p["symbol"])
        if sym is None:
            e["mvol"] = new_vol
            return
        e["busy"] = True

        def done(res):
            if not self._live(lid, "pos", t, e):
                return
            e["busy"] = False
            e["ts"] = self._now()
            e["mvol"] = new_vol
            self.dirty = True
            if res.get("ok"):
                if res["ticket"] not in e["slave"]:
                    e["slave"].append(res["ticket"])
                self._info(link, f"pozisyon artırıldı: {sym} "
                                 f"+{res.get('volume')} lot")
            else:
                self._err(link, f"pozisyon artırılamadı ({sym}): "
                                f"{res.get('error')}")
        self._send(link["target"], {
            "kind": "open", "symbol": sym, "side": p["side"],
            "volume": self._scale(link, new_vol - e["mvol"], m, s),
            "sl": e.get("sl") or 0.0, "tp": e.get("tp") or 0.0,
            "comment": f"CD:{t}", "force_min": link.get("force_min", True)},
            done)

    def _sltp(self, lid, link, t, e, p, alive):
        sl, tp = p["sl"], p["tp"]

        def finish(ok, errors):
            if ok or e.get("fail", 0) >= 2:
                e["sl"], e["tp"], e["fail"] = sl, tp, 0
                if ok:
                    self._info(link, f"SL/TP güncellendi: {p['symbol']}")
                else:
                    self._err(link, f"SL/TP güncellenemedi ({p['symbol']}): "
                                    f"{errors[0]}")
            else:
                e["fail"] = e.get("fail", 0) + 1
        self._fanout(lid, t, e, alive, lambda tk: {
            "kind": "modify", "ticket": tk, "sl": sl, "tp": tp},
            finish, link["target"])

    def _close(self, lid, link, t, e, alive):
        def finish(ok, errors):
            st = self.state.get(lid)
            if ok:
                if st:
                    st["pos"].pop(t, None)
                self._info(link, f"kapatıldı: hedef #{', #'.join(map(str, alive))}")
                return
            e["fail"] = e.get("fail", 0) + 1
            e["retry_at"] = self._now() + min(2 * e["fail"], 10)
            if e["fail"] >= 5:
                e["state"] = "failed"
                self._err(link, f"hedef pozisyon #{alive[0]} kapatılamadı: "
                                f"{errors[0]} — elle kapatın")
        self._fanout(lid, t, e, alive, lambda tk: {
            "kind": "close", "ticket": tk, "comment": f"CD:{t}"},
            finish, link["target"])
