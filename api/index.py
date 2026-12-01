"""The dashboard as one Vercel serverless function (Python, standard library only).

GitHub Actions does the scanning (cloud_scan.py) and publishes the result to the repo's
`data` branch. This function serves the page, reads that result, and does the per-chart
work on demand: exit plan, replay, budget, risk check, backtest. Settings and the trade
journal are kept in the repo (trader/in/*.json on main) through the GitHub API.

Environment (set in Vercel -> Settings -> Environment Variables):
    DASH_PASSWORD   the dashboard password (HTTP Basic auth, any user name)
    GH_TOKEN        fine-grained GitHub token for this repo: Contents read/write, Actions read/write
    GH_REPO         "your-user/your-repo"
Without GH_TOKEN it uses local files in ORB_LOCAL (for testing on a PC).
It never places, sizes or sends an order.
"""
import base64
import concurrent.futures
import datetime as dt
import hmac
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import india  # noqa: E402
import india_risk  # noqa: E402

TICKER = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")
NOW_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}$")
WORKFLOW = "scan.yml"
TMP = Path(os.environ.get("TMPDIR", "/tmp")) / "orb"
MKT = {"name": "India (NSE)", "tz": "Asia/Kolkata", "tzlabel": "IST", "currency": "₹",
       "open": "09:15", "or_end": "09:30", "close": "15:30", "window": ["09:35", "15:05"],
       "watchlist": "data branch"}


# ---------------------------------------------------------------- storage

class Store:
    """GitHub repo (GH_TOKEN + GH_REPO) or a local folder (ORB_LOCAL) with the same layout."""

    def __init__(self):
        self.token = os.environ.get("GH_TOKEN", "")
        self.repo = os.environ.get("GH_REPO", "")
        self.local = Path(os.environ.get("ORB_LOCAL", ROOT / "_local"))

    @property
    def github(self):
        return bool(self.token and self.repo)

    def api(self, method, path, body=None):
        req = urllib.request.Request("https://api.github.com/repos/%s/%s" % (self.repo, path), method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "orb-dashboard"})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}

    def get(self, path, branch="main"):
        """(text, sha) or (None, None)."""
        if not self.github:
            f = self.local / branch / path
            return (f.read_text(encoding="utf-8"), None) if f.exists() else (None, None)
        try:
            d = self.api("GET", "contents/%s?ref=%s" % (urllib.parse.quote(path), branch))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, None
            raise
        return base64.b64decode(d["content"]).decode("utf-8"), d["sha"]

    def put(self, path, text, sha, message):
        if not self.github:
            f = self.local / "main" / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
            return
        body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": "main"}
        if sha:
            body["sha"] = sha
        self.api("PUT", "contents/" + urllib.parse.quote(path), body)

    def scan_running(self):
        if not self.github:
            return False
        try:
            runs = self.api("GET", "actions/workflows/%s/runs?per_page=1" % WORKFLOW).get("workflow_runs") or []
            return bool(runs) and runs[0].get("status") in ("queued", "in_progress", "waiting", "pending")
        except (urllib.error.URLError, ValueError):
            return False

    def dispatch(self, replay):
        if not self.github:
            raise RuntimeError("No GitHub token: set GH_TOKEN and GH_REPO in Vercel.")
        self.api("POST", "actions/workflows/%s/dispatches" % WORKFLOW,
                 {"ref": "main", "inputs": {"replay": replay or ""}})


STORE = Store()
STATE_FILES = ("trader/in/config.json", "trader/in/journal.json")


def pull_state():
    """Copy settings + journal from the repo into a temp project folder; return their shas."""
    shas = {}
    for p in STATE_FILES:
        text, sha = STORE.get(p)
        f = TMP / p
        f.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(text, encoding="utf-8")
        shas[p] = sha
    return shas


def push_state(path, shas, message):
    STORE.put(path, (TMP / path).read_text(encoding="utf-8"), shas.get(path), message)


def load_json(path, branch):
    text, _ = STORE.get(path, branch)
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


# ---------------------------------------------------------------- views

def next_slot(now):
    """The next scheduled scan (every 10 minutes at :05, :15, ... from 9:35 to 15:05 IST)."""
    t = now.replace(second=0, microsecond=0)
    t += dt.timedelta(minutes=(5 - t.minute % 10) % 10 or 10)
    if now.weekday() < 5 and dt.time(9, 35) <= t.time() <= dt.time(15, 5):
        return t.isoformat()
    return None


def state():
    now = india.now_ist()
    wl = load_json("watchlist.json", "data")
    st = load_json("status.json", "data") or {}
    first_seen = {}
    if wl:
        if wl.get("first_seen_day") == now.date().isoformat() and not wl.get("replay"):
            first_seen = wl.get("first_seen") or {}
        wl = {k: v for k, v in wl.items() if k not in ("first_seen", "first_seen_day")}
    return {
        "cloud": True, "now": now.isoformat(), "market": "in", "nse_list": "nifty500", "markets": ["in"],
        "auto": True, "mkt": MKT, "watchlist": wl, "first_seen": first_seen, "next_scan": next_slot(now),
        "scan": {"running": STORE.scan_running(), "started": st.get("started"), "finished": st.get("finished"),
                 "seconds": st.get("seconds"), "progress": "", "message": st.get("message", ""),
                 "ok": st.get("ok"), "replay": st.get("replay")},
        "backtest": {"running": False, "result": None},   # the cloud backtest answers its POST directly
    }


def plan_for(symbol):
    wl = load_json("watchlist.json", "data") or {}
    hit = next((h for h in wl.get("hits", []) if h["symbol"] == symbol), None)
    if not hit:
        return None, None, {"error": "%s is not in the current scan." % symbol}
    strat = india.STRATEGIES[wl.get("strategy", "v1")]
    day = dt.date.fromisoformat(wl["as_of"][:10])
    try:
        return wl, strat, {"plan": india.plan(hit, day, strat["target_r"]), "hit": hit}
    except india.NseError as e:
        return None, None, {"error": "Exit plan failed: %s" % e}


def budget(wl, plan):
    cfg = india_risk.load_config(TMP)
    order = india_risk.size(plan, cfg)
    return cfg, order, india_risk.check(plan, order, cfg, TMP, not wl.get("replay", True))


def analyze(symbol):
    wl, strat, got = plan_for(symbol)
    if "error" in got:
        return got
    pull_state()
    plan = got["plan"]
    try:
        tm = india.replay(plan, replays=3000, strat=strat)
    except (india.NseError, KeyError, IndexError, TypeError, OSError) as e:
        tm = {"error": "Replay failed: %s" % e}
    cfg, order, risk = budget(wl, plan)
    out = {"symbol": symbol, "hit": got["hit"], "plan": plan, "tm": tm, "order": order, "risk": risk}
    if "history" in tm:
        s = india_risk.success(tm["history"]["trades"], cfg)
        s.pop("rows")
        out["success"] = s
    return out


def backtest(limit):
    """The rule on ~60 days of up to `limit` scan stocks, fetched in parallel to fit the 60 s limit."""
    wl = load_json("watchlist.json", "data") or {}
    syms = [h["symbol"] for h in wl.get("hits", [])][:limit]
    if not syms:
        return {"error": "No scan yet: the backtest uses the stocks of the latest scan."}
    pull_state()
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        got = dict(zip(syms, ex.map(lambda s: _safe_sessions(s), syms)))
    def cached(sym):   # india_risk.backtest fetches one by one; hand it the parallel results instead
        if got.get(sym):
            return got[sym]
        raise india.NseError("no data for %s" % sym)

    real, pause = india.sessions_60d, india.PAUSE
    india.sessions_60d, india.PAUSE = cached, 0
    try:
        india_risk.backtest(TMP, syms, dt.date.fromisoformat(wl["as_of"][:10]))
    finally:
        india.sessions_60d, india.PAUSE = real, pause
    return {"result": india_risk.BACKTEST["result"]}


def _safe_sessions(sym):
    try:
        return india.sessions_60d(sym)
    except (india.NseError, KeyError, IndexError, TypeError, OSError):
        return None


# ---------------------------------------------------------------- HTTP

class handler(BaseHTTPRequestHandler):  # Vercel's Python runtime looks for this name
    def log_message(self, *a):
        pass

    def route(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        path = url.path
        if path.startswith("/api/index"):        # rewritten by vercel.json: the real path is in ?route=
            path = (q.pop("route", ["/"])[0]) or "/"
        return path, q

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        pw = os.environ.get("DASH_PASSWORD", "")
        if len(pw) < 8:
            self.send(500, {"error": "Set DASH_PASSWORD (8+ characters) in Vercel environment variables."})
            return False
        got = self.headers.get("Authorization", "")
        if got.startswith("Basic "):
            try:
                user_pw = base64.b64decode(got[6:]).decode("utf-8")
            except ValueError:
                user_pw = ""
            if hmac.compare_digest(user_pw.partition(":")[2].encode(), pw.encode()):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="ORB dashboard", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self.authed():
            return
        path, q = self.route()
        try:
            if path in ("/", "/index.html"):
                return self.send(200, (ROOT / "public" / "index.html").read_bytes(), "text/html")
            if path == "/health":
                return self.send(200, {"ok": True, "github": STORE.github})
            if path == "/api/state":
                return self.send(200, state())
            if path == "/api/analyze":
                sym = (q.get("symbol") or [""])[0].upper()
                if not TICKER.match(sym):
                    return self.send(400, {"error": "bad ticker"})
                return self.send(200, analyze(sym))
            if path == "/api/config":
                pull_state()
                return self.send(200, india_risk.load_config(TMP))
            return self.send(404, {"error": "not found"})
        except (urllib.error.URLError, OSError, ValueError) as e:
            return self.send(502, {"error": "Upstream problem: %s" % e})

    def do_POST(self):
        if not self.authed():
            return
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self.send(415, {"error": "JSON only"})
        path, _ = self.route()
        n = min(int(self.headers.get("Content-Length") or 0), 4096)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        try:
            if path == "/api/config":
                shas = pull_state()
                try:
                    cfg = india_risk.save_config(TMP, body)
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
                push_state("trader/in/config.json", shas, "settings: update")
                return self.send(200, cfg)
            if path == "/api/taken":
                sym = str(body.get("symbol", "")).upper()
                wl, _, got = plan_for(sym)
                if "error" in got:
                    return self.send(400, got)
                shas = pull_state()
                _, order, risk = budget(wl, got["plan"])
                if risk["verdict"] != "PASS":
                    return self.send(409, {"error": "Only a trade that passed the risk check can be logged."})
                journal = india_risk.record_taken(TMP, order)
                push_state("trader/in/journal.json", shas, "journal: %s" % sym)
                return self.send(200, {"journal": journal})
            if path == "/api/scan":
                replay = (body.get("replay") or "").strip()
                if replay and not NOW_RE.match(replay):
                    return self.send(400, {"error": 'replay wants "YYYY-MM-DD HH:MM" (IST)'})
                STORE.dispatch(replay)
                return self.send(202, {"started": True,
                                       "note": "GitHub starts the scan in about a minute; it takes 1-2 minutes."})
            if path == "/api/backtest":
                return self.send(200, backtest(min(int(body.get("limit") or 40), 40)))
            if path in ("/api/market", "/api/auto"):
                return self.send(200, {"market": "in", "auto": True})   # fixed in the cloud version
            return self.send(404, {"error": "not found"})
        except RuntimeError as e:
            return self.send(400, {"error": str(e)})
        except (urllib.error.URLError, OSError, ValueError) as e:
            return self.send(502, {"error": "Upstream problem: %s" % e})
