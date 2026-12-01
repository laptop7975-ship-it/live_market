"""NSE (India) opening-range breakout scan, exit plan and replay for the dashboard.

Same rules as the US trader-* skills, moved to the NSE session (IST):
  session 9:15-15:30, opening range = the first 15 minutes (9:15, 9:20, 9:25
  five-minute bars), trigger = the first completed bar from 9:30 that CLOSES
  above the range high, no new entries after 15:00, flat by 15:15 (brokers
  square off intraday positions around 15:15-15:20).

Data: NSE's public equity lists (nsearchives.nseindia.com) and Yahoo Finance's
free, unofficial chart endpoints (SYMBOL.NS). Holidays are read from the data:
no bars today means the market did not trade. Standard library only.
It never places, sizes or sends an order.
"""
import datetime as dt
import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
LISTS = {
    "nifty500": "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "all": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
}
OPEN, OR_END, FIRST_TRIGGER = dt.time(9, 15), dt.time(9, 30), dt.time(9, 35)
CLOSE = dt.time(15, 30)
NO_ENTRIES_AFTER, FLAT_BY = dt.time(15, 0), dt.time(15, 15)
BAR = dt.timedelta(minutes=5)
TICK = 0.05
SESSION_BARS = 75          # 9:15 ... 15:25 bar starts
PAUSE = 0.3

# The rule sets. v1 = every first close above the 15-minute range high (the original rule).
# v2 = the filters that held up best on unseen days in scripts/orb_research.py (Nifty 500,
# Sep-Dec 2026): entry by 10:05, relative volume >= 1.5x, >= Rs 100 crore average daily
# turnover, no more than 0.3% above the range high, no fixed target (stop or 3:15 PM).
# It was chosen with the unseen days in view and on only ~17 of them: treat it as unproven.
STRATEGIES = {
    "v1": {"name": "v1: every breakout", "last_bar": 68, "min_rvol": 0.0, "min_cr": 0.0,
           "max_ext": 99.0, "target_r": 2.0},
    "v2": {"name": "v2: early, high volume, liquid (unproven)", "last_bar": 9, "min_rvol": 1.5,
           "min_cr": 100.0, "max_ext": 0.3, "target_r": None},
}


class NseError(Exception):
    pass


def now_ist():
    return dt.datetime.now(IST)


def fmt_time(t):
    return t.strftime("%I:%M %p").lstrip("0")


def bar_index(t):
    """0 for the 9:15 bar, 1 for 9:20 ..."""
    return (t.hour * 60 + t.minute - (OPEN.hour * 60 + OPEN.minute)) // 5


# ---------------------------------------------------------------- network

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def yahoo(path):
    """query2 first, query1 on a 429 or 5xx, one retry after 5 s on a 429."""
    last = None
    for attempt, host in enumerate(("query2", "query1", "query1")):
        try:
            return json.loads(http_get("https://%s.finance.yahoo.com%s" % (host, path)))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 and attempt == 1:
                time.sleep(5)
            elif e.code < 500 and e.code != 429:
                raise NseError("Yahoo said %s for %s" % (e.code, path.split("?")[0]))
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = e
    raise NseError("Yahoo not reachable: %s" % last)


def universe(project, kind="all"):
    """NSE symbols: 'all' = every EQ-series stock, 'nifty500' = the Nifty 500. Cached 7 days."""
    path = Path(project) / "trader" / "in" / ("universe-%s.txt" % kind)
    if path.exists() and time.time() - path.stat().st_mtime < 7 * 86400:
        return [l.split("|")[0] for l in path.read_text(encoding="utf-8").splitlines() if l]
    text = http_get(LISTS[kind]).decode("utf-8", "replace")
    rows = [r.split(",") for r in text.splitlines()[1:] if r.strip()]
    if kind == "all":   # SYMBOL,NAME,SERIES,...  keep EQ (BE/BZ are trade-for-trade: no intraday)
        keep = [(r[0].strip(), r[1].strip()) for r in rows if len(r) > 2 and r[2].strip() == "EQ"]
    else:               # Company Name,Industry,Symbol,Series,ISIN
        keep = [(r[-3].strip(), r[0].strip()) for r in rows if len(r) >= 5]
    if len(keep) < 100:
        raise NseError("NSE symbol list looks wrong (%d rows)" % len(keep))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join("%s|%s" % k for k in keep) + "\n", encoding="utf-8")
    return [k[0] for k in keep]


def ysym(sym):
    return urllib.parse.quote(sym + ".NS", safe=".")


def parse_bars(res, day, cutoff=None):
    """One Yahoo result -> {bar start time: (o, h, l, c, v)} for `day`, complete bars only."""
    ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    out = {}
    for i, t in enumerate(ts):
        d = dt.datetime.fromtimestamp(t, IST)
        if d.date() != day or d.second or d.minute % 5 or not (OPEN <= d.time() < CLOSE):
            continue
        if cutoff and d + BAR > cutoff:
            continue
        c = (q.get("close") or [None] * len(ts))[i]
        if c is None:
            continue
        get = lambda k: (q.get(k) or [None] * len(ts))[i]
        out[d.time()] = (get("open") or c, get("high") or c, get("low") or c, c, get("volume") or 0)
    return out


# ---------------------------------------------------------------- scan

def scan(project, kind="all", now=None, max_confirm=200, min_price=50.0, progress=print, strategy="v1"):
    """Opening-range breakouts on NSE so far today (or at `now`, IST). Writes trader/in/watchlist.json."""
    real_now = now_ist()
    strat = STRATEGIES[strategy]
    replay = now is not None
    now = now or real_now
    day = now.date()
    if now.weekday() >= 5:
        raise NseError("%s is a weekend: NSE is closed." % now.strftime("%a %d %b"))
    if now.time() < dt.time(9, 35):
        raise NseError("It is %s IST: the opening range runs 9:15 to 9:30 and the first bar after it "
                       "closes at 9:35. Scan after 9:35." % fmt_time(now))
    cutoff_t = min(now.time(), NO_ENTRIES_AFTER) if now.time() < CLOSE else NO_ENTRIES_AFTER
    cutoff = dt.datetime.combine(day, cutoff_t, IST)
    rng = "1d" if day == real_now.date() else "5d"
    if (real_now.date() - day).days > 6:
        raise NseError("Replay works for the last 5 sessions only (5-minute bars).")

    syms = universe(project, kind)
    progress("universe: %d NSE symbols" % len(syms))
    t0, cands, failed, usable = time.time(), [], 0, 0
    last_bar = None   # newest complete bar seen: how far behind the clock Yahoo is
    batches = [syms[i:i + 20] for i in range(0, len(syms), 20)]
    for n, batch in enumerate(batches, 1):
        try:
            got = yahoo("/v7/finance/spark?symbols=%s&range=%s&interval=5m"
                        % (",".join(ysym(s) for s in batch), rng))
        except NseError:
            failed += len(batch)
            continue
        for item in (got.get("spark") or {}).get("result") or []:
            sym = item.get("symbol", "").replace(".NS", "")
            resp = (item.get("response") or [{}])[0]
            meta = resp.get("meta") or {}
            bars = parse_bars(resp, day, cutoff)
            if bars:
                last_bar = max(last_bar or OPEN, max(bars))
            rb = [bars.get(t) for t in (dt.time(9, 15), dt.time(9, 20), dt.time(9, 25))]
            if not all(rb):
                continue
            last = max(bars.items())[1][3]
            if last < min_price:
                continue
            usable += 1
            top = max(b[3] for b in rb)
            if any(b[3] >= top for t, b in bars.items() if t >= OR_END):
                cands.append((last * (meta.get("regularMarketVolume") or 0), sym))
        if n % 20 == 0:
            progress("spark %d of %d requests" % (n, len(batches)))
        time.sleep(PAUSE)

    if usable == 0 and failed < len(syms) / 2:
        raise NseError("No NSE bars for %s: the market is closed (holiday?)." % day.strftime("%a %d %b"))
    cands.sort(reverse=True)
    check = cands if not max_confirm else cands[:max_confirm]
    hits = []
    for n, (_, sym) in enumerate(check, 1):
        try:
            res = yahoo("/v8/finance/chart/%s?range=1mo&interval=5m" % ysym(sym))["chart"]["result"][0]
        except (NseError, KeyError, IndexError, TypeError):
            failed += 1
            continue
        hit = orb_hit(sym, res, day, cutoff, strat)
        if hit:
            hits.append(hit)
        if n % 50 == 0:
            progress("stage 2: %d v8 charts so far" % n)
        time.sleep(PAUSE)
    hits.sort(key=lambda h: (h["bar_start"], h["symbol"]))
    wl = {
        "created_by": "dashboard/india", "market": "in", "mode": "orb", "replay": replay,
        "strategy": strategy, "strategy_name": strat["name"],
        "as_of": "%s %s IST" % (day.isoformat(), cutoff_t.strftime("%H:%M")),
        "universe": len(syms), "scanned": usable, "failed": failed,
        "unconfirmed": len(cands) - len(check), "list": kind, "seconds": round(time.time() - t0),
        "or_minutes": 15, "interval": "5m", "source": "yahoo", "filters": {"min_price": min_price},
        "hits": hits,
        "last_bar_end": fmt_time((dt.datetime.combine(day, last_bar) + BAR).time()) if last_bar else None,
        "data_lag_min": (max(0, round((real_now - (dt.datetime.combine(day, last_bar, IST) + BAR)).total_seconds() / 60))
                         if last_bar and not replay and real_now.time() < NO_ENTRIES_AFTER else None),
        "note": "A scan is a list of charts that match a rule, not a list of stocks to buy.",
    }
    out = Path(project) / "trader" / "in" / "watchlist.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(wl, indent=1), encoding="utf-8")
    return wl


def as_list(bars, day):
    return [bars.get((dt.datetime.combine(day, OPEN) + i * BAR).time()) for i in range(SESSION_BARS)]


def features(b, prior, i):
    """Relative volume so far (vs the same bars of the last 10 sessions) and average daily turnover."""
    prev = [p for p in prior[-10:] if p]
    cum = sum(x[4] for x in b[:i + 1] if x)
    cums = [sum(x[4] for x in p[:i + 1] if x) for p in prev]
    base = sum(cums) / len(cums) if cums else 0
    turn = [sum(x[3] * x[4] for x in p if x) for p in prev]
    return {"rvol": round(cum / base, 2) if base else None,
            "turnover_cr": round(sum(turn) / len(turn) / 1e7, 1) if turn else None}


def trigger(b, prior, strat):
    """The first bar after the 15-minute range that closes above its high, if the rule's filters pass.

    Only the FIRST close above counts: a filtered-out first trigger means no trade that day."""
    if not all(b[:3]):
        return None
    hi, lo = max(x[1] for x in b[:3]), min(x[2] for x in b[:3])
    i = next((i for i in range(3, 69) if b[i] and b[i][3] > hi), None)   # 68 = the 14:55 bar
    if i is None:
        return None
    f = features(b, prior, i)
    f["ext_pct"] = round((b[i][3] / hi - 1) * 100, 2)
    ok = (i <= strat["last_bar"] and f["ext_pct"] <= strat["max_ext"]
          and (strat["min_rvol"] <= 0 or (f["rvol"] or 0) >= strat["min_rvol"])
          and (strat["min_cr"] <= 0 or (f["turnover_cr"] or 0) >= strat["min_cr"]))
    return (i, hi, lo, f) if ok else None


def orb_hit(sym, res, day, cutoff, strat):
    """One Yahoo chart (a month of 5-minute bars) -> today's hit under the rule, or None."""
    b = as_list(parse_bars(res, day, cutoff), day)
    days = sorted({dt.datetime.fromtimestamp(t, IST).date() for t in res.get("timestamp") or []})
    prior = []
    for d in days:
        if d < day:
            bars = parse_bars(res, d)
            if len(bars) >= SESSION_BARS - 3:
                prior.append(as_list(bars, d))
    got = trigger(b, prior, strat)
    if not got:
        return None
    i, hi, lo, f = got
    t = (dt.datetime.combine(day, OPEN) + i * BAR).time()
    c = b[i][3]
    return {"symbol": sym, "setups": ["orb"], "price": round(c, 2),
            "at": fmt_time((dt.datetime.combine(day, t) + BAR).time()),
            "bar_start": t.strftime("%H:%M"), "bar_index": i,
            "or_high": round(hi, 2), "or_low": round(lo, 2),
            "pct_over": round((c / hi - 1) * 100, 2), "rvol": f["rvol"], "turnover_cr": f["turnover_cr"]}


# ---------------------------------------------------------------- plan

def to_tick(x, how=round):
    return round(how(round(x / TICK, 6)) * TICK, 2)


def plan(hit, day, target_r=2.0):
    entry = hit["price"]
    mid = (hit["or_high"] + hit["or_low"]) / 2
    stop = to_tick(mid, math.floor)
    risk = round(entry - stop, 2)
    warnings = []
    if risk <= 0:
        raise NseError("The stop (%.2f) is not below the entry (%.2f)." % (stop, entry))
    if risk < 4 * TICK:
        warnings.append("The stop is only %.2f under the entry: a normal spread can hit it." % risk)
    target = to_tick(entry + target_r * risk, math.ceil) if target_r else None
    if day != now_ist().date():
        warnings.append("This plan is for %s, not today (%s)." % (day, now_ist().date()))
    return {
        "created_by": "dashboard/india", "symbol": hit["symbol"], "side": "buy", "date": day.isoformat(),
        "setup": "orb", "entry": entry, "entry_time": hit["at"], "entry_bar": hit["bar_index"],
        "interval": "5m", "opening_range": {"high": hit["or_high"], "low": hit["or_low"], "minutes": 15},
        "stop": stop, "stop_rule": "or_mid", "stop_label": "opening-range midpoint",
        "stop_detail": "(₹%.2f + ₹%.2f) / 2 = ₹%.2f, down to the ₹0.05 tick" % (hit["or_high"], hit["or_low"], stop),
        "target": target, "target_r": target_r,
        "target_label": ("%gR" % target_r) if target_r else "none: exit at the stop or 3:15 PM",
        "risk_per_share": risk, "reward_risk": round((target - entry) / risk, 2) if target else None,
        "flat_by": FLAT_BY.strftime("%H:%M"), "warnings": warnings,
        "note": "A stop is a plan, not a guarantee: a gap or a fast market can fill past it.",
    }


# ---------------------------------------------------------------- replay

def sessions_60d(sym):
    res = yahoo("/v8/finance/chart/%s?range=60d&interval=5m" % ysym(sym))["chart"]["result"][0]
    days = sorted({dt.datetime.fromtimestamp(t, IST).date() for t in res.get("timestamp") or []})
    out = {}
    for d in days:
        bars = parse_bars(res, d)
        if len(bars) >= SESSION_BARS - 3:
            out[d] = [bars.get((dt.datetime.combine(d, OPEN) + i * BAR).time()) for i in range(SESSION_BARS)]
    return out


def replay(p, replays=5000, seed=19, window=2, strat=None):
    """Monte Carlo of the rest of the session from the stock's own bars, plus the rule on every past session."""
    day = dt.date.fromisoformat(p["date"])
    allsess = sessions_60d(p["symbol"])
    pool = {d: b for d, b in allsess.items() if d < day}
    if len(pool) < 15:
        raise NseError("Only %d full past sessions of 5-minute bars: too few to replay." % len(pool))
    entry, stop, target, risk = p["entry"], p["stop"], p["target"], p["risk_per_share"]
    k = p["entry_bar"]
    last = bar_index((dt.datetime.combine(day, FLAT_BY) - BAR).time())
    steps = list(range(k + 1, last + 1))
    if not steps:
        raise NseError("The entry is at or after the flat-by time: nothing left to replay.")

    moves = {}   # bar index -> list of (close, high, low) relative to the previous close
    for b in pool.values():
        for j in range(1, SESSION_BARS):
            if b[j] and b[j - 1]:
                pc = b[j - 1][3]
                moves.setdefault(j, []).append((b[j][3] / pc, b[j][1] / pc, b[j][2] / pc))
    rnd = random.Random(seed)
    cols = [[] for _ in steps]
    hit_t = hit_s = 0
    total_r = 0.0
    for _ in range(replays):
        px, done = entry, None
        for si, j in enumerate(steps):
            jj = min(SESSION_BARS - 1, max(1, j + rnd.randint(-window, window)))
            rc, rh, rl = rnd.choice(moves.get(jj) or moves[j])
            hi, lo, px = px * rh, px * rl, px * rc
            if done is None:
                if lo <= stop:
                    done = "stop"
                elif target and hi >= target:
                    done = "target"
            cols[si].append(px)
        if done == "stop":
            hit_s += 1
            total_r -= 1
        elif done == "target":
            hit_t += 1
            total_r += p["target_r"]
        else:
            total_r += (px - entry) / risk

    def pct(sorted_col, q):
        return round(sorted_col[min(len(sorted_col) - 1, int(q * len(sorted_col)))], 2)

    bands = [[entry] * 5]
    for col in cols:
        col.sort()
        bands.append([pct(col, q) for q in (0.05, 0.25, 0.5, 0.75, 0.95)])
    times = [(dt.datetime.combine(day, OPEN) + j * BAR + BAR).strftime("%H:%M") for j in [k] + steps]
    mc = {"replays": replays, "seed": seed, "window": window, "bars_left": len(steps),
          "p_target": round(hit_t / replays, 4), "p_stop": round(hit_s / replays, 4),
          "p_neither": round(1 - (hit_t + hit_s) / replays, 4), "avg_R": round(total_r / replays, 3),
          "bands": bands, "band_times": times, "until": FLAT_BY.strftime("%H:%M"), "no_target": target is None,
          "pool_sessions": len(pool), "pool_from": min(pool).isoformat(), "pool_to": max(pool).isoformat()}
    hist = history(pool, strat or STRATEGIES["v1"])
    return {"created_by": "dashboard/india", "plan": p, "mc": mc, "history": hist,
            "verdict": verdict(mc, hist), "verdict_notes": [
                "Built from %d past sessions, %s to %s, drawing each 5-minute bar from the same time of day "
                "(± %d bars). Seed %d, so anyone can repeat it." % (len(pool), mc["pool_from"], mc["pool_to"], window, seed),
                "%.1f%% of replays hit neither by %s: those close at the flat-by price." % (mc["p_neither"] * 100, mc["until"])],
            "note": "A simulation of the last ~60 days, not a prediction."}


def history(pool, strat):
    """The same rule on each past session: range, first close above (filtered), or-mid stop, target or none, flat by."""
    flat = bar_index((dt.datetime.combine(dt.date.today(), FLAT_BY) - BAR).time())
    target_r = strat["target_r"]
    out = {"sessions": len(pool), "triggered": 0, "target": 0, "stop": 0, "close": 0, "avg_R": 0.0, "trades": []}
    total = 0.0
    days = sorted(pool)
    for k, d in enumerate(days):
        b = pool[d]
        got = trigger(b, [pool[x] for x in days[max(0, k - 10):k]], strat)
        if not got:
            continue
        i, hi, lo, _ = got
        entry = b[i][3]
        stop = to_tick((hi + lo) / 2, math.floor)
        risk = entry - stop
        if risk <= 0:
            continue
        target = entry + target_r * risk if target_r else None
        outcome, r, px = "close", None, None
        for j in range(i + 1, flat + 1):
            if not b[j]:
                continue
            if b[j][2] <= stop:
                outcome, r, px = "stop", -1.0, stop
                break
            if target and b[j][1] >= target:
                outcome, r, px = "target", target_r, target
                break
        if r is None:
            px = next((b[j][3] for j in range(flat, i, -1) if b[j]), entry)
            r = (px - entry) / risk
        out["triggered"] += 1
        out[outcome] += 1
        total += r
        out["trades"].append({"date": d.isoformat(), "entry": round(entry, 2), "stop": round(stop, 2),
                              "target": round(target, 2) if target else None, "exit": round(px, 2),
                              "outcome": outcome, "R": round(r, 2)})
    out["avg_R"] = round(total / out["triggered"], 3) if out["triggered"] else 0.0
    return out


def verdict(mc, hist):
    t, s = mc["p_target"], mc["p_stop"]
    if mc.get("no_target"):
        lean = ("Leans up" if mc["avg_R"] > 0.15 else "Leans down" if mc["avg_R"] < -0.15 else "Close to a coin flip")
        return "%s (no fixed target): stop first %.1f%%, otherwise out at 3:15 PM; average %+.2fR." % (
            lean, s * 100, mc["avg_R"])
    if mc["avg_R"] > 0.15 and t > s:
        lean = "Leans toward the target"
    elif mc["avg_R"] < -0.15 or s > t * 1.5:
        lean = "Leans toward the stop"
    else:
        lean = "Close to a coin flip"
    h = hist
    past = ("; on the past sessions the rule fired %d times: %d targets, %d stops, %d still open"
            % (h["triggered"], h["target"], h["stop"], h["close"])) if h["triggered"] else ""
    return "%s: target first %.1f%% vs stop first %.1f%%, average %+.2fR%s." % (lean, t * 100, s * 100, mc["avg_R"], past)
