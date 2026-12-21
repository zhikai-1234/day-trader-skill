#!/usr/bin/env python3
"""Options for the day-trading pack: pick a call or a put for a stock setup,
then size it by the premium. Standard library only, no network.

Buying a call or a put only. The most you can lose is what you pay (the
premium), so that is what gets sized against max_loss_per_trade_usd. No
selling to open, no spreads, no margin.

    python3 options.py pick                              # a call for trader/plan.json, from the saved chain
    python3 options.py pick --chain trader/options/chain-TSLA.json --write
    python3 options.py pick TSLA --put --entry 360 --stop 364 --target 352 --write
    python3 options.py size                              # contracts for trader/options/plan.json
    python3 options.py size --write                      # -> trader/orders.json (place_option_order shape)

The chain. This tool never fetches anything. Claude saves the answer of
Alpaca's get_option_chain tool (read only, options-data toolset) to
trader/options/chain-<SYMBOL>.json; open interest comes from
get_option_contracts, saved in the same file under "option_contracts" or
passed with --contracts. Both shapes Alpaca returns are read:
{"snapshots": {"TSLA261023C00365000": {"latestQuote": {...}, "greeks": {...},
"impliedVolatility": 0.55}}} and a plain {symbol: snapshot} map.

How it picks a contract. Calls for a long plan (stop under the entry), puts
for a bearish plan (stop above the entry, given with --entry/--stop/--target:
trader-exit plans longs only). It keeps the contracts that pass every filter
in the config, then takes the nearest expiry (the cheapest premium, so the
smallest max loss, for a trade that is out by the close), and in it the
strike whose delta is closest to option_target_delta, then the tighter spread.

    option_min_dte            1     days to expiry; 1 means no 0DTE (same-day expiry)
    option_max_dte            14
    option_min_delta          0.35  |delta|: lower is a cheaper lottery ticket
    option_max_delta          0.75
    option_target_delta       0.55
    option_max_spread_pct     10    (ask - bid) / mid, in percent
    option_min_open_interest  100   only checked when open interest is known
    option_min_bid            0.05

What it estimates. The option's value if the stock hits the plan's stop or
target, from delta and gamma (value + delta x move + gamma x move^2 / 2,
never under what it is worth if exercised). It ignores time decay and changes
in implied volatility, so treat both numbers as rough. The broker gets no
stop for an option: the exit is the plan's stop or target on the STOCK
(trader-alerts rings) or the flat-by time, and the max loss is the premium.

Sizing. Contracts are 100 shares each, so one contract costs limit x 100.

    contracts = floor of the smallest of
      max loss       max_loss_per_trade_usd / (limit x 100)    the whole premium can be lost
      position cap   budget x max_position_pct / (limit x 100)
      max order      max_order_usd / (limit x 100)
      cash           (budget minus the cash buffer) / (limit x 100)

The limit price is the ask by default (it fills when the quote holds; the max
loss is then exact), or --limit mid, or --limit PRICE. Market orders on
options are never written: spreads are wide and a market order can fill far
from the quote.

Nothing is placed. trader-risk checks the order and trader-broker asks you
yes or no. Education and tooling, not financial advice.
"""

import argparse
import datetime
import json
import math
import os
import re
import sys

DEFAULTS = {
    "budget": None, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_usd": 4000,
    "min_order_usd": 5, "max_loss_per_trade_usd": 50, "min_reward_risk": 1.0, "flat_by": "15:55",
    "paper": True, "blocked": [], "allow_options": False,
    "option_min_dte": 1, "option_max_dte": 14, "option_min_delta": 0.35, "option_max_delta": 0.75,
    "option_target_delta": 0.55, "option_max_spread_pct": 10, "option_min_open_interest": 100,
    "option_min_bid": 0.05,
}
MULTIPLIER = 100
EPS = 1e-9
RATE = 0.04            # risk-free rate, only used when a quote has an IV but no greeks
QUOTE_STALE_MINUTES = 30
OCC = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")
SETUP_WORDS = {"orb": "opening-range breakout", "flag": "flag", "bounce": "oversold bounce"}


class OptionsError(Exception):
    pass


# ---------------------------------------------------------------- time (New York, no tz files)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """-4 in daylight time, -5 otherwise (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is New York time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise OptionsError("--now wants a time like \"2026-10-19 10:15\" (New York) or ...Z (UTC)")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_utc(text):
    if not text:
        return None
    s = str(text).strip().replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)       # Alpaca sends nanoseconds
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def utc_iso(now_utc):
    return now_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- small helpers

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise OptionsError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise OptionsError("%s is not valid JSON: %s" % (path, e))


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update(read_json(path, "config"))
    return cfg


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def round_cent(x):
    return math.floor(float(x) * 100 + 0.5 + EPS) / 100.0


def ceil_tick(x, tick):
    t = int(round(tick * 100))
    c = int(math.ceil(float(x) * 100 - EPS))
    return (-(-c // t) * t) / 100.0


def _p(x):
    return "%.2f" % round_cent(x)


def money(x):
    x = float(x)
    if abs(x - round(x)) < 0.005:
        return "$" + "{:,.0f}".format(round(x))
    return "$" + "{:,.2f}".format(x)


def _num(x):
    x = float(x)
    return str(int(x)) if abs(x - int(x)) < 1e-9 else ("%g" % x)


# ---------------------------------------------------------------- contracts

def parse_occ(sym):
    """"TSLA261023C00365000" -> {"root": "TSLA", "expiration": date, "type": "call", "strike": 365.0}"""
    m = OCC.match(str(sym or "").replace(" ", "").upper())
    if not m:
        return None
    root, yy, mm, dd, cp, k = m.groups()
    try:
        exp = datetime.date(2000 + int(yy), int(mm), int(dd))
    except ValueError:
        return None
    return {"root": root, "expiration": exp, "type": "call" if cp == "C" else "put", "strike": int(k) / 1000.0}


def occ_symbol(root, expiration, kind, strike):
    return "%s%s%s%08d" % (root.upper(), expiration.strftime("%y%m%d"), "C" if kind == "call" else "P",
                           int(round(strike * 1000)))


def describe(sym):
    """"TSLA261023C00365000" -> "TSLA Oct 23 2026 365 call"."""
    c = parse_occ(sym)
    if not c:
        return str(sym)
    return "%s %s %s %s" % (c["root"], c["expiration"].strftime("%b %d %Y").replace(" 0", " "),
                            _num(c["strike"]), c["type"])


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _npdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def bs_greeks(kind, spot, strike, years, iv, rate=RATE):
    """Black-Scholes delta and gamma, for quotes that carry an IV but no greeks."""
    if spot <= 0 or strike <= 0 or years <= 0 or iv <= 0:
        return None
    sq = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * years) / sq
    delta = _ncdf(d1) if kind == "call" else _ncdf(d1) - 1.0
    gamma = _npdf(d1) / (spot * sq)
    return {"delta": delta, "gamma": gamma}


def load_chain(doc, contracts_doc=None):
    """Alpaca get_option_chain (+ get_option_contracts) -> {symbol: raw snapshot, "_oi": {...}}"""
    if not isinstance(doc, dict):
        raise OptionsError("the chain file is not a JSON object (save get_option_chain's answer as it is)")
    snaps = doc.get("snapshots") if isinstance(doc.get("snapshots"), dict) else None
    if snaps is None:
        snaps = {k: v for k, v in doc.items() if parse_occ(k) and isinstance(v, dict)}
    if not snaps:
        raise OptionsError("no option snapshots in the chain file: expected {\"snapshots\": {\"TSLA261023C00365000\": ...}}")
    oi = {}
    for src in (doc, contracts_doc or {}):
        for c in (src.get("option_contracts") or []) if isinstance(src, dict) else []:
            s = str(c.get("symbol", "")).upper()
            v = _f(c.get("open_interest"))
            if s and v is not None:
                oi[s] = v
    return snaps, oi


def quote_row(sym, snap, spot, today, oi):
    """One contract, flattened: bid, ask, mid, spread, greeks, DTE. Greeks fall back to Black-Scholes."""
    c = parse_occ(sym)
    q = snap.get("latestQuote") or snap.get("latest_quote") or {}
    g = snap.get("greeks") or {}
    bid, ask = _f(q.get("bp", q.get("bid_price"))), _f(q.get("ap", q.get("ask_price")))
    iv = _f(snap.get("impliedVolatility", snap.get("implied_volatility")))
    dte = (c["expiration"] - today).days
    row = {"symbol": sym.upper(), "type": c["type"], "strike": c["strike"],
           "expiration": c["expiration"].isoformat(), "dte": dte, "bid": bid, "ask": ask,
           "mid": None, "spread_pct": None, "delta": _f(g.get("delta")), "gamma": _f(g.get("gamma")),
           "theta": _f(g.get("theta")), "vega": _f(g.get("vega")), "iv": iv,
           "open_interest": oi.get(sym.upper()), "quote_time": q.get("t") or q.get("timestamp"),
           "greeks_from": "alpaca"}
    if bid is not None and ask is not None and ask > 0 and bid >= 0 and ask >= bid:
        row["mid"] = round((bid + ask) / 2.0, 4)
        row["spread_pct"] = round(100.0 * (ask - bid) / row["mid"], 2) if row["mid"] > 0 else None
    if (row["delta"] is None or row["gamma"] is None) and iv and spot:
        years = max(dte, 0.25) / 365.0
        bs = bs_greeks(c["type"], spot, c["strike"], years, iv)
        if bs:
            row["delta"], row["gamma"], row["greeks_from"] = bs["delta"], bs["gamma"], "black-scholes from the IV"
    return row


def estimate(row, spot, new_spot):
    """The option's value if the stock moves from spot to new_spot (delta-gamma, at least intrinsic)."""
    move = new_spot - spot
    v = (row["mid"] or 0) + (row["delta"] or 0) * move + 0.5 * (row["gamma"] or 0) * move * move
    intrinsic = max(new_spot - row["strike"], 0.0) if row["type"] == "call" else max(row["strike"] - new_spot, 0.0)
    return round(max(v, intrinsic, 0.0), 2)


# ---------------------------------------------------------------- pick

def levels_from(plan, a):
    """The stock plan: trader/plan.json, or --entry/--stop/--target. Returns (levels, direction)."""
    if a.entry is not None or a.stop is not None or a.target is not None:
        if None in (a.entry, a.stop, a.target):
            raise OptionsError("give all three: --entry, --stop and --target (prices of the stock)")
        if not a.symbol:
            raise OptionsError("name the stock: options.py pick TSLA --entry ... --stop ... --target ...")
        lv = {"symbol": a.symbol.upper(), "entry": a.entry, "stop": a.stop, "target": a.target,
              "setup": a.setup or "", "entry_time": "", "date": None, "flat_by": None,
              "source": "--entry/--stop/--target"}
    else:
        if not isinstance(plan, dict):
            raise OptionsError("no plan: run trader-exit first, or give --entry, --stop and --target")
        lv = {"symbol": str(plan.get("symbol") or "").upper(), "entry": _f(plan.get("entry")),
              "stop": _f(plan.get("stop")), "target": _f(plan.get("target")), "setup": plan.get("setup", ""),
              "entry_time": plan.get("entry_time", ""), "date": plan.get("date"),
              "flat_by": plan.get("flat_by"), "source": "trader/plan.json"}
        if a.symbol and a.symbol.upper() != lv["symbol"]:
            raise OptionsError("the plan is for %s, not %s: give --entry, --stop and --target for %s"
                               % (lv["symbol"], a.symbol.upper(), a.symbol.upper()))
    for k in ("entry", "stop", "target"):
        if not lv[k] or lv[k] <= 0:
            raise OptionsError("the plan needs a positive %s" % k)
    if lv["stop"] < lv["entry"] < lv["target"]:
        direction = "call"
    elif lv["target"] < lv["entry"] < lv["stop"]:
        direction = "put"
    else:
        raise OptionsError("entry %s, stop %s, target %s do not line up: a call wants stop < entry < target, "
                           "a put wants target < entry < stop" % (_p(lv["entry"]), _p(lv["stop"]), _p(lv["target"])))
    if a.put and direction != "put":
        raise OptionsError("a put needs a bearish plan: --entry, a --stop ABOVE it and a --target BELOW it "
                           "(trader-exit plans longs only)")
    if a.call and direction != "call":
        raise OptionsError("a call needs a long plan: stop below the entry, target above")
    return lv, direction


def pick(snaps, oi, lv, kind, cfg, today, now_utc, spot=None):
    """Pure function. Returns {"best": row or None, "candidates": [...], "rejected": {reason: n}, "notes": [...]}"""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    spot = spot or lv["entry"]
    rejected, rows, notes, stale = {}, [], [], 0

    def no(reason):
        rejected[reason] = rejected.get(reason, 0) + 1

    for sym, snap in snaps.items():
        occ = parse_occ(sym)
        if not occ or not isinstance(snap, dict):
            no("not an option symbol")
            continue
        if occ["root"] != lv["symbol"]:
            no("another underlying")
            continue
        if occ["type"] != kind:
            no("%ss (want a %s)" % (occ["type"], kind))
            continue
        r = quote_row(sym, snap, spot, today, oi)
        if r["dte"] < 0:
            no("expired")
            continue
        if r["dte"] < int(c["option_min_dte"]):
            no("expires too soon (under %s days)" % _num(c["option_min_dte"]))
            continue
        if r["dte"] > int(c["option_max_dte"]):
            no("expires too late (over %s days)" % _num(c["option_max_dte"]))
            continue
        if r["mid"] is None or r["bid"] is None:
            no("no two-sided quote")
            continue
        if r["bid"] < float(c["option_min_bid"]) - EPS:
            no("bid under %s" % _p(c["option_min_bid"]))
            continue
        if r["spread_pct"] is None or r["spread_pct"] > float(c["option_max_spread_pct"]) + EPS:
            no("spread over %s%%" % _num(c["option_max_spread_pct"]))
            continue
        if r["delta"] is None:
            no("no delta (no greeks and no IV)")
            continue
        ad = abs(r["delta"])
        if ad < float(c["option_min_delta"]) - EPS or ad > float(c["option_max_delta"]) + EPS:
            no("delta outside %s to %s" % (_num(c["option_min_delta"]), _num(c["option_max_delta"])))
            continue
        min_oi = _f(c.get("option_min_open_interest")) or 0
        if r["open_interest"] is not None and r["open_interest"] < min_oi:
            no("open interest under %s" % _num(min_oi))
            continue
        qt = parse_utc(r["quote_time"])
        if qt and (now_utc - qt).total_seconds() > QUOTE_STALE_MINUTES * 60:
            stale += 1
        rows.append(r)
    target_delta = float(c["option_target_delta"])
    rows.sort(key=lambda r: (r["dte"], round(abs(abs(r["delta"]) - target_delta), 4), r["spread_pct"], r["strike"]))
    best = rows[0] if rows else None
    if best:
        if best["open_interest"] is None:
            notes.append("open interest unknown (save get_option_contracts too): the minimum of %s was not checked"
                         % _num(c.get("option_min_open_interest") or 0))
        if stale:
            notes.append("%d of the kept quotes are over %d minutes old: save a fresh chain before you size"
                         % (stale, QUOTE_STALE_MINUTES))
        if best["greeks_from"] != "alpaca":
            notes.append("delta and gamma computed with Black-Scholes from the IV (the chain had no greeks)")
    return {"best": best, "candidates": rows[:5], "rejected": rejected, "notes": notes, "kept": len(rows)}


def option_plan(best, lv, kind, cfg, limit_mode, now_utc, today):
    """The chosen contract plus the stock plan and the estimates: trader/options/plan.json."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    if limit_mode in (None, "ask"):
        limit, limit_from = round_cent(best["ask"]), "ask"
    elif limit_mode == "mid":
        tick = 0.05 if best["mid"] >= 3 else 0.01
        limit, limit_from = min(ceil_tick(best["mid"], tick), round_cent(best["ask"])), "mid, rounded up to the tick"
    else:
        limit = _f(limit_mode)
        if limit is None or limit <= 0:
            raise OptionsError("--limit wants ask, mid or a price like 5.40")
        limit, limit_from = round_cent(limit), "your price"
    at_stop = estimate(best, lv["entry"], lv["stop"])
    at_target = estimate(best, lv["entry"], lv["target"])
    breakeven = best["strike"] + limit if kind == "call" else best["strike"] - limit
    loss_c = int(round((limit - at_stop) * 100))
    gain_c = int(round((at_target - limit) * 100))
    return {
        "created_by": "trader-options", "created_at": utc_iso(now_utc), "date": lv["date"] or today,
        "symbol": lv["symbol"], "type": kind, "direction": "up" if kind == "call" else "down",
        "contract": best, "description": describe(best["symbol"]),
        "underlying": {"entry": lv["entry"], "stop": lv["stop"], "target": lv["target"], "setup": lv["setup"],
                       "entry_time": lv["entry_time"], "source": lv["source"]},
        "limit": limit, "limit_from": limit_from, "multiplier": MULTIPLIER,
        "cost_per_contract": round(limit * MULTIPLIER, 2),
        "estimate_at_stop": at_stop, "estimate_at_target": at_target,
        "option_reward_risk": round(gain_c / float(loss_c), 2) if loss_c > 0 else None,
        "breakeven_at_expiry": round(breakeven, 2),
        "flat_by": lv["flat_by"] or c.get("flat_by"),
    }


def pick_report(res, plan, lv, kind):
    out = []
    setup = SETUP_WORDS.get(lv["setup"], lv["setup"] or "setup")
    out.append("%s %s: stock entry %s, stop %s, target %s (%s)."
               % (lv["symbol"], setup, _p(lv["entry"]), _p(lv["stop"]), _p(lv["target"]), lv["source"]))
    out.append("Looking for a %s (the stock should go %s)." % (kind, "up" if kind == "call" else "down"))
    if res["rejected"]:
        out.append("Left out: " + ", ".join("%d %s" % (n, r) for r, n in sorted(res["rejected"].items(),
                                                                               key=lambda x: -x[1])) + ".")
    if not res["best"]:
        out.append("")
        out.append("No contract passes your filters. No plan. Loosen option_* in trader/config.json only if you "
                   "understand why each filter is there, or skip the trade.")
        out.append("Education and tooling, not financial advice.")
        return "\n".join(out)
    b = res["best"]
    out.append("")
    out.append("Best of %d: %s (%s)" % (res["kept"], plan["description"], b["symbol"]))
    out.append("  bid %s / ask %s, spread %.1f%%, delta %.2f, %d day%s to expiry%s%s"
               % (_p(b["bid"]), _p(b["ask"]), b["spread_pct"], b["delta"], b["dte"], "" if b["dte"] == 1 else "s",
                  (", IV %.0f%%" % (100 * b["iv"])) if b["iv"] else "",
                  (", open interest %s" % _num(b["open_interest"])) if b["open_interest"] is not None else ""))
    out.append("  limit %s (%s): one contract costs %s, and that is the most it can lose"
               % (_p(plan["limit"]), plan["limit_from"], money(plan["cost_per_contract"])))
    out.append("  if %s hits the stop %s: about %s a share; at the target %s: about %s"
               % (lv["symbol"], _p(lv["stop"]), _p(plan["estimate_at_stop"]), _p(lv["target"]),
                  _p(plan["estimate_at_target"])))
    out.append("  breakeven at expiry: %s %s %s" % (lv["symbol"], "above" if kind == "call" else "below",
                                                    _p(plan["breakeven_at_expiry"])))
    out.append("  the estimates use delta and gamma only: time decay and a drop in implied volatility make "
               "them worse")
    for n in res["notes"]:
        out.append("  note: " + n)
    if len(res["candidates"]) > 1:
        out.append("")
        out.append("Runners-up:")
        for r in res["candidates"][1:]:
            out.append("  %-22s %s/%s  delta %.2f  spread %.1f%%  %dd" % (r["symbol"], _p(r["bid"]), _p(r["ask"]),
                                                                         r["delta"], r["spread_pct"], r["dte"]))
    out.append("")
    out.append("Next: options.py size sizes it by the premium; then trader-risk, then trader-broker asks you yes or no.")
    out.append("Education and tooling, not financial advice.")
    return "\n".join(out)


# ---------------------------------------------------------------- size

def size_option(op, cfg, cash=None, today=None):
    """Pure function: option plan + rules -> sizing dict (qty may be 0, with a refusal)."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    if not isinstance(op, dict) or not op.get("contract"):
        raise OptionsError("no option plan: run options.py pick --write first")
    sym = str(op["contract"].get("symbol", "")).upper()
    occ = parse_occ(sym)
    if not occ:
        raise OptionsError("the option plan's contract %r is not an option symbol" % sym)
    if today and op.get("date") and str(op["date"]) != today:
        raise OptionsError("the option plan is for %s and today is %s in New York: pick again with a fresh chain"
                           % (op["date"], today))
    if (occ["expiration"] - datetime.date.fromisoformat(today or op["date"])).days < 0:
        raise OptionsError("%s has expired" % sym)
    under = str(op.get("symbol") or occ["root"]).upper()
    if under in {str(b).upper() for b in c.get("blocked") or []}:
        raise OptionsError("%s is on your blocked list" % under)
    limit = _f(op.get("limit"))
    if not limit or limit <= 0:
        raise OptionsError("the option plan has no limit price")
    budget = _f(c.get("budget")) or 0
    if budget <= 0:
        raise OptionsError("no budget: set \"budget\" in trader/config.json")
    per = round(limit * MULTIPLIER, 2)
    buf = round(budget * float(c.get("cash_buffer_pct") or 0) / 100.0, 2)
    available, cash_note = budget - buf, "budget %s minus the %s cash buffer" % (money(budget), money(buf))
    if cash is not None and cash - buf < available - 0.005:
        available, cash_note = cash - buf, "cash %s in trader/portfolio.json minus the %s buffer" % (money(cash), money(buf))
    available = max(round(available, 2), 0.0)

    def n(usd):
        u, p = int(round(float(usd) * 100)), int(round(per * 100))
        return u // p if u > 0 and p > 0 else 0

    limits = []
    ml = _f(c.get("max_loss_per_trade_usd"))
    if ml:
        limits.append({"name": "max loss", "usd": ml, "contracts": n(ml),
                       "how": "%s max loss / %s a contract (the whole premium)" % (money(ml), money(per))})
    cap_pct = _f(c.get("max_position_pct"))
    if cap_pct:
        cap = round(budget * cap_pct / 100.0, 2)
        limits.append({"name": "position cap", "usd": cap, "contracts": n(cap),
                       "how": "%s%% of %s = %s / %s" % (_num(cap_pct), money(budget), money(cap), money(per))})
    mo = _f(c.get("max_order_usd"))
    if mo:
        limits.append({"name": "max order", "usd": mo, "contracts": n(mo), "how": "%s / %s" % (money(mo), money(per))})
    limits.append({"name": "cash", "usd": available, "contracts": n(available),
                   "how": "%s = %s / %s" % (cash_note, money(available), money(per))})
    qty = min(l["contracts"] for l in limits)
    bound = [l["name"] for l in limits if l["contracts"] == qty][0]
    for l in limits:
        l["binds"] = l["name"] == bound
    cost = round(qty * per, 2)
    u = op.get("underlying") or {}
    entry, stop, target = _f(u.get("entry")), _f(u.get("stop")), _f(u.get("target"))
    rr = None
    if entry and stop and target and abs(entry - stop) > EPS:
        rr = round(abs(target - entry) / abs(entry - stop), 2)
    refusal = None
    if not c.get("allow_options"):
        refusal = ("options are off (\"allow_options\": false in trader/config.json). Turn them on yourself "
                   "only once you know an option can go to zero; trader-risk blocks every option order until then.")
    elif qty == 0:
        if bound == "max loss":
            refusal = ("one contract of %s costs %s (%s x 100), more than your %s max loss per trade, and the "
                       "whole premium can be lost. No order. Skip it, pick a cheaper contract, or raise "
                       "max_loss_per_trade_usd only if you can afford to lose that much on one trade."
                       % (describe(sym), money(per), _p(limit), money(ml)))
        else:
            refusal = "one contract costs %s, more than your %s limit. No order." % (money(per), bound)
    elif rr is not None and _f(c.get("min_reward_risk")) and rr < float(c["min_reward_risk"]) - EPS:
        refusal = ("the stock plan's reward:risk is %.2f, under your minimum %s. No order." % (rr, _num(c["min_reward_risk"])))
    elif cost < float(c.get("min_order_usd") or 0) - 0.005:
        refusal = "%d contract%s is %s, under your minimum order. No order." % (qty, "" if qty == 1 else "s", money(cost))
    return {"symbol": sym, "underlying": under, "type": occ["type"], "description": describe(sym),
            "expiration": occ["expiration"].isoformat(), "strike": occ["strike"], "limit": limit,
            "cost_per_contract": per, "limits": limits, "qty": qty, "bound_by": bound, "cost": cost,
            "max_loss": cost, "stock": {"entry": entry, "stop": stop, "target": target, "reward_risk": rr},
            "estimate_at_stop": op.get("estimate_at_stop"), "estimate_at_target": op.get("estimate_at_target"),
            "flat_by": op.get("flat_by") or c.get("flat_by"), "setup": u.get("setup", ""),
            "contract": op.get("contract"), "refusal": refusal}


def option_order(s):
    """place_option_order arguments (strings) plus why and plan, or None."""
    if s["refusal"] or s["qty"] <= 0:
        return None
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "setup")
    k = s["contract"] or {}
    why = ("%s on %s: %d %s%s at %s, bound by your %s. The most it can lose is the premium, %s"
           % (setup, s["underlying"], s["qty"], s["description"], "" if s["qty"] == 1 else " contracts",
              _p(s["limit"]), s["bound_by"], money(s["max_loss"])))
    return {
        "symbol": s["symbol"], "side": "buy", "qty": str(int(s["qty"])), "type": "limit",
        "limit_price": _p(s["limit"]), "time_in_force": "day", "position_intent": "buy_to_open",
        "why": why,
        "plan": {"asset": "option", "underlying": s["underlying"], "option_type": s["type"],
                 "strike": s["strike"], "expiration": s["expiration"], "multiplier": MULTIPLIER,
                 "entry": s["stock"]["entry"], "stop": s["stock"]["stop"], "target": s["stock"]["target"],
                 "option_entry": s["limit"], "estimate_at_stop": s["estimate_at_stop"],
                 "estimate_at_target": s["estimate_at_target"], "max_loss": s["max_loss"],
                 "bid": k.get("bid"), "ask": k.get("ask"), "spread_pct": k.get("spread_pct"),
                 "delta": k.get("delta"), "dte": k.get("dte"), "setup": s["setup"], "flat_by": s["flat_by"]},
    }


def size_report(s, order):
    out = ["%s: %s at limit %s, %s a contract (100 shares x %s)."
           % (s["underlying"], s["description"], _p(s["limit"]), money(s["cost_per_contract"]), _p(s["limit"]))]
    st = s["stock"]
    if st["entry"]:
        out.append("Stock plan: entry %s, stop %s, target %s (reward:risk %s). The exit follows the stock, not the option."
                   % (_p(st["entry"]), _p(st["stop"]), _p(st["target"]),
                      ("%.2f" % st["reward_risk"]) if st["reward_risk"] is not None else "n/a"))
    out.append("")
    out.append("Limits (whole contracts; the smallest one wins):")
    for l in s["limits"]:
        out.append("  %-13s %-62s %3d%s" % (l["name"], l["how"], l["contracts"], "  <- binds" if l["binds"] else ""))
    out.append("")
    if order is None:
        out.append("No order: " + s["refusal"])
        out.append("Education and tooling, not financial advice.")
        return "\n".join(out)
    out.append("Size: %d contract%s = %s. Max loss: %s, the whole premium, if the option ends worthless."
               % (s["qty"], "" if s["qty"] == 1 else "s", money(s["cost"]), money(s["max_loss"])))
    if s["estimate_at_stop"] is not None and s["estimate_at_target"] is not None:
        out.append("Rough exit values: about %s at the stock's stop (lose about %s), about %s at its target "
                   "(make about %s)." % (_p(s["estimate_at_stop"]),
                                         money(max(s["qty"] * (s["limit"] - s["estimate_at_stop"]) * 100, 0)),
                                         _p(s["estimate_at_target"]),
                                         money(max(s["qty"] * (s["estimate_at_target"] - s["limit"]) * 100, 0))))
    out.append("The broker holds no stop for an option: trader-alerts rings on the stock's stop and target, "
               "and you sell with ticket.py flatten.")
    out.append("")
    out.append("Proposed order (place_option_order arguments, nothing has been placed):")
    out.append("  buy to open %s %s, limit %s, day" % (order["qty"], order["symbol"], order["limit_price"]))
    if s["flat_by"]:
        out.append("Flat by %s New York: sell whatever is still open (an option held overnight can gap to zero)."
                   % s["flat_by"])
    out.append("")
    out.append("Next: trader-risk checks it, then trader-broker asks you yes or no.")
    out.append("Education and tooling, not financial advice.")
    return "\n".join(out)


def write_orders(path, orders, cfg, source, now_utc):
    write_json(path, {
        "created_by": "trader-options", "created_at": utc_iso(now_utc), "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": "Proposals only. Nothing is placed until trader-risk passes each order and you say yes to it in the chat.",
        "source": source, "orders": orders})


# ---------------------------------------------------------------- commands

def cmd_pick(a):
    cfg = load_config(a.config)
    now = parse_now(a.now)
    today = to_eastern(now).date().isoformat()
    plan = read_json(a.plan, "plan", required=False)
    lv, kind = levels_from(plan, a)
    if lv["date"] and lv["date"] != today:
        raise OptionsError("the plan is for %s and today is %s in New York: make a new plan with trader-exit"
                           % (lv["date"], today))
    chain_path = a.chain or os.path.join("trader", "options", "chain-%s.json" % lv["symbol"])
    doc = read_json(chain_path, "option chain (save Alpaca's get_option_chain answer there)")
    cdoc = read_json(a.contracts, "contracts", required=False) if a.contracts else None
    snaps, oi = load_chain(doc, cdoc)
    res = pick(snaps, oi, lv, kind, cfg, datetime.date.fromisoformat(today), now, a.spot)
    op = option_plan(res["best"], lv, kind, cfg, a.limit, now, today) if res["best"] else None
    if op and a.write:
        write_json(a.write, op)
    if a.json:
        print(json.dumps({"pick": res, "plan": op}, indent=2))
    else:
        print(pick_report(res, op, lv, kind))
        if op and a.write:
            print("Wrote the option plan to %s" % a.write)
    return 0 if op else 1


def cmd_size(a):
    cfg = load_config(a.config)
    now = parse_now(a.now)
    today = to_eastern(now).date().isoformat()
    op = read_json(a.option_plan, "option plan (run options.py pick --write first)")
    cash = None
    pf = read_json(a.portfolio, "portfolio", required=False)
    if isinstance(pf, dict):
        cash = _f(pf.get("cash"))
    s = size_option(op, cfg, cash, today)
    order = option_order(s)
    if order and a.write:
        write_orders(a.write, [order], cfg, "trader/options/plan.json (%s %s)" % (s["symbol"], today), now)
    if a.json:
        print(json.dumps({"sizing": s, "orders": [order] if order else []}, indent=2))
    else:
        print(size_report(s, order))
        if order and a.write:
            print("Wrote 1 proposed option order to %s" % a.write)
    return 0 if order else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Pick and size a call or a put for a day trade (trader-options). "
                                             "Never places orders.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("pick", help="choose a contract from a saved chain")
    p.add_argument("symbol", nargs="?", help="the stock (default: the plan's)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--call", action="store_true", help="a call (needs a long plan)")
    g.add_argument("--put", action="store_true", help="a put (needs --entry, --stop above, --target below)")
    p.add_argument("--entry", type=float, help="the stock's entry, instead of trader/plan.json")
    p.add_argument("--stop", type=float, help="the stock's stop")
    p.add_argument("--target", type=float, help="the stock's target")
    p.add_argument("--setup", help="a name for the setup, for the ticket")
    p.add_argument("--spot", type=float, help="the stock's price now (default: the entry)")
    p.add_argument("--chain", help="saved get_option_chain answer (default trader/options/chain-SYMBOL.json)")
    p.add_argument("--contracts", help="saved get_option_contracts answer, for open interest")
    p.add_argument("--limit", default="ask", help="ask (default), mid, or a price")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-10-19 10:15\"")
    p.add_argument("--write", nargs="?", const="trader/options/plan.json", metavar="PATH")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("size", help="contracts that fit your max loss, and the order")
    p.add_argument("--option-plan", default="trader/options/plan.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--now")
    p.add_argument("--write", nargs="?", const="trader/orders.json", metavar="PATH")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"pick": cmd_pick, "size": cmd_size}[a.cmd](a)
    except OptionsError as e:
        print("options.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
