import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from copydeck.copier import Copier, core, resolve_symbol  # noqa: E402
from copydeck.drivers import DriverError, SimDriver  # noqa: E402


class Harness:
    """Copier wired to in-memory brokers, with a hand-cranked event loop."""

    def __init__(self):
        self.drivers, self.queue, self.logs = {}, [], []
        self.t = 1000.0
        self.copier = Copier(
            self.send, lambda lvl, txt: self.logs.append((lvl, txt)),
            lambda a: self.drivers[a].snapshot(),
            lambda a: self.drivers[a].symbols(), now=lambda: self.t)

    def add(self, aid, **cfg):
        self.drivers[aid] = SimDriver(dict(cfg, id=aid, sim_frozen=True))
        return self.drivers[aid]

    def link(self, lid, source, target, **kw):
        cfg = {"id": lid, "source": source, "target": target, "enabled": True,
               "mode": "multiplier", "value": 1.0}
        cfg.update(kw)
        self.copier.set_link(cfg)
        return cfg

    def send(self, acc, cmd, cb):
        self.queue.append((acc, cmd, cb))

    def pump(self, rounds=6, dt=0.1):
        for _ in range(rounds):
            for a in self.drivers:
                self.copier.on_account(a)
            pending, self.queue = self.queue, []
            for acc, cmd, cb in pending:
                try:
                    res = self.drivers[acc].execute(cmd)
                except DriverError as e:
                    res = {"ok": False, "error": str(e)}
                cb(res)
            self.t += dt

    def errors(self):
        return [t for lvl, t in self.logs if lvl == "error"]


def buy(drv, sym="EURUSD", vol=0.10, **kw):
    return drv.execute(dict(kind="open", symbol=sym, side="buy", volume=vol,
                            **kw))["ticket"]


class SymbolTests(unittest.TestCase):
    def test_core(self):
        for name in ("EURUSD", "EURUSDm", "EURUSD.m", "EURUSD-ECN",
                     "EURUSD_i", "eurusd", "EURUSD#"):
            self.assertEqual(core(name), "EURUSD", name)
        self.assertEqual(core("US30.cash"), "US30")

    def test_resolve(self):
        syms = ["EURUSD.m", "XAUUSD.m", "EURUSD.m.x"]
        self.assertEqual(resolve_symbol("EURUSD", syms), "EURUSD.m")
        self.assertIsNone(resolve_symbol("GOLD", syms))
        self.assertEqual(resolve_symbol("GOLD", syms, {"GOLD": "XAUUSD.m"}),
                         "XAUUSD.m")


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.a = self.h.add("A")
        self.b = self.h.add("B", sim_suffix=".m")

    def one(self, drv):
        self.assertEqual(len(drv.positions), 1)
        return next(iter(drv.positions.values()))

    def test_open_with_multiplier_and_suffix(self):
        self.h.link("L", "A", "B", value=2.0)
        self.h.pump()
        buy(self.a, vol=0.10, sl=1.08, tp=1.09)
        self.h.pump()
        p = self.one(self.b)
        self.assertEqual(p["symbol"], "EURUSD.m")
        self.assertAlmostEqual(p["volume"], 0.20)
        self.assertEqual((p["sl"], p["tp"]), (1.08, 1.09))
        self.assertEqual(self.h.errors(), [])

    def test_existing_positions_are_not_copied(self):
        buy(self.a)
        self.h.link("L", "A", "B")
        self.h.pump()
        self.assertEqual(len(self.b.positions), 0)
        buy(self.a, sym="XAUUSD")
        self.h.pump()
        self.assertEqual(self.one(self.b)["symbol"], "XAUUSD.m")

    def test_close_partial_and_sltp(self):
        self.h.link("L", "A", "B")
        self.h.pump()
        t = buy(self.a, vol=0.40)
        self.h.pump()
        self.a.execute({"kind": "close", "ticket": t, "fraction": 0.5})
        self.h.pump()
        self.assertAlmostEqual(self.one(self.b)["volume"], 0.20)
        self.a.execute({"kind": "modify", "ticket": t, "sl": 1.07, "tp": 1.10})
        self.h.pump()
        p = self.one(self.b)
        self.assertEqual((p["sl"], p["tp"]), (1.07, 1.10))
        self.a.execute({"kind": "close", "ticket": t})
        self.h.pump()
        self.assertEqual(len(self.b.positions), 0)
        self.assertEqual(self.h.copier.state["L"]["pos"], {})
        self.assertEqual(self.h.errors(), [])

    def test_volume_modes_and_caps(self):
        self.b.balance = 5000
        self.h.link("L", "A", "B", mode="balance")
        self.h.pump()
        buy(self.a, vol=0.10)
        self.h.pump()
        self.assertAlmostEqual(self.one(self.b)["volume"], 0.05)

        c = self.h.add("C")
        self.h.link("F", "A", "C", mode="fixed", value=0.03)
        d = self.h.add("D")
        self.h.link("M", "A", "D", value=10, max_lot=0.5)
        self.h.pump()
        buy(self.a, sym="GBPUSD", vol=0.10)
        self.h.pump()
        self.assertAlmostEqual(self.one(c)["volume"], 0.03)
        self.assertAlmostEqual(self.one(d)["volume"], 0.5)

    def test_filters(self):
        self.h.link("L", "A", "B", symbols="XAUUSD, US30", min_equity=0)
        self.h.pump()
        buy(self.a, sym="EURUSD")
        buy(self.a, sym="XAUUSD")
        self.h.pump()
        self.assertEqual(self.one(self.b)["symbol"], "XAUUSD.m")

        c = self.h.add("C", sim_balance=100)
        self.h.link("E", "A", "C", min_equity=500)
        self.h.pump()
        buy(self.a, sym="US30")
        self.h.pump()
        self.assertEqual(len(c.positions), 0)

    def test_target_closed_by_hand_is_detached(self):
        self.h.link("L", "A", "B")
        self.h.pump()
        t = buy(self.a)
        self.h.pump()
        self.b.execute({"kind": "close", "ticket": self.one(self.b)["ticket"]})
        self.h.pump(rounds=40)  # past the grace period
        self.assertEqual(len(self.b.positions), 0)  # not reopened
        self.assertEqual(self.h.copier.state["L"]["pos"][str(t)]["state"],
                         "detached")
        self.a.execute({"kind": "close", "ticket": t})
        self.h.pump()
        self.assertEqual(self.h.copier.state["L"]["pos"], {})
        self.assertEqual(self.h.errors(), [])

    def test_disconnected_source_closes_nothing(self):
        self.h.link("L", "A", "B")
        self.h.pump()
        t = buy(self.a)
        self.h.pump()
        self.a.connected = False
        del self.a.positions[t]  # a bogus empty read while offline
        self.h.pump()
        self.assertEqual(len(self.b.positions), 1)

    def test_chain_and_cycle(self):
        c = self.h.add("C")
        self.h.link("L1", "A", "B")
        self.h.link("L2", "B", "C")
        self.assertTrue(self.h.copier.would_cycle("C", "A"))
        self.assertTrue(self.h.copier.would_cycle("A", "A"))
        self.assertFalse(self.h.copier.would_cycle("A", "C"))
        self.h.pump()
        t = buy(self.a)
        self.h.pump(rounds=10)
        self.assertEqual(len(self.b.positions), 1)
        self.assertEqual(len(c.positions), 1)
        self.a.execute({"kind": "close", "ticket": t})
        self.h.pump(rounds=10)
        self.assertEqual(len(self.b.positions) + len(c.positions), 0)

    def test_unknown_symbol_reports_error(self):
        self.h.link("L", "A", "B")
        self.h.pump()
        self.b.prices.pop("BTCUSD.m")
        buy(self.a, sym="BTCUSD")
        self.h.pump()
        self.assertEqual(len(self.b.positions), 0)
        self.assertEqual(len(self.h.errors()), 1)

    def test_disable_then_enable_resyncs(self):
        link = self.h.link("L", "A", "B")
        self.h.pump()
        t = buy(self.a)
        self.h.pump()
        self.h.copier.set_link(dict(link, enabled=False))
        self.a.execute({"kind": "close", "ticket": t})
        buy(self.a, sym="XAUUSD")  # opened while paused: must not be copied
        self.h.pump()
        self.assertEqual(len(self.b.positions), 1)
        self.h.copier.set_link(dict(link, enabled=True))
        self.h.pump()
        self.assertEqual(len(self.b.positions), 0)


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.a = self.h.add("A")
        self.b = self.h.add("B")
        self.h.link("L", "A", "B", value=2.0)
        self.h.pump()

    def place(self, price=1.0800):
        return self.a.execute({"kind": "pending", "symbol": "EURUSD",
                               "otype": "buy_limit", "volume": 0.10,
                               "price": price, "sl": 1.07, "tp": 1.09})["ticket"]

    def test_place_modify_cancel(self):
        t = self.place()
        self.h.pump()
        o = next(iter(self.b.orders.values()))
        self.assertAlmostEqual(o["volume"], 0.20)
        self.assertEqual((o["price"], o["sl"], o["tp"]), (1.08, 1.07, 1.09))
        self.a.execute({"kind": "modify_order", "ticket": t, "price": 1.0790,
                        "sl": 1.07, "tp": 1.09})
        self.h.pump()
        self.assertEqual(next(iter(self.b.orders.values()))["price"], 1.0790)
        self.a.execute({"kind": "cancel_order", "ticket": t})
        self.h.pump()
        self.assertEqual(len(self.b.orders), 0)
        self.assertEqual(self.h.copier.state["L"]["ord"], {})
        self.assertEqual(self.h.errors(), [])

    def test_fill_on_both_then_close(self):
        t = self.place()
        self.h.pump()
        self.a.set_price("EURUSD", 1.0795)
        self.b.set_price("EURUSD", 1.0795)
        self.h.pump()
        self.assertEqual(len(self.b.positions), 1)
        self.assertEqual(len(self.b.orders), 0)
        self.assertEqual(self.h.copier.state["L"]["pos"][str(t)]["state"],
                         "open")
        self.a.execute({"kind": "close", "ticket": t})
        self.h.pump()
        self.assertEqual(len(self.b.positions), 0)

    def test_fill_only_on_source_falls_back_to_market(self):
        self.place()
        self.h.pump()
        self.a.set_price("EURUSD", 1.0795)  # target price never gets there
        self.h.pump(rounds=10)
        self.assertEqual(len(self.b.positions), 0)  # still waiting
        self.h.pump(rounds=40)
        self.assertEqual(len(self.b.orders), 0)
        self.assertEqual(len(self.b.positions), 1)
        self.assertAlmostEqual(
            next(iter(self.b.positions.values()))["volume"], 0.20)


if __name__ == "__main__":
    unittest.main()
