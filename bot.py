#!/usr/bin/env python3
"""
OANDA RSI auto-trader — runs once per call (GitHub Actions starts it every 30 minutes).

Strategy: COMBINED trend + pull-back + range system (see the STRATEGY block below)
  * 4-hour trend filter, ADX market-type filter, RSI + candle-colour + Bollinger entries
  * London/New York hours (24 h for JPY/AUD/NZD pairs), max 2 trades per currency, max trades per day, pause after a loss
  * Stop 1.5 x ATR, target 3 x ATR (trend) or 2 x ATR (range), break-even at +1R
  * Position size so that hitting the stop loses RISK_PCT of the account
  * BACKTEST=1 replays ~100 days and compares it with the old RSI rule
Safety:
  * Practice account by default — trades real money only if OANDA_ENV=live
  * One trade per pair, at most MAX_OPEN trades open at once
  * Pauses for the day after losing DAILY_STOP_PCT of the account (closed trades today)
  * Skips a pair when its spread is too wide
  * Set the GitHub variable BOT_PAUSED=1 to stop new trades (open trades keep their stop/target)
Only the Python standard library is used, so nothing has to be installed.
"""
import json, os, sys, time, urllib.request, urllib.error, smtplib, ssl
from email.mime.text import MIMEText
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:
    NY = timezone(timedelta(hours=-5))

TOKEN = os.environ.get("OANDA_TOKEN", "").strip()
ACCOUNT = os.environ.get("OANDA_ACCOUNT", "").strip()
ENV = os.environ.get("OANDA_ENV", "practice").strip().lower()
API = "https://api-fxtrade.oanda.com" if ENV == "live" else "https://api-fxpractice.oanda.com"

PAIRS = [p.strip() for p in os.environ.get("PAIRS", "EUR_USD,GBP_USD,USD_JPY,USD_CAD,AUD_USD").split(",") if p.strip()]
GRANULARITY = os.environ.get("GRANULARITY", "M30")
RSI_LEN, ATR_LEN = 14, 14
RSI_LOW, RSI_HIGH = float(os.environ.get("RSI_LOW", 30)), float(os.environ.get("RSI_HIGH", 70))
RISK_PCT = float(os.environ.get("RISK_PCT", 2.0))
DAILY_STOP_PCT = float(os.environ.get("DAILY_STOP_PCT", 6.0))
MAX_OPEN = int(os.environ.get("MAX_OPEN", 3))
SL_ATR, TP_ATR = 1.5, 2.0
MAX_SPREAD_ATR = 0.25          # skip if the spread is more than 25% of one ATR
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
PAUSED = os.environ.get("BOT_PAUSED", "0").strip() in ("1", "true", "yes")
HIDE_MONEY = os.environ.get("HIDE_MONEY", "0") == "1"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()   # phone notifications through the free ntfy app (secret topic name)


def notify(title, msg, tags="robot", priority="default"):
    """Push a notification to the phone (ntfy.sh). Never stops the robot if it fails."""
    if not NTFY_TOPIC:
        return
    try:
        req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=msg.encode("utf-8"), method="POST",
                                     headers={"Title": title.encode("ascii", "ignore").decode(), "Tags": tags, "Priority": priority})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        log(f"(notification not sent: {e})")


# e-mail: a summary every cycle + a daily report at the forex close (5 PM New York)
EMAIL_TO = os.environ.get("EMAIL_TO", "").strip()
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_PASS = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
TRIGGER = os.environ.get("TRIGGER", "")                 # GitHub event: only cron-job.org / manual runs send e-mails (no duplicates from the backup schedule)
REPORT = {"rows": [], "opened": [], "closed": [], "notes": [], "nav": None, "home": "", "open": []}


def send_email(subject, body):
    if not (EMAIL_TO and GMAIL_USER and GMAIL_PASS):
        return
    try:
        msg = MIMEText(body, "plain", "utf-8"); msg["Subject"] = subject; msg["From"] = f"OANDA Robot <{GMAIL_USER}>"; msg["To"] = EMAIL_TO
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as srv:
            srv.login(GMAIL_USER, GMAIL_PASS); srv.sendmail(GMAIL_USER, [a.strip() for a in EMAIL_TO.split(",")], msg.as_string())
        log(f"E-mail sent: {subject}")
    except Exception as e:
        log(f"(e-mail not sent: {e})")


BACKTEST = os.environ.get("BACKTEST", "false").strip().lower() in ("1", "true", "yes")
TEST_TRADE = os.environ.get("TEST_TRADE", "false").strip().lower() in ("1", "true", "yes")   # one tiny demo trade, Practice only   # public repo: logs are visible to everyone, so hide amounts


def money(x, cur=""):
    return "***" if HIDE_MONEY else f"{x:,.2f} {cur}".strip()


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC] {msg}", flush=True)


def api(method, path, body=None):
    """Call the OANDA v20 REST API and return the JSON reply (retries twice on network errors)."""
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", "Accept-Datetime-Format": "RFC3339"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(3); continue
            raise RuntimeError(f"OANDA {method} {path} -> HTTP {e.code}: {detail}")
        except urllib.error.URLError as e:
            if attempt < 2:
                time.sleep(3); continue
            raise RuntimeError(f"OANDA unreachable: {e}")


# ---------- indicators ----------
def rsi(closes, n=RSI_LEN):
    """Wilder's RSI of the last value."""
    if len(closes) < n + 1:
        return None
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def atr(candles, n=ATR_LEN):
    """Wilder's Average True Range of the last value."""
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < n:
        return None
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def candles(pair, gran=None, count=300, price="M"):
    j = api("GET", f"/v3/instruments/{pair}/candles?granularity={gran or GRANULARITY}&count={count}&price={price}")
    out = []
    for c in j.get("candles", []):
        if not c.get("complete"):
            continue
        x = {"o": float(c["mid"]["o"]), "h": float(c["mid"]["h"]), "l": float(c["mid"]["l"]), "c": float(c["mid"]["c"]), "time": c["time"]}
        if "ask" in c and "bid" in c:
            x["sp"] = float(c["ask"]["o"]) - float(c["bid"]["o"])      # real spread when the candle opened
        out.append(x)
    return out


# ======================================================================
#  COMBINED STRATEGY  ("trend + pullback + range" with filters)
# ----------------------------------------------------------------------
#  1. Big trend   : 4-hour EMA50 vs EMA200 -> UP / DOWN / FLAT
#  2. Market type : ADX(14) on 30-min candles -> trending (>= ADX_TREND) or ranging (< ADX_RANGE)
#  3a. TREND mode : buy pull-backs in an UP trend (sell rallies in a DOWN trend):
#                   price above EMA50, RSI dipped under 45 and turns back up,
#                   the signal candle closes green (red for sells)
#  3b. RANGE mode : only when the 4-hour trend is not against us:
#                   candle closed outside the Bollinger band (20, 2) with RSI < 35 (> 65),
#                   next candle closes back inside the band
#  4. Filters     : London + New York hours only, spread < 20% of ATR,
#                   no 2 trades sharing a currency, 2 h pause on a pair after a loss
#  5. Exits       : stop 1.5 x ATR · target 3 x ATR (trend) / 2 x ATR (range)
#                   stop moved to break-even once the trade is +1R
# ======================================================================
ADX_TREND, ADX_RANGE = float(os.environ.get("ADX_TREND", 22)), float(os.environ.get("ADX_RANGE", 18))
SESSION_UTC = tuple(int(x) for x in os.environ.get("SESSION_UTC", "7-20").split("-"))   # trade between 07:00 and 20:00 UTC
COOLDOWN_MIN = 120
PULLBACK_RSI = float(os.environ.get("PULLBACK_RSI", 45))   # trend mode: RSI dips under this (over 100-this for sells) then turns
RANGE_RSI = float(os.environ.get("RANGE_RSI", 35))         # range mode: RSI under this (over 100-this) at the band
MAX_PER_CCY = int(os.environ.get("MAX_PER_CCY", 2))        # at most N open trades that use the same currency
MAX_PER_DAY = int(os.environ.get("MAX_PER_DAY", 20))       # at most N new robot trades per day (UTC)
ASIA_CCY = {"JPY", "AUD", "NZD"}                           # pairs with these currencies also trade in the Asian session


def ema_series(vals, n):
    out, k, e = [None] * len(vals), 2 / (n + 1), None
    for i, v in enumerate(vals):
        if i == n - 1:
            e = sum(vals[:n]) / n
        elif i >= n:
            e = v * k + e * (1 - k)
        out[i] = e
    return out


def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    l = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n, len(g)):
        ag, al = (ag * (n - 1) + g[i]) / n, (al * (n - 1) + l[i]) / n
        out[i + 1] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr_adx_series(cs, n=14):
    """Wilder ATR and ADX for every candle."""
    N = len(cs); atr_o, adx_o = [None] * N, [None] * N
    tr, pdm, mdm = [0.0] * N, [0.0] * N, [0.0] * N
    for i in range(1, N):
        h, l, pc = cs[i]["h"], cs[i]["l"], cs[i - 1]["c"]
        tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - cs[i - 1]["h"], cs[i - 1]["l"] - l
        pdm[i] = up if up > dn and up > 0 else 0.0
        mdm[i] = dn if dn > up and dn > 0 else 0.0
    if N <= 2 * n:
        return atr_o, adx_o
    s_tr, s_p, s_m = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(mdm[1:n + 1])
    a = s_tr / n; dxs = []; adx = None
    for i in range(n, N):
        if i > n:
            s_tr = s_tr - s_tr / n + tr[i]; s_p = s_p - s_p / n + pdm[i]; s_m = s_m - s_m / n + mdm[i]
            a = (a * (n - 1) + tr[i]) / n
        atr_o[i] = a
        pdi, mdi = (100 * s_p / s_tr, 100 * s_m / s_tr) if s_tr else (0, 0)
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0
        if adx is None:
            dxs.append(dx)
            if len(dxs) == n:
                adx = sum(dxs) / n
        else:
            adx = (adx * (n - 1) + dx) / n
        adx_o[i] = adx
    return atr_o, adx_o


def bb_series(closes, n=20, k=2.0):
    up, lo, mid = [None] * len(closes), [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]; m = sum(w) / n
        sd = (sum((x - m) ** 2 for x in w) / n) ** 0.5
        up[i], lo[i], mid[i] = m + k * sd, m - k * sd, m
    return up, lo, mid


def indicators(cs):
    c = [x["c"] for x in cs]
    atr_s, adx_s = atr_adx_series(cs)
    up, lo, mid = bb_series(c)
    return {"ema50": ema_series(c, 50), "ema200": ema_series(c, 200), "rsi": rsi_series(c), "atr": atr_s, "adx": adx_s, "bbu": up, "bbl": lo, "bbm": mid}


def trend_series(h4):
    """4-hour trend for every H4 candle: +1 up, -1 down, 0 flat."""
    c = [x["c"] for x in h4]; e50, e200 = ema_series(c, 50), ema_series(c, 200)
    out = []
    for i in range(len(c)):
        if e200[i] is None:
            out.append(0)
        elif e50[i] > e200[i] and c[i] > e200[i]:
            out.append(1)
        elif e50[i] < e200[i] and c[i] < e200[i]:
            out.append(-1)
        else:
            out.append(0)
    return out


def in_session(t, pair=""):
    """London + New York hours; pairs with JPY/AUD/NZD trade around the clock except the 21-23 UTC roll-over (wide spreads)."""
    if t.weekday() >= 5:
        return False
    if ASIA_CCY & set(pair.split("_")):
        return not (21 <= t.hour < 23)
    a, b = SESSION_UTC
    return a <= t.hour < b


# ---- strategy variants (the back-test compares them all; STRATEGY picks the one that trades live) ----
VARIANTS = {
    "A": {"name": "30-min combined, strict", "gran": "M30", "htf": "H4", "adxT": 22, "adxR": 18, "pb": 45, "rr": 35, "trend": True, "range": True, "brk": False, "sl": 1.5, "tp": 3.0, "session": True},
    "B": {"name": "30-min combined, loose", "gran": "M30", "htf": "H4", "adxT": 20, "adxR": 20, "pb": 48, "rr": 38, "trend": True, "range": True, "brk": False, "sl": 1.5, "tp": 3.0, "session": True},
    "C": {"name": "1-hour combined, strict", "gran": "H1", "htf": "H4", "adxT": 22, "adxR": 18, "pb": 45, "rr": 35, "trend": True, "range": True, "brk": False, "sl": 1.5, "tp": 3.0, "session": True},
    "D": {"name": "1-hour trend pull-back only", "gran": "H1", "htf": "H4", "adxT": 22, "adxR": 0, "pb": 45, "rr": 35, "trend": True, "range": False, "brk": False, "sl": 1.5, "tp": 3.0, "session": True},
    "E": {"name": "4-hour trend pull-back only", "gran": "H4", "htf": "D", "adxT": 20, "adxR": 0, "pb": 45, "rr": 35, "trend": True, "range": False, "brk": False, "sl": 1.5, "tp": 3.0, "session": False},
    "F": {"name": "4-hour breakout (Donchian 20)", "gran": "H4", "htf": "D", "adxT": 0, "adxR": 0, "pb": 45, "rr": 35, "trend": False, "range": False, "brk": True, "sl": 2.0, "tp": 4.0, "session": False},
    # daily trend following ("Turtle" style): break of the N-day high/low in the direction of the 200-day EMA, no target, trailing stop
    "G": {"name": "DAILY trend following (55-day breakout, 3 ATR trailing stop)", "gran": "D", "htf": "self", "adxT": 0, "adxR": 0, "pb": 45, "rr": 35, "trend": False, "range": False, "brk": True, "n": 55, "sl": 3.0, "tp": 0, "trail": True, "session": False},
    "H": {"name": "DAILY trend following (20-day breakout, 3 ATR trailing stop)", "gran": "D", "htf": "self", "adxT": 0, "adxR": 0, "pb": 45, "rr": 35, "trend": False, "range": False, "brk": True, "n": 20, "sl": 3.0, "tp": 0, "trail": True, "session": False},
}
STRATEGY = os.environ.get("STRATEGY", "").strip().upper()
LIVE = dict(VARIANTS.get(STRATEGY) or {"name": "custom (trader.yml values)", "gran": GRANULARITY, "htf": "H4", "adxT": ADX_TREND, "adxR": ADX_RANGE, "pb": PULLBACK_RSI, "rr": RANGE_RSI,
                                     "trend": True, "range": True, "brk": False, "sl": 1.5, "tp": 3.0, "session": True})


def signal(cs, ind, i, trend, P=None):
    """Signal on the completed candle i. Returns None or {side, kind, sl, tp, why}."""
    P = P or LIVE
    if i < 21 or ind["adx"][i] is None or ind["ema50"][i] is None or ind["rsi"][i - 1] is None or ind["bbl"][i - 1] is None:
        return None
    c, o = cs[i]["c"], cs[i]["o"]
    r, rp, adx, e50 = ind["rsi"][i], ind["rsi"][i - 1], ind["adx"][i], ind["ema50"][i]
    green, red = c > o, c < o
    # A) TREND pull-back
    if P["trend"] and adx >= P["adxT"]:
        lo, hi = P["pb"], 100 - P["pb"]
        if trend == 1 and c > e50 and rp < lo <= r and green:
            return {"side": "BUY", "kind": "trend", "sl": P["sl"], "tp": P["tp"], "why": f"uptrend pull-back · ADX {adx:.0f} · RSI {rp:.0f}->{r:.0f}"}
        if trend == -1 and c < e50 and rp > hi >= r and red:
            return {"side": "SELL", "kind": "trend", "sl": P["sl"], "tp": P["tp"], "why": f"downtrend rally · ADX {adx:.0f} · RSI {rp:.0f}->{r:.0f}"}
    # B) RANGE bounce off the Bollinger band
    if P["range"] and adx < P["adxR"]:
        pc = cs[i - 1]["c"]
        if trend >= 0 and pc < ind["bbl"][i - 1] and rp < P["rr"] and c > ind["bbl"][i] and green:
            return {"side": "BUY", "kind": "range", "sl": P["sl"], "tp": 2.0, "why": f"range bounce at lower band · ADX {adx:.0f} · RSI {rp:.0f}"}
        if trend <= 0 and pc > ind["bbu"][i - 1] and rp > 100 - P["rr"] and c < ind["bbu"][i] and red:
            return {"side": "SELL", "kind": "range", "sl": P["sl"], "tp": 2.0, "why": f"range rejection at upper band · ADX {adx:.0f} · RSI {rp:.0f}"}
    # C) BREAKOUT of the last 20 candles, in the direction of the daily trend
    if P["brk"]:
        n = P.get("n", 20)
        if i < n:
            return None
        hh = max(x["h"] for x in cs[i - n:i]); ll = min(x["l"] for x in cs[i - n:i])
        kind = "daily-trend" if P.get("trail") else "breakout"
        if trend == 1 and c > hh:
            return {"side": "BUY", "kind": kind, "sl": P["sl"], "tp": P["tp"], "trail": P.get("trail", False), "why": f"broke the {n}-candle high {hh:.5g}"}
        if trend == -1 and c < ll:
            return {"side": "SELL", "kind": kind, "sl": P["sl"], "tp": P["tp"], "trail": P.get("trail", False), "why": f"broke the {n}-candle low {ll:.5g}"}
    return None


def ptime(s):
    return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- back-test
def backtest(pairs, count=5000):
    """Replays history for every strategy variant (A-F) and the old RSI rule.
    Costs: the real historical spread of each entry candle. Results in R (1R = the amount risked per trade).
    'Recent 30%' = the newest part of the data, a check that a variant did not just get lucky early on."""
    def sim(cs, entries):
        res, busy_to = [], -1
        for e in entries:
            i = e["i"]
            if i <= busy_to or i + 1 >= len(cs):
                continue
            a = e["atr"]; buy = e["side"] == "BUY"; entry = cs[i + 1]["o"]; cost = e.get("cost", cs[i + 1].get("sp", 0))
            sl = entry - e["sl"] * a if buy else entry + e["sl"] * a
            tp = (entry + e["tp"] * a if buy else entry - e["tp"] * a) if e["tp"] else None
            risk = e["sl"] * a; moved = False; out = None; best = entry; trail = e.get("trail")
            for j in range(i + 1, min(len(cs), i + 1 + e["maxc"])):
                h, l = cs[j]["h"], cs[j]["l"]
                if (l <= sl) if buy else (h >= sl):        # worst case first when both are touched
                    fill = min(sl, cs[j]["o"]) if buy else max(sl, cs[j]["o"])   # a gap through the stop fills at the open
                    out = (fill - entry) if buy else (entry - fill); break
                if tp is not None and ((h >= tp) if buy else (l <= tp)):
                    out = (tp - entry) if buy else (entry - tp); break
                if trail:                                   # trailing stop follows the best price
                    best = max(best, h) if buy else min(best, l)
                    sl = max(sl, best - e["sl"] * a) if buy else min(sl, best + e["sl"] * a)
                elif not moved and ((h - entry) if buy else (entry - l)) >= risk:
                    sl, moved = entry, True
            if out is None:
                j = min(len(cs) - 1, i + e["maxc"]); out = (cs[j]["c"] - entry) if buy else (entry - cs[j]["c"])
            res.append(((out - cost) / risk, i >= e["split"])); busy_to = j
        return res

    def stats(rs):
        if not rs:
            return {"n": 0, "win": 0, "R": 0, "pf": 0, "dd": 0, "rec": 0}
        v = [x for x, _ in rs]; w = [x for x in v if x > 0]; l = [x for x in v if x <= 0]
        eq = pk = dd = 0
        for x in v:
            eq += x; pk = max(pk, eq); dd = max(dd, pk - eq)
        return {"n": len(v), "win": 100 * len(w) / len(v), "R": sum(v), "pf": (sum(w) / -sum(l)) if l and sum(l) else 99, "dd": dd,
                "rec": sum(x for x, late in rs if late)}

    data = {}
    for pair in pairs:
        for g in ("M30", "H1", "H4", "D"):
            try:
                data[(pair, g)] = candles(pair, g, count, price="MBA")
            except Exception as e:
                log(f"{pair} {g}: {e}"); data[(pair, g)] = []
    results, per_pair = {}, {}
    for key, P in list(VARIANTS.items()) + [("OLD", None)]:
        allr = []
        for pair in pairs:
            gran = P["gran"] if P else "M30"; cs = data[(pair, gran)]
            if len(cs) < 300:
                continue
            ind = indicators(cs); entries = []; split = int(len(cs) * 0.7)
            maxc = {"M30": 96, "H1": 72, "H4": 60, "D": 260}[gran]
            sps = sorted(x.get("sp", 0) for x in cs); med_sp = sps[len(sps) // 2] if sps else 0
            if P:
                step = {"M30": timedelta(minutes=30), "H1": timedelta(hours=1), "H4": timedelta(hours=4), "D": timedelta(days=1)}[gran]
                if P["htf"] == "self":                    # trend = this chart's own 200-candle EMA
                    htf = cs; e200 = ind["ema200"]
                    tr = [0 if e200[q] is None else (1 if cs[q]["c"] > e200[q] else -1) for q in range(len(cs))]
                    hend = [ptime(x["time"]) + step for x in cs]
                else:
                    htf = data[(pair, P["htf"])]; tr = trend_series(htf)
                    hdur = {"H4": timedelta(hours=4), "D": timedelta(days=1)}[P["htf"]]
                    hend = [ptime(x["time"]) + hdur for x in htf]
            k = -1
            for i in range(len(cs)):
                if ind["atr"][i] is None:
                    continue
                if P is None:
                    r = ind["rsi"][i]
                    if r is not None and (r < 35 or r > 65):
                        entries.append({"i": i, "side": "BUY" if r < 35 else "SELL", "sl": 1.5, "tp": 2.0, "atr": ind["atr"][i], "maxc": maxc, "split": split})
                    continue
                t_close = ptime(cs[i]["time"]) + step
                while k + 1 < len(htf) and hend[k + 1] <= t_close:
                    k += 1
                if P["session"] and not in_session(t_close, pair):
                    continue
                sg = signal(cs, ind, i, tr[k] if k >= 0 else 0, P)
                if sg:
                    entries.append({"i": i, "side": sg["side"], "sl": sg["sl"], "tp": sg["tp"], "trail": sg.get("trail"), "atr": ind["atr"][i], "maxc": maxc, "split": split,
                                    **({"cost": med_sp * 1.5} if gran == "D" else {})})   # daily entries: typical spread +50% (avoid the 5 PM roll-over spike)
            rs = sim(cs, entries); allr += rs; per_pair[(key, pair)] = stats(rs)
        results[key] = stats(allr)
    days = {g: (ptime(data[(pairs[0], g)][-1]["time"]) - ptime(data[(pairs[0], g)][0]["time"])).days for g in ("M30", "H1", "H4", "D") if data.get((pairs[0], g))}
    lines = [f"Back-test, real spreads, 1R = risk per trade. History: 30-min {days.get('M30')} d · 1-hour {days.get('H1')} d · 4-hour {round(days.get('H4', 0) / 365, 1)} y · daily {round(days.get('D', 0) / 365, 1)} y", ""]
    best = max(VARIANTS, key=lambda k: (results[k]["R"] > 0 and results[k]["rec"] > 0, results[k]["pf"]))
    for key in list(VARIANTS) + ["OLD"]:
        r = results[key]; name = VARIANTS[key]["name"] if key in VARIANTS else "old RSI 35/65"
        mark = " ◀ LIVE" if key == STRATEGY else ""
        lines.append(f"{key} {name}{mark}\n   {r['n']} trades · {r['win']:.0f}% wins · {r['R']:+.1f}R · PF {r['pf']:.2f} · recent 30% {r['rec']:+.1f}R · worst drop {r['dd']:.1f}R")
    lines += ["", f"Best: {best} ({VARIANTS[best]['name']})" + (" — but it still loses money" if results[best]["R"] <= 0 else "")]
    text = "\n".join(lines); log(text)
    detail = ["", "Per pair (R):", "pair      " + " ".join(f"{k:>7}" for k in list(VARIANTS) + ["OLD"])]
    for pair in pairs:
        detail.append(f"{pair:9} " + " ".join(f"{per_pair.get((k, pair), {'R': 0})['R']:+7.1f}" for k in list(VARIANTS) + ["OLD"]))
    log("\n".join(detail))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("## Back-test\n```\n" + text + "\n" + "\n".join(detail) + "\n```\n")
    notify("Robot back-test: all strategies", text, tags="bar_chart")
    return 0
# ======================================================================


def fmt_price(x, precision):
    return f"{x:.{precision}f}"


def test_trade(home, pair="EUR_USD", units=100):
    """Open one tiny trade with the same order type, stop-loss and take-profit the robot uses — to prove it works."""
    if ENV == "live":
        log("Test trade refused: only allowed on the Practice account."); return 1
    cs = candles(pair); r, a = rsi([c["c"] for c in cs]), atr(cs)
    px = api("GET", f"/v3/accounts/{ACCOUNT}/pricing?instruments={pair}")["prices"][0]
    if not px.get("tradeable", True):
        log(f"Test trade: {pair} market is closed right now."); return 0
    prec = int(api("GET", f"/v3/accounts/{ACCOUNT}/instruments?instruments={pair}")["instruments"][0]["displayPrecision"])
    bid, ask = float(px["bids"][0]["price"]), float(px["asks"][0]["price"])
    side = "BUY" if r < 50 else "SELL"                       # lean the same way as the RSI rule
    entry = ask if side == "BUY" else bid
    sl = entry - SL_ATR * a if side == "BUY" else entry + SL_ATR * a
    tp = entry + TP_ATR * a if side == "BUY" else entry - TP_ATR * a
    order = {"order": {"type": "MARKET", "instrument": pair, "units": str(units if side == "BUY" else -units), "timeInForce": "FOK", "positionFill": "DEFAULT",
                       "stopLossOnFill": {"price": fmt_price(sl, prec), "timeInForce": "GTC"}, "takeProfitOnFill": {"price": fmt_price(tp, prec), "timeInForce": "GTC"},
                       "clientExtensions": {"tag": "rsi-bot", "comment": f"TEST RSI {r:.1f}"}}}
    log(f"TEST TRADE {pair}: RSI {r:.1f} · {side} {units} units · SL {fmt_price(sl, prec)} · TP {fmt_price(tp, prec)}")
    res = api("POST", f"/v3/accounts/{ACCOUNT}/orders", order)
    if "orderFillTransaction" in res:
        f = res["orderFillTransaction"]; log(f"TEST TRADE FILLED at {f.get('price')} (trade {f.get('tradeOpened', {}).get('tradeID', '?')}) — check the Auto Trader app")
        notify(f"Robot TEST {side} {pair.replace('_', '/')}", f"🧪 Test trade: {side} {units} units {pair.replace('_', '/')} at {f.get('price')}\nNotifications work!", tags="test_tube")
        return 0
    log("Test trade not filled — " + ((res.get("orderCancelTransaction") or {}).get("reason") or json.dumps(res)[:200])); return 1


def manage_breakeven(open_trades):
    """Move the stop-loss of robot trades to the entry price once they are +1R (risk-free trade)."""
    for t in open_trades:
        try:
            if (t.get("clientExtensions") or {}).get("tag") != "rsi-bot" or "stopLossOrder" not in t or str((t.get("clientExtensions") or {}).get("comment", "")).startswith("daily"):
                continue
            entry, sl = float(t["price"]), float(t["stopLossOrder"]["price"])
            buy = float(t["currentUnits"]) > 0
            risk = (entry - sl) if buy else (sl - entry)
            if risk <= 0:                                   # already at break-even or better
                continue
            px = api("GET", f"/v3/accounts/{ACCOUNT}/pricing?instruments={t['instrument']}")["prices"][0]
            now_px = float(px["bids"][0]["price"]) if buy else float(px["asks"][0]["price"])
            gain = (now_px - entry) if buy else (entry - now_px)
            if gain >= risk:
                prec = int(api("GET", f"/v3/accounts/{ACCOUNT}/instruments?instruments={t['instrument']}")["instruments"][0]["displayPrecision"])
                if not DRY_RUN:
                    api("PUT", f"/v3/accounts/{ACCOUNT}/trades/{t['id']}/orders", {"stopLoss": {"price": fmt_price(entry, prec), "timeInForce": "GTC"}})
                log(f"{t['instrument']}: trade {t['id']} is +1R — stop moved to break-even {fmt_price(entry, prec)}")
                notify(f"Robot: {t['instrument'].replace('_', '/')} now risk-free", f"🛡 Stop-loss moved to the entry price {fmt_price(entry, prec)}. This trade can no longer lose.", tags="shield")
        except Exception as e:
            log(f"break-even check failed for trade {t.get('id')}: {e}")


def run():
    if not TOKEN or not ACCOUNT:
        log("Missing OANDA_TOKEN or OANDA_ACCOUNT secret — nothing to do."); return 1
    log(f"Account {'LIVE' if ENV == 'live' else 'PRACTICE'} · strategy {STRATEGY or 'custom'}: {LIVE['name']} · pairs {','.join(PAIRS)} · risk {RISK_PCT}%"
        + (" · DRY RUN" if DRY_RUN else "") + (" · PAUSED" if PAUSED else ""))

    acct = api("GET", f"/v3/accounts/{ACCOUNT}/summary")["account"]
    nav, home = float(acct["NAV"]), acct["currency"]
    REPORT.update(nav=nav, home=home, balance=float(acct.get("balance", nav)), upl=float(acct.get("unrealizedPL", 0)))
    log(f"NAV {money(nav, home)} · open trades {acct.get('openTradeCount', 0)} · unrealized {money(float(acct.get('unrealizedPL', 0)))}")

    if TEST_TRADE:
        return test_trade(home)
    if BACKTEST:
        return backtest(PAIRS)
    if PAUSED:
        log("Robot is paused (BOT_PAUSED=1): no new trades."); REPORT["notes"].append("Robot is PAUSED (BOT_PAUSED=1): no new trades."); return 0

    # daily loss stop: realized P/L of trades closed today (UTC)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    closed = api("GET", f"/v3/accounts/{ACCOUNT}/trades?state=CLOSED&count=100").get("trades", [])
    day_pl = sum(float(t.get("realizedPL", 0)) for t in closed if str(t.get("closeTime", "")).startswith(today))
    day_pl += float(acct.get("unrealizedPL", 0))
    if day_pl <= -nav * DAILY_STOP_PCT / 100:
        log(f"Daily stop hit ({money(day_pl, home)} today) — no new trades until tomorrow.")
        REPORT["notes"].append(f"Daily loss limit reached ({day_pl:,.2f} {home} today): no new trades until tomorrow.")
        if not any(str(t.get("closeTime", "")) > (datetime.now(timezone.utc).replace(second=0, microsecond=0) - __import__("datetime").timedelta(minutes=31)).isoformat() for t in closed): return 0
        notify("Robot paused for today", f"Daily loss limit reached: {day_pl:,.2f} {home} today. No new trades until tomorrow (UTC).", tags="stop_sign", priority="high"); return 0

    since = datetime.now(timezone.utc) - __import__("datetime").timedelta(minutes=31)
    for t in closed:                                    # tell the phone about robot trades that closed since the last run
        ct = str(t.get("closeTime", ""))[:19]
        if (t.get("clientExtensions") or {}).get("tag") != "rsi-bot" or not ct:
            continue
        if datetime.strptime(ct, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) >= since:
            pl = float(t.get("realizedPL", 0)); side = "BUY" if float(t.get("initialUnits", 0)) > 0 else "SELL"
            REPORT["closed"].append(f"{side} {t['instrument'].replace('_', '/')} closed at {t.get('averageClosePrice', '?')} → {pl:+,.2f} {home}")
            notify(f"Robot trade closed {'+' if pl >= 0 else ''}{pl:,.2f} {home}", f"{'✅ Profit' if pl >= 0 else '❌ Loss'}: {side} {t['instrument'].replace('_', '/')} closed at {t.get('averageClosePrice', '?')}\nResult {pl:+,.2f} {home}", tags="white_check_mark" if pl >= 0 else "x")
    open_trades = api("GET", f"/v3/accounts/{ACCOUNT}/openTrades").get("trades", [])
    busy = {t["instrument"] for t in open_trades}
    slots = MAX_OPEN - len(open_trades)
    ccy_count = {}
    for t in open_trades:
        for c in t["instrument"].split("_"):
            ccy_count[c] = ccy_count.get(c, 0) + 1
    is_bot = lambda t: (t.get("clientExtensions") or {}).get("tag") == "rsi-bot"
    last_open = {}
    for t in closed + open_trades:
        if is_bot(t) and t.get("openTime"):
            ot = ptime(t["openTime"]); last_open[t["instrument"]] = max(last_open.get(t["instrument"], ot), ot)
    opened_today = sum(1 for t in closed + open_trades if is_bot(t) and str(t.get("openTime", "")).startswith(today))
    now = datetime.now(timezone.utc)
    cool = {t["instrument"] for t in closed if (t.get("clientExtensions") or {}).get("tag") == "rsi-bot"
            and float(t.get("realizedPL", 0)) < 0 and t.get("closeTime") and now - ptime(t["closeTime"]) < timedelta(minutes=COOLDOWN_MIN)}
    manage_breakeven(open_trades)

    insts = {i["name"]: i for i in api("GET", f"/v3/accounts/{ACCOUNT}/instruments?instruments={','.join(PAIRS)}")["instruments"]}
    pj = api("GET", f"/v3/accounts/{ACCOUNT}/pricing?instruments={','.join(PAIRS)}&includeHomeConversions=true")
    prices = {p["instrument"]: p for p in pj.get("prices", [])}
    conv = {c["currency"]: float(c["accountLoss"]) for c in pj.get("homeConversions", [])}   # 1 unit of currency -> home currency
    conv.setdefault(home, 1.0)

    for pair in PAIRS:
        try:
            cs = candles(pair, LIVE["gran"])
            ind = indicators(cs); i = len(cs) - 1
            if LIVE["htf"] == "self":
                e2 = ind["ema200"][i]; trend = 0 if e2 is None else (1 if cs[i]["c"] > e2 else -1)
            else:
                h4 = candles(pair, LIVE["htf"], 300); trend = trend_series(h4)[-1] if h4 else 0
            bar_close = ptime(cs[i]["time"]) + {"M30": timedelta(minutes=30), "H1": timedelta(hours=1), "H4": timedelta(hours=4), "D": timedelta(days=1)}.get(LIVE["gran"], timedelta(minutes=30))
            r, a, adx = ind["rsi"][i], ind["atr"][i], ind["adx"][i]
            if r is None or a is None or adx is None:
                log(f"{pair}: not enough candles"); continue
            px = prices.get(pair)
            if not px or not px.get("tradeable", True):
                log(f"{pair}: RSI {r:.1f} · market closed / not tradeable"); continue
            bid, ask = float(px["bids"][0]["price"]), float(px["asks"][0]["price"])
            spread = ask - bid
            sig = signal(cs, ind, i, trend)
            side = sig["side"] if sig else None
            note = f"{pair}: {'200-EMA' if LIVE['htf'] == 'self' else LIVE['htf']} trend {'UP' if trend > 0 else 'DOWN' if trend < 0 else 'FLAT'} · ADX {adx:.0f} · RSI {r:.1f} · ATR {a:.5f} · spread {spread:.5f}"
            REPORT["rows"].append({"pair": pair, "rsi": r, "action": "no signal"})
            if not side:
                REPORT["rows"][-1]["action"] = "no signal"; log(note + " · no signal"); continue
            note += f" · {sig['kind']} setup ({sig['why']})"
            if last_open.get(pair) and last_open[pair] >= bar_close:
                REPORT["rows"][-1]["action"] = f"{side} signal – already traded this candle"; log(note + " · skipped: already traded on this candle"); continue
            if LIVE["session"] and not in_session(now, pair):
                REPORT["rows"][-1]["action"] = f"{side} signal – outside London/New York hours"; log(note + " · skipped: outside trading hours"); continue
            if pair in cool:
                REPORT["rows"][-1]["action"] = f"{side} signal – pair cooling down after a loss"; log(note + " · skipped: 2 h pause after a loss"); continue
            if any(ccy_count.get(c, 0) >= MAX_PER_CCY for c in pair.split("_")):
                REPORT["rows"][-1]["action"] = f"{side} signal – {MAX_PER_CCY} trades already use this currency"; log(note + f" · skipped: {MAX_PER_CCY} trades already use one of these currencies"); continue
            if opened_today >= MAX_PER_DAY:
                REPORT["rows"][-1]["action"] = f"{side} signal – {MAX_PER_DAY} trades already opened today"; log(note + f" · skipped: daily maximum of {MAX_PER_DAY} trades reached"); continue
            if pair in busy:
                REPORT["rows"][-1]["action"] = f"{side} signal – trade already open"; log(note + f" · {side} signal but a {pair} trade is already open"); continue
            if slots <= 0:
                REPORT["rows"][-1]["action"] = f"{side} signal – {MAX_OPEN} trades already open"; log(note + f" · {side} signal but {MAX_OPEN} trades already open"); continue
            if spread > MAX_SPREAD_ATR * a:
                REPORT["rows"][-1]["action"] = f"{side} signal – skipped, spread too wide"; log(note + f" · {side} signal skipped: spread too wide"); continue

            inst = insts[pair]
            prec = int(inst["displayPrecision"])
            quote = pair.split("_")[1]
            to_home = conv.get(quote)
            if not to_home:
                log(note + f" · cannot convert {quote} to {home}, skipped"); continue
            sl_dist, tp_dist = sig["sl"] * a, sig["tp"] * a
            risk_money = nav * RISK_PCT / 100
            units = int(risk_money / (sl_dist * to_home))           # loss at stop = units * sl_dist * quote->home
            margin_rate = float(inst.get("marginRate", 0.02))
            base_home = conv.get(pair.split("_")[0], ask * to_home)            # value of 1 unit of the base currency at home
            max_units = int(float(acct["marginAvailable"]) * 0.5 / max(base_home * margin_rate, 1e-9))   # use at most half the free margin
            units = max(0, min(units, max_units))
            min_units = int(float(inst.get("minimumTradeSize", 1)))
            if units < min_units:
                log(note + f" · {side} signal but size too small ({units})"); continue
            entry = ask if side == "BUY" else bid
            sl = entry - sl_dist if side == "BUY" else entry + sl_dist
            tp = entry + tp_dist if side == "BUY" else entry - tp_dist
            order = {"order": {"type": "MARKET", "instrument": pair, "units": str(units if side == "BUY" else -units),
                               "timeInForce": "FOK", "positionFill": "DEFAULT",
                               "stopLossOnFill": {"price": fmt_price(sl, prec), "timeInForce": "GTC"},
                               "takeProfitOnFill": {"price": fmt_price(tp, prec), "timeInForce": "GTC"},
                               "clientExtensions": {"tag": "rsi-bot", "comment": f"{sig['kind']} {side}"[:60]}}}
            if sig.get("trail"):                          # daily trend trades: no target, the stop trails the price
                del order["order"]["takeProfitOnFill"]
                order["order"]["trailingStopLossOnFill"] = {"distance": fmt_price(sl_dist, prec), "timeInForce": "GTC"}
            log(note + f" · {side} {'***' if HIDE_MONEY else units} units · SL {fmt_price(sl, prec)} · TP {fmt_price(tp, prec)} · risk ≈ {money(risk_money, home)}")
            if DRY_RUN:
                continue
            res = api("POST", f"/v3/accounts/{ACCOUNT}/orders", order)
            if "orderFillTransaction" in res:
                f = res["orderFillTransaction"]
                log(f"{pair}: FILLED at {f.get('price')} (trade {f.get('tradeOpened', {}).get('tradeID', '?')})")
                notify(f"Robot {side} {pair.replace('_', '/')}", f"🤖 {side} {units:,} units {pair.replace('_', '/')} at {f.get('price')}\n{sig['kind'].upper()} setup: {sig['why']}\n" + (f"Trailing stop {fmt_price(sl_dist, prec)} behind the price (no target)" if sig.get('trail') else f"Stop-loss {fmt_price(sl, prec)} · Take-profit {fmt_price(tp, prec)}") + f"\nRisk ≈ {risk_money:,.2f} {home}", tags="robot,chart_with_upwards_trend" if side == "BUY" else "robot,chart_with_downwards_trend", priority="high")
                busy.add(pair); slots -= 1; opened_today += 1
                for c in pair.split("_"):
                    ccy_count[c] = ccy_count.get(c, 0) + 1
                REPORT["rows"][-1]["action"] = f"OPENED {side} {units:,} units at {f.get('price')} (SL {fmt_price(sl, prec)}, TP {fmt_price(tp, prec)})"
                REPORT["opened"].append(f"{side} {pair.replace('_', '/')} {units:,} units at {f.get('price')} · SL {fmt_price(sl, prec)} · TP {fmt_price(tp, prec)} · risk ≈ {risk_money:,.2f} {home}")
            else:
                reason = (res.get("orderCancelTransaction") or {}).get("reason") or json.dumps(res)[:200]
                log(f"{pair}: order not filled — {reason}")
                REPORT["rows"][-1]["action"] = f"{side} order refused: {reason}"
                notify(f"Robot order not filled {pair}", f"{side} {pair.replace('_', '/')} was refused by OANDA: {reason}", tags="warning")
        except Exception as e:  # one bad pair must not stop the others
            log(f"{pair}: error — {e}")
    return 0


def cycle_email():
    now = datetime.now(NY); h = REPORT["home"]
    lines = [f"OANDA robot cycle — {now:%a %b %d, %I:%M %p} (New York) · {'LIVE' if ENV == 'live' else 'PRACTICE'}", ""]
    if REPORT["nav"] is not None:
        lines += [f"Account value (NAV): {REPORT['nav']:,.2f} {h}", f"Balance: {REPORT['balance']:,.2f} {h}", f"Open profit/loss: {REPORT['upl']:+,.2f} {h}", ""]
    lines += ["Signals this cycle (RSI 14, 30-min candles; <30 BUY, >70 SELL):"] + [f"  • {r['pair'].replace('_', '/')}: RSI {r['rsi']:.1f} — {r['action']}" for r in REPORT["rows"]] + [""]
    lines += ["Trades opened this cycle:"] + ([f"  • {x}" for x in REPORT["opened"]] or ["  • none"]) + [""]
    lines += ["Trades closed since the last cycle:"] + ([f"  • {x}" for x in REPORT["closed"]] or ["  • none"])
    if REPORT["open"]:
        lines += ["", "Open trades now:"] + [f"  • {x}" for x in REPORT["open"]]
    if REPORT["notes"]:
        lines += [""] + [f"⚠ {n}" for n in REPORT["notes"]]
    subj = f"Robot {now:%I:%M %p}: " + (f"{len(REPORT['opened'])} opened, " if REPORT["opened"] else "") + (f"{len(REPORT['closed'])} closed, " if REPORT["closed"] else "") + (f"NAV {REPORT['nav']:,.2f} {h}" if REPORT["nav"] is not None else "check the robot")
    send_email(subj, "\n".join(lines))


def daily_email():
    """Daily report at the 5 PM New York forex close: every trade closed in the last 24 h, wins, losses and net result."""
    now_utc = datetime.now(timezone.utc); since = now_utc - timedelta(hours=24)
    closed = api("GET", f"/v3/accounts/{ACCOUNT}/trades?state=CLOSED&count=200").get("trades", [])
    acct = api("GET", f"/v3/accounts/{ACCOUNT}/summary")["account"]; h = acct["currency"]
    day = []
    for t in closed:
        ct = str(t.get("closeTime", ""))[:19]
        if ct and datetime.strptime(ct, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) >= since: day.append(t)
    wins = [t for t in day if float(t.get("realizedPL", 0)) > 0]; losses = [t for t in day if float(t.get("realizedPL", 0)) < 0]
    net = sum(float(t.get("realizedPL", 0)) for t in day); now = datetime.now(NY)
    lines = [f"OANDA robot DAILY REPORT — {now:%A %B %d, %Y} (5 PM New York close) · {'LIVE' if ENV == 'live' else 'PRACTICE'}", "",
             f"Trades closed (last 24 h): {len(day)}", f"Wins: {len(wins)}  ·  Losses: {len(losses)}" + (f"  ·  Win rate: {len(wins) / len(day) * 100:.0f}%" if day else ""),
             f"Net result: {net:+,.2f} {h}", f"Biggest win: {max([float(t['realizedPL']) for t in wins], default=0):+,.2f} {h}  ·  Biggest loss: {min([float(t['realizedPL']) for t in losses], default=0):+,.2f} {h}", "",
             f"Account value (NAV): {float(acct['NAV']):,.2f} {h}", f"Balance: {float(acct['balance']):,.2f} {h}", f"Open trades: {acct.get('openTradeCount', 0)} (open P/L {float(acct.get('unrealizedPL', 0)):+,.2f} {h})", "", "Trades:"]
    for t in sorted(day, key=lambda t: t.get("closeTime", "")):
        u = float(t.get("initialUnits", 0)); pl = float(t.get("realizedPL", 0)); who = "🤖" if (t.get("clientExtensions") or {}).get("tag") == "rsi-bot" else "manual"
        lines.append(f"  • {t.get('closeTime', '')[11:16]} UTC  {'BUY' if u > 0 else 'SELL'} {t['instrument'].replace('_', '/')} {abs(u):,.0f} units  {t.get('price')} → {t.get('averageClosePrice', '?')}  {pl:+,.2f} {h}  ({who})")
    if not day: lines.append("  • no trades closed today")
    send_email(f"Robot DAILY REPORT {now:%b %d}: {net:+,.2f} {h} ({len(wins)} wins / {len(losses)} losses)", "\n".join(lines))


def main():
    code = 1
    try:
        code = run()
    finally:
        if TRIGGER != "schedule" and TOKEN and ACCOUNT and (os.environ.get("EMAIL_EVERY_RUN", "0") == "1" or datetime.now(NY).hour == 17):
            try:
                ot = api("GET", f"/v3/accounts/{ACCOUNT}/openTrades").get("trades", [])
                REPORT["open"] = [f"{'BUY' if float(t['currentUnits']) > 0 else 'SELL'} {t['instrument'].replace('_', '/')} {abs(float(t['currentUnits'])):,.0f} units at {t['price']} · P/L {float(t.get('unrealizedPL', 0)):+,.2f}" for t in ot]
            except Exception:
                pass
            if os.environ.get("EMAIL_EVERY_RUN", "0") == "1":     # off: only the daily report is e-mailed
                cycle_email()
            ny = datetime.now(NY)
            if ny.hour == 17 and ny.minute < 30:                 # the 5:00 PM New York run = forex daily close
                try: daily_email()
                except Exception as e: log(f"(daily report failed: {e})")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"STOPPED: {e}")
        notify("Robot error", f"The robot stopped with an error:\n{str(e)[:300]}", tags="rotating_light", priority="high")
        sys.exit(1)
