"""trader-options: pick a call or a put from a saved chain, size it by the premium,
and the option rules in trader-risk and trader-broker.

The chain fixture is SYNTHETIC (Black-Scholes prices for TSLA at 364.18 on the
reel's morning, in the shape of Alpaca's get_option_chain answer), not real quotes."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

options = load("trader-options", "options")
check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
PLAN_PATH = os.path.join(FIX, "trader-budget", "plan-tsla.json")
CHAIN_PATH = os.path.join(FIX, "trader-options", "chain-TSLA-synthetic.json")
NOW = "2026-10-19 10:15"
TODAY = "2026-10-19"
CALL = "TSLA261021C00365000"


def cfg(**over):
    with open(CFG_PATH) as fh:
        c = json.load(fh)
    c.update(over)
    return c


def on(**over):
    """Options on, and a max loss big enough for one TSLA contract."""
    base = dict(allow_options=True, max_loss_per_trade_usd=600, max_daily_loss_usd=1500)
    base.update(over)
    return cfg(**base)


def chain():
    with open(CHAIN_PATH) as fh:
        return options.load_chain(json.load(fh))


def stock_plan():
    with open(PLAN_PATH) as fh:
        p = json.load(fh)
    return {"symbol": p["symbol"], "entry": p["entry"], "stop": p["stop"], "target": p["target"],
            "setup": p["setup"], "entry_time": p["entry_time"], "date": p["date"], "flat_by": p["flat_by"],
            "source": "trader/plan.json"}


def picked(kind="call", lv=None, **over):
    snaps, oi = chain()
    lv = lv or stock_plan()
    res = options.pick(snaps, oi, lv, kind, cfg(**over), datetime.date(2026, 10, 19), options.parse_now(NOW))
    return res, lv


def call_order(**over):
    res, lv = picked()
    op = options.option_plan(res["best"], lv, "call", cfg(), "ask", options.parse_now(NOW), TODAY)
    s = options.size_option(op, on(), None, TODAY)
    o = options.option_order(s)
    o.update(over)
    return o


def run(fn, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = fn(argv)
    return code, out.getvalue(), err.getvalue()


class Contracts(unittest.TestCase):
    def test_occ_symbols(self):
        c = options.parse_occ(CALL)
        self.assertEqual((c["root"], c["expiration"], c["type"], c["strike"]),
                         ("TSLA", datetime.date(2026, 10, 21), "call", 365.0))
        self.assertEqual(options.occ_symbol("TSLA", datetime.date(2026, 10, 21), "call", 365), CALL)
        self.assertEqual(options.parse_occ("TSLA261023P00352500")["strike"], 352.5)
        self.assertIsNone(options.parse_occ("TSLA"))
        self.assertEqual(options.describe(CALL), "TSLA Oct 21 2026 365 call")

    def test_the_chain_reads_both_shapes_and_open_interest(self):
        with open(CHAIN_PATH) as fh:
            doc = json.load(fh)
        snaps, oi = options.load_chain(doc)
        self.assertEqual(len(snaps), 110)
        self.assertEqual(oi[CALL], 1500)
        plain, _ = options.load_chain(doc["snapshots"])
        self.assertEqual(len(plain), 110)
        with self.assertRaises(options.OptionsError):
            options.load_chain({"nothing": 1})

    def test_black_scholes_fills_in_missing_greeks(self):
        snap = {"latestQuote": {"bp": 5.48, "ap": 5.65}, "impliedVolatility": 0.55}
        r = options.quote_row(CALL, snap, 364.18, datetime.date(2026, 10, 19), {})
        self.assertAlmostEqual(r["delta"], 0.49, places=1)
        self.assertGreater(r["gamma"], 0)
        self.assertEqual(r["greeks_from"], "black-scholes from the IV")

    def test_estimates_never_go_under_intrinsic(self):
        row = {"mid": 1.0, "delta": 0.5, "gamma": 0.0, "type": "call", "strike": 100.0}
        self.assertEqual(options.estimate(row, 100, 120), 20.0)   # delta alone says 11, intrinsic is 20
        self.assertEqual(options.estimate(row, 100, 90), 0.0)     # never negative


class Pick(unittest.TestCase):
    def test_a_call_for_the_reel_plan(self):
        res, lv = picked()
        b = res["best"]
        self.assertEqual(b["symbol"], CALL)              # nearest expiry past 0DTE, delta closest to 0.55
        self.assertEqual((b["bid"], b["ask"], b["dte"]), (5.48, 5.65, 2))
        self.assertEqual(res["rejected"]["expires too soon (under 1 days)"], 11)
        op = options.option_plan(b, lv, "call", cfg(), "ask", options.parse_now(NOW), TODAY)
        self.assertEqual((op["limit"], op["cost_per_contract"], op["breakeven_at_expiry"]), (5.65, 565.0, 370.65))
        self.assertLess(op["estimate_at_stop"], op["limit"])
        self.assertGreater(op["estimate_at_target"], op["limit"])

    def test_zero_dte_only_when_allowed(self):
        res, _ = picked(option_min_dte=0)
        self.assertEqual(res["best"]["dte"], 0)

    def test_filters(self):
        res, _ = picked(option_min_open_interest=2000)
        self.assertIsNone(res["best"])
        self.assertIn("open interest under 2000", res["rejected"])
        res, _ = picked(option_max_spread_pct=1)
        self.assertIsNone(res["best"])

    def test_a_put_needs_a_bearish_plan(self):
        lv = dict(stock_plan(), entry=364.0, stop=368.0, target=356.0, source="levels")
        res, _ = picked("put", lv)
        self.assertEqual(res["best"]["type"], "put")
        self.assertLess(res["best"]["delta"], 0)
        op = options.option_plan(res["best"], lv, "put", cfg(), "ask", options.parse_now(NOW), TODAY)
        self.assertGreater(op["estimate_at_target"], op["limit"])
        self.assertEqual(op["breakeven_at_expiry"], round(res["best"]["strike"] - op["limit"], 2))

    def test_mid_limit_rounds_up_to_the_tick(self):
        res, lv = picked()
        op = options.option_plan(res["best"], lv, "call", cfg(), "mid", options.parse_now(NOW), TODAY)
        self.assertEqual(op["limit"], 5.6)               # mid 5.565, $0.05 ticks over $3

    def test_cli_pick_and_size(self):
        with tempfile.TemporaryDirectory() as d:
            c = os.path.join(d, "config.json")
            with open(c, "w") as fh:
                json.dump(on(), fh)
            op, orders = os.path.join(d, "op.json"), os.path.join(d, "orders.json")
            code, out, _ = run(options.main, ["pick", "--plan", PLAN_PATH, "--chain", CHAIN_PATH, "--config", c,
                                              "--now", NOW, "--write", op])
            self.assertEqual(code, 0, out)
            self.assertIn("TSLA Oct 21 2026 365 call", out)
            code, out, _ = run(options.main, ["size", "--option-plan", op, "--config", c, "--portfolio",
                                              os.path.join(d, "none.json"), "--now", NOW, "--write", orders])
            self.assertEqual(code, 0, out)
            with open(orders) as fh:
                o = json.load(fh)["orders"][0]
            self.assertEqual({k: o[k] for k in ("symbol", "side", "qty", "type", "limit_price", "time_in_force",
                                                "position_intent")},
                             {"symbol": CALL, "side": "buy", "qty": "1", "type": "limit", "limit_price": "5.65",
                              "time_in_force": "day", "position_intent": "buy_to_open"})
            code, _, err = run(options.main, ["pick", "TSLA", "--put", "--plan", PLAN_PATH, "--chain", CHAIN_PATH,
                                              "--config", c, "--now", NOW])
            self.assertEqual(code, 1)
            self.assertIn("a put needs a bearish plan", err)


class Size(unittest.TestCase):
    def plan(self):
        res, lv = picked()
        return options.option_plan(res["best"], lv, "call", cfg(), "ask", options.parse_now(NOW), TODAY)

    def test_the_premium_is_the_max_loss(self):
        s = options.size_option(self.plan(), on(max_loss_per_trade_usd=1500), None, TODAY)
        self.assertEqual((s["qty"], s["bound_by"], s["cost"], s["max_loss"]), (2, "max loss", 1130.0, 1130.0))

    def test_options_off_by_default(self):
        s = options.size_option(self.plan(), cfg(), None, TODAY)
        self.assertIsNone(options.option_order(s))
        self.assertIn("options are off", s["refusal"])

    def test_one_contract_over_the_max_loss_is_a_refusal(self):
        s = options.size_option(self.plan(), on(max_loss_per_trade_usd=50), None, TODAY)
        self.assertEqual(s["qty"], 0)
        self.assertIn("more than your $50 max loss", s["refusal"])

    def test_cash_caps_it(self):
        s = options.size_option(self.plan(), on(max_loss_per_trade_usd=4000), 1700, TODAY)
        self.assertEqual((s["qty"], s["bound_by"]), (2, "cash"))      # (1700 - 500 buffer) / 565

    def test_a_plan_from_another_day_is_refused(self):
        with self.assertRaises(options.OptionsError):
            options.size_option(self.plan(), on(), None, "2026-10-20")


class Risk(unittest.TestCase):
    def verdict(self, o, c=None, **kw):
        return check.check([o], c or on(), today=TODAY, now=check.parse_now(NOW), **kw)["results"][0]

    def test_the_call_passes_and_the_premium_is_the_max_loss(self):
        r = self.verdict(call_order())
        self.assertEqual(r["verdict"], "PASS", r["reasons"])
        self.assertEqual((r["max_loss"], r["value_usd"], r["amount"]), (565.0, 565.0, "1 contract"))
        self.assertEqual(r["reward_risk"], 1.0)

    def test_blocked_while_options_are_off(self):
        r = self.verdict(call_order(), cfg())
        self.assertTrue(any("options are off" in x for x in r["reasons"]))

    def test_premium_over_the_max_loss(self):
        r = self.verdict(call_order(qty="2"))
        self.assertTrue(any(x.startswith("loss: 2 contracts") for x in r["reasons"]), r["reasons"])

    def test_option_rules(self):
        cases = {
            "market": call_order(type="market"),
            "zero dte": call_order(symbol="TSLA261019C00365000"),
            "expired": call_order(symbol="TSLA261016C00365000"),
            "writing": call_order(side="sell", position_intent="sell_to_open"),
            "intent": call_order(position_intent="sell_to_close"),
            "part contract": call_order(qty="1.5"),
            "bracket": call_order(order_class="bracket", stop_loss_stop_price="3.00", take_profit_limit_price="8.00"),
            "spread": call_order(plan=dict(call_order()["plan"], bid=4.0, ask=5.65)),
            "spreads (mleg)": call_order(legs=[{"symbol": CALL, "ratio_qty": "1"}]),
        }
        want = {"market": "must be a limit order", "zero dte": "option_min_dte", "expired": "expired",
                "writing": "writing an option", "intent": "position_intent", "part contract": "whole contracts",
                "bracket": "bracket", "spread": "option_max_spread_pct", "spreads (mleg)": "multi-leg"}
        for name, o in cases.items():
            r = self.verdict(o)
            self.assertEqual(r["verdict"], "BLOCK", name)
            self.assertTrue(any(want[name] in x for x in r["reasons"]), (name, r["reasons"]))

    def test_the_daily_loss_counts_the_whole_premium(self):
        state = {"orders": [{"status": "placed", "date": TODAY, "symbol": "AAPL", "side": "buy", "kind": "entry",
                             "max_loss": 1000}]}
        r = self.verdict(call_order(), state=state)
        self.assertTrue(any(x.startswith("daily loss") for x in r["reasons"]), r["reasons"])

    def test_closing_an_option_you_hold_is_an_exit(self):
        pf = {"cash": 4440, "positions": [{"ticker": CALL, "shares": 1, "lots": []}]}
        o = {"symbol": CALL, "side": "sell", "qty": "1", "type": "market", "time_in_force": "day",
             "position_intent": "sell_to_close"}
        r = check.check([o], on(), portfolio=pf, prices={CALL: 7.0}, today=TODAY,
                        now=check.parse_now("2026-10-19 15:55"))["results"][0]
        self.assertEqual((r["verdict"], r["kind"], r["value_usd"]), ("PASS", "exit", 700.0))

    def test_fingerprints_still_match(self):
        self.assertEqual(check.ALPACA_FIELDS, ticket.ALPACA_FIELDS)
        o = call_order()
        self.assertEqual(check.fingerprint(o), ticket.fingerprint(o))
        self.assertNotEqual(check.fingerprint(o), check.fingerprint(call_order(position_intent=None)))


class Broker(unittest.TestCase):
    def test_the_ticket_names_the_option_tool_and_the_premium(self):
        o = call_order()
        self.assertEqual(ticket.tool_name(o), "place_option_order")
        self.assertEqual(ticket.max_loss(o)[0], 565.0)
        text = ticket.plain(o)
        self.assertIn("BUY 1 TSLA Oct 21 2026 365 call contract (%s) to open, limit 5.65 a share, $565 in all" % CALL,
                      text)
        self.assertIn("max loss $565: the whole premium", text)
        self.assertNotIn("why", ticket.tool_input(o))
        self.assertEqual(ticket.tool_input(o)["position_intent"], "buy_to_open")

    def test_a_yes_can_name_the_premium(self):
        o = call_order()
        self.assertTrue(ticket.parse_yes("yes", o)[0])
        self.assertTrue(ticket.parse_yes("yes, $565", o)[0])
        self.assertFalse(ticket.parse_yes("yes 3", o)[0])

    def test_the_whole_flow_on_disk(self):
        with tempfile.TemporaryDirectory() as d:
            p = lambda *x: os.path.join(d, *x)
            with open(p("config.json"), "w") as fh:
                json.dump(on(), fh)
            with open(p("orders.json"), "w") as fh:
                json.dump({"orders": [call_order()]}, fh)
            common = ["--orders", p("orders.json"), "--config", p("config.json"), "--risk", p("risk.json"),
                      "--state", p("broker.json"), "--now", NOW]
            code, out, _ = run(check.main, ["--orders", p("orders.json"), "--config", p("config.json"),
                                            "--portfolio", p("pf.json"), "--state", p("broker.json"),
                                            "--prices", p("none.json"), "--out", p("risk.json"), "--now", NOW])
            self.assertEqual(code, 0, out)
            code, out, _ = run(ticket.main, ["show"] + common)
            self.assertIn("Claude will call place_option_order with exactly:", out)
            code, out, _ = run(ticket.main, ["approve", "--index", "1", "--reply", "yes"] + common)
            self.assertEqual(code, 0, out)
            code, out, _ = run(ticket.main, ["result", "--index", "1", "--status", "placed", "--filled-qty", "1",
                                             "--filled-price", "5.60", "--portfolio", p("pf.json")] + common)
            with open(p("pf.json")) as fh:
                pf = json.load(fh)
            self.assertEqual(pf["cash"], 4440.0)        # 5000 - 1 x 5.60 x 100
            with open(p("broker.json")) as fh:
                self.assertEqual(json.load(fh)["orders"][1]["max_loss"], 565.0)
            code, out, _ = run(ticket.main, ["flatten", "--symbol", CALL, "--orders", p("orders.json"),
                                             "--portfolio", p("pf.json"), "--config", p("config.json"),
                                             "--limit", "7.10", "--now", "2026-10-19 15:55"])
            self.assertEqual(code, 0, out)
            with open(p("orders.json")) as fh:
                o = json.load(fh)["orders"][0]
            self.assertEqual((o["side"], o["qty"], o["type"], o["limit_price"], o["position_intent"]),
                             ("sell", "1", "limit", "7.10", "sell_to_close"))


if __name__ == "__main__":
    unittest.main()
