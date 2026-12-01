"""One NSE opening-range scan, run by GitHub Actions every ~10 minutes in market hours.

Writes out/watchlist.json and out/status.json; the workflow force-pushes them to the
`data` branch, where the Vercel site reads them. Outside 9:35-15:05 IST it does nothing.

    REPLAY="2026-12-01 10:15" python cloud_scan.py    # a past session (last 5 days)
"""
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "lib"))
import india  # noqa: E402
import india_risk  # noqa: E402

OUT = ROOT / "out"


def main():
    OUT.mkdir(exist_ok=True)
    replay = (os.environ.get("REPLAY") or "").strip()
    now = india.now_ist()
    if replay:
        when = dt.datetime.strptime(replay, "%Y-%m-%d %H:%M").replace(tzinfo=india.IST)
    else:
        when = None
        if now.weekday() >= 5 or not (dt.time(9, 35) <= now.time() <= dt.time(15, 5)):
            print("Outside 9:35-15:05 IST on a weekday: nothing to do.")
            return 0
    cfg = india_risk.load_config(ROOT)
    prev = {}
    prev_path = ROOT / "prev" / "watchlist.json"   # the last scan, fetched by the workflow
    if prev_path.exists():
        try:
            prev = json.loads(prev_path.read_text(encoding="utf-8"))
        except ValueError:
            prev = {}
    t0 = time.time()
    status = {"started": now.isoformat(), "replay": replay or None}
    try:
        wl = india.scan(ROOT, "nifty500", now=when, max_confirm=200, progress=print,
                        strategy=cfg.get("strategy", "v1"))
    except india.NseError as e:
        status.update(ok=False, message=str(e))
        wl = None
    except Exception as e:  # report it on the site rather than failing silently
        status.update(ok=False, message="Scan failed: %s" % e)
        wl = None
    status.update(finished=india.now_ist().isoformat(), seconds=round(time.time() - t0))
    if wl is not None:
        # NEW badges: when each symbol first showed up today (live scans only)
        seen = {}
        if not replay and (prev.get("first_seen_day") == now.date().isoformat()):
            seen = dict(prev.get("first_seen") or {})
        stamp = now.strftime("%H:%M")
        for h in wl["hits"]:
            seen.setdefault(h["symbol"], stamp)
        wl["first_seen"], wl["first_seen_day"] = seen, now.date().isoformat()
        status.update(ok=bool(wl["hits"]), message="Fetched %d NSE symbols; %d usable charts; %d breakouts." % (
            wl["universe"], wl["scanned"], len(wl["hits"])))
        if wl.get("data_lag_min") is not None:
            status["message"] += " Data lag %d min." % wl["data_lag_min"]
        (OUT / "watchlist.json").write_text(json.dumps(wl), encoding="utf-8")
    elif prev:
        (OUT / "watchlist.json").write_text(json.dumps(prev), encoding="utf-8")   # keep the last good list
    (OUT / "status.json").write_text(json.dumps(status), encoding="utf-8")
    print(status["message"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
