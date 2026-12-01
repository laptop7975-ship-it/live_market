"""Budget, charges, risk check and success rate for NSE intraday (MIS) trades.

Sizes one long intraday order to your capital and your max loss per trade,
with Indian charges included (brokerage, STT, exchange, SEBI, stamp duty,
GST), checks it against your limits (PASS or BLOCK, with the reason), keeps a
journal of the trades you mark as taken so the daily limits hold, and
measures how the opening-range rule did on past sessions after charges.

Nothing here places an order. It is arithmetic on public data, not advice.
"""
import datetime as dt
import json
import math
import threading
import time
from pathlib import Path

import india

DEFAULTS = {
    "capital": 100000.0,          # ₹ in the trading account
    "max_loss_per_trade": 500.0,  # ₹ lost if the stop fills, charges included
    "daily_loss_limit": 1500.0,   # ₹ total risk of today's trades
    "max_trades_per_day": 3,
    "min_reward_risk": 1.5,
    "position_cap_pct": 50.0,     # % of buying power in one stock
    "cash_buffer_pct": 10.0,      # % of capital never used
    "leverage": 1.0,              # 1 = no margin. Up to 5 = MIS margin (needs your OK)
    "allow_margin": False,
    "blocked": [],                # tickers you never trade
    "strategy": "v1",             # "v1" every breakout, "v2" filtered (see india.STRATEGIES)
    "charges": {                  # intraday equity, discount-broker style; edit to your broker
        "brokerage_pct": 0.03, "brokerage_cap": 20.0,     # per executed order
        "stt_sell_pct": 0.025, "exchange_pct": 0.00297,   # NSE transaction charge
        "sebi_per_crore": 10.0, "stamp_buy_pct": 0.003, "gst_pct": 18.0,
    },
}
LOCK = threading.Lock()


# ---------------------------------------------------------------- config & journal

def cfg_path(project):
    return Path(project) / "trader" / "in" / "config.json"


def load_config(project):
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        saved = json.loads(cfg_path(project).read_text(encoding="utf-8"))
        cfg.update({k: v for k, v in saved.items() if k in DEFAULTS and k != "charges"})
        cfg["charges"].update({k: v for k, v in (saved.get("charges") or {}).items() if k in DEFAULTS["charges"]})
    except (OSError, ValueError):
        pass
    return cfg


def save_config(project, new):
    """Validate at the boundary: numbers in range, tickers plain."""
    cfg = load_config(project)
    num = lambda k, lo, hi: min(hi, max(lo, float(new[k]))) if k in new else cfg[k]
    try:
        cfg["capital"] = num("capital", 1000, 1e9)
        cfg["max_loss_per_trade"] = num("max_loss_per_trade", 10, 1e8)
        cfg["daily_loss_limit"] = num("daily_loss_limit", 10, 1e8)
        cfg["max_trades_per_day"] = int(num("max_trades_per_day", 1, 50))
        cfg["min_reward_risk"] = num("min_reward_risk", 0.5, 10)
        cfg["position_cap_pct"] = num("position_cap_pct", 1, 100)
        cfg["cash_buffer_pct"] = num("cash_buffer_pct", 0, 90)
        cfg["leverage"] = num("leverage", 1, 5)
        cfg["allow_margin"] = bool(new.get("allow_margin", cfg["allow_margin"]))
        if new.get("strategy") in india.STRATEGIES:
            cfg["strategy"] = new["strategy"]
        if "blocked" in new:
            raw = new["blocked"] if isinstance(new["blocked"], list) else str(new["blocked"]).split(",")
            cfg["blocked"] = sorted({s.strip().upper() for s in raw if s.strip().replace("&", "").replace("-", "").isalnum()})
        for k, v in (new.get("charges") or {}).items():
            if k in DEFAULTS["charges"]:
                cfg["charges"][k] = min(1e6, max(0.0, float(v)))
    except (TypeError, ValueError):
        raise ValueError("settings must be numbers")
    if not cfg["allow_margin"]:
        cfg["leverage"] = 1.0
    path = cfg_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return cfg


def journal_path(project):
    return Path(project) / "trader" / "in" / "journal.json"


def today_trades(project, day=None):
    day = (day or india.now_ist().date()).isoformat()
    try:
        return json.loads(journal_path(project).read_text(encoding="utf-8")).get(day, [])
    except (OSError, ValueError):
        return []


def record_taken(project, order):
    """Log a trade you took yourself (on your broker) so the daily limits count it."""
    with LOCK:
        path = journal_path(project)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        day = india.now_ist().date().isoformat()
        data.setdefault(day, []).append({k: order[k] for k in ("symbol", "qty", "entry", "stop", "target", "max_loss")}
                                        | {"time": india.now_ist().strftime("%H:%M")})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        return data[day]


# ---------------------------------------------------------------- charges & sizing

def charges(qty, buy, sell, c):
    """Round-trip intraday charges in ₹ for qty shares bought at buy and sold at sell."""
    bv, sv = qty * buy, qty * sell
    brk = sum(min(c["brokerage_cap"], v * c["brokerage_pct"] / 100) for v in (bv, sv))
    stt = sv * c["stt_sell_pct"] / 100
    exch = (bv + sv) * c["exchange_pct"] / 100
    sebi = (bv + sv) * c["sebi_per_crore"] / 1e7
    stamp = bv * c["stamp_buy_pct"] / 100
    gst = (brk + exch + sebi) * c["gst_pct"] / 100
    total = brk + stt + exch + sebi + stamp + gst
    return {"brokerage": round(brk, 2), "stt": round(stt, 2), "exchange": round(exch, 2), "sebi": round(sebi, 2),
            "stamp": round(stamp, 2), "gst": round(gst, 2), "total": round(total, 2)}


def size(plan, cfg):
    """Whole shares inside four limits; says which one decided it."""
    entry, stop, target = plan["entry"], plan["stop"], plan["target"]
    risk = entry - stop
    buying_power = cfg["capital"] * (1 - cfg["cash_buffer_pct"] / 100) * cfg["leverage"]
    limits = {
        "max loss per trade": math.floor(cfg["max_loss_per_trade"] / risk) if risk > 0 else 0,
        "position cap": math.floor(buying_power * cfg["position_cap_pct"] / 100 / entry),
        "buying power": math.floor(buying_power / entry),
    }
    qty, why = min((v, k) for k, v in limits.items())
    # charges come out of the max loss too: step down until loss at stop + charges fits
    while qty > 0 and qty * risk + charges(qty, entry, stop, cfg["charges"])["total"] > cfg["max_loss_per_trade"]:
        qty -= 1
        why = "max loss per trade (with charges)"
    qty = max(qty, 0)
    c_stop = charges(qty, entry, stop, cfg["charges"])
    c_tgt = charges(qty, entry, target, cfg["charges"]) if target else None
    value = round(qty * entry, 2)
    return {
        "symbol": plan["symbol"], "side": "buy", "product": "MIS (intraday)", "qty": qty,
        "entry": entry, "stop": stop, "target": target, "value": value,
        "margin": round(value / cfg["leverage"], 2), "leverage": cfg["leverage"], "decided_by": why,
        "limits": limits, "max_loss": round(qty * risk + c_stop["total"], 2),
        "gross_reward": round(qty * (target - entry), 2) if target else None,
        "net_reward": round(qty * (target - entry) - c_tgt["total"], 2) if target else None,
        "charges_at_stop": c_stop, "charges_at_target": c_tgt,
        "net_rr": (round((qty * (target - entry) - c_tgt["total"]) / (qty * risk + c_stop["total"]), 2)
                   if qty and target else None),
        "flat_by": plan["flat_by"], "buying_power": round(buying_power, 2),
        "note": "Order idea: buy %d %s MIS, stop-loss %.2f, %s, square off by %s IST. Nothing was placed."
                % (qty, plan["symbol"], stop, ("target %.2f" % target) if target else "no target", plan["flat_by"]),
    }


# ---------------------------------------------------------------- risk check

def check(plan, order, cfg, project, live_day):
    """PASS only when every rule holds. Returns {verdict, rules[]}."""
    now = india.now_ist()
    taken = today_trades(project)
    used = sum(t["max_loss"] for t in taken)
    rules = []

    def rule(name, ok, detail):
        rules.append({"rule": name, "ok": bool(ok), "detail": detail})

    rule("Signal is from today's live scan", plan["date"] == now.date().isoformat() and live_day,
         "plan date %s, today %s" % (plan["date"], now.date())
         + ("" if live_day else " (from a replay scan: run a live scan before acting)")
         + ("" if plan["date"] == now.date().isoformat() else " (an old signal: never trade it)"))
    in_window = now.weekday() < 5 and india.FIRST_TRIGGER <= now.time() <= india.NO_ENTRIES_AFTER
    rule("Inside the entry window", in_window, "new entries 9:35 AM to 3:00 PM IST; now %s" % india.fmt_time(now))
    rule("A stop is set below the entry", plan["stop"] < plan["entry"], "stop ₹%.2f vs entry ₹%.2f" % (plan["stop"], plan["entry"]))
    rule("At least 1 share fits", order["qty"] >= 1,
         "%d shares (decided by %s)" % (order["qty"], order["decided_by"]))
    rule("Loss at stop fits max loss per trade", order["max_loss"] <= cfg["max_loss_per_trade"],
         "₹%.2f incl. ₹%.2f charges vs limit ₹%.0f" % (order["max_loss"], order["charges_at_stop"]["total"], cfg["max_loss_per_trade"]))
    if order["net_rr"] is None:
        rule("Reward : risk after charges", True,
             "no fixed target (v2): exit at the stop or 3:15 PM, so the minimum is not applied")
    else:
        rule("Reward : risk after charges", order["net_rr"] >= cfg["min_reward_risk"],
             "%.2f vs minimum %.2f" % (order["net_rr"], cfg["min_reward_risk"]))
    rule("Daily loss limit", used + order["max_loss"] <= cfg["daily_loss_limit"],
         "today ₹%.0f used + ₹%.0f = ₹%.0f vs ₹%.0f" % (used, order["max_loss"], used + order["max_loss"], cfg["daily_loss_limit"]))
    rule("Trades per day", len(taken) < cfg["max_trades_per_day"],
         "%d taken today, limit %d" % (len(taken), cfg["max_trades_per_day"]))
    rule("Not already in this stock today", all(t["symbol"] != plan["symbol"] for t in taken),
         "one trade per stock per day")
    rule("Not a blocked ticker", plan["symbol"] not in cfg["blocked"], "blocked: %s" % (", ".join(cfg["blocked"]) or "none"))
    rule("Margin only if you allowed it", cfg["leverage"] <= 1 or cfg["allow_margin"],
         "leverage %.1fx" % cfg["leverage"] + (" (MIS margin is ON: losses can exceed what the stop suggests on a gap)"
                                               if cfg["leverage"] > 1 else ""))
    rule("Position fits buying power", order["value"] <= order["buying_power"],
         "₹%.0f vs ₹%.0f" % (order["value"], order["buying_power"]))
    for w in plan.get("warnings") or []:
        if "spread" in w:
            rule("Stop is wider than the spread", False, w)
    verdict = "PASS" if all(r["ok"] for r in rules) else "BLOCK"
    return {"verdict": verdict, "rules": rules, "used_today": round(used, 2), "taken_today": len(taken),
            "note": "PASS is a rules check, not a recommendation."}


# ---------------------------------------------------------------- success rate

def success(trades, cfg):
    """The rule's past trades, sized with your settings, after charges."""
    rows, wins, net_total, risked = [], 0, 0.0, 0.0
    for t in trades:
        o = size({"symbol": "", "entry": t["entry"], "stop": t["stop"], "target": t["target"], "flat_by": ""}, cfg)
        if o["qty"] < 1:
            continue
        ch = charges(o["qty"], t["entry"], t["exit"], cfg["charges"])["total"]
        net = o["qty"] * (t["exit"] - t["entry"]) - ch
        wins += net > 0
        net_total += net
        risked += o["max_loss"]
        rows.append(dict(t, qty=o["qty"], net=round(net, 2)))
    n = len(rows)
    return {"trades": n, "target_hits": sum(r["outcome"] == "target" for r in rows),
            "stops": sum(r["outcome"] == "stop" for r in rows),
            "win_rate": round(wins / n, 4) if n else None,          # net P&L > 0 after charges
            "target_rate": round(sum(r["outcome"] == "target" for r in rows) / n, 4) if n else None,
            "net_total": round(net_total, 2), "avg_net": round(net_total / n, 2) if n else None,
            "avg_net_R": round(net_total / risked, 3) if risked else None, "rows": rows}


BACKTEST = {"running": False, "done": 0, "total": 0, "result": None, "error": "", "started": None}


def backtest(project, symbols, before_day):
    """The opening-range rule on ~60 days of every symbol, after charges. Runs in a thread."""
    cfg = load_config(project)
    BACKTEST.update(running=True, done=0, total=len(symbols), result=None, error="",
                    started=india.now_ist().isoformat())
    per, all_trades = [], []
    try:
        for sym in symbols:
            try:
                pool = {d: b for d, b in india.sessions_60d(sym).items() if d < before_day}
                h = india.history(pool, india.STRATEGIES[cfg["strategy"]])
                s = success(h["trades"], cfg)
                if s["trades"]:
                    per.append({k: s[k] for k in ("trades", "win_rate", "target_rate", "net_total", "avg_net_R")} | {"symbol": sym})
                    all_trades += [dict(r, symbol=sym) for r in s["rows"]]
            except (india.NseError, KeyError, IndexError, TypeError, OSError):
                pass
            BACKTEST["done"] += 1
            time.sleep(india.PAUSE)
        n = len(all_trades)
        wins = sum(t["net"] > 0 for t in all_trades)
        by_day = {}
        for t in all_trades:
            by_day[t["date"]] = by_day.get(t["date"], 0) + t["net"]
        BACKTEST["result"] = {
            "symbols": len(symbols), "with_trades": len(per), "trades": n,
            "win_rate": round(wins / n, 4) if n else None,
            "target_rate": round(sum(t["outcome"] == "target" for t in all_trades) / n, 4) if n else None,
            "stop_rate": round(sum(t["outcome"] == "stop" for t in all_trades) / n, 4) if n else None,
            "avg_net": round(sum(t["net"] for t in all_trades) / n, 2) if n else None,
            "green_days": sum(v > 0 for v in by_day.values()), "days": len(by_day),
            "best": sorted(per, key=lambda p: -p["net_total"])[:5],
            "worst": sorted(per, key=lambda p: p["net_total"])[:5],
            "before": before_day.isoformat(), "strategy": india.STRATEGIES[cfg["strategy"]]["name"],
            "note": "Past ~60 sessions, every stock that broke its range, one trade each per day, sized with your settings, "
                    "after charges. Stops assumed to fill at the stop; real fills can be worse. Not a prediction.",
        }
    finally:
        BACKTEST["running"] = False
