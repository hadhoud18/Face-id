#!/usr/bin/env python3
"""
OANDA RSI auto-trader — runs once per call (GitHub Actions starts it every 30 minutes).

Strategy (on completed 30-minute candles):
  * RSI(14) below 30  -> BUY   (market is oversold)
  * RSI(14) above 70  -> SELL  (market is overbought)
  * Stop-loss   = 1.5 x ATR(14) away from the entry
  * Take-profit = 2.0 x ATR(14) away from the entry  (reward 1.33 x risk)
  * Position size so that hitting the stop loses RISK_PCT of the account (default 2%)
Safety:
  * Practice account by default — trades real money only if OANDA_ENV=live
  * One trade per pair, at most MAX_OPEN trades open at once
  * Pauses for the day after losing DAILY_STOP_PCT of the account (closed trades today)
  * Skips a pair when its spread is too wide
  * Set the GitHub variable BOT_PAUSED=1 to stop new trades (open trades keep their stop/target)
Only the Python standard library is used, so nothing has to be installed.
"""
import json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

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


def candles(pair):
    j = api("GET", f"/v3/instruments/{pair}/candles?granularity={GRANULARITY}&count=200&price=M")
    out = [{"h": float(c["mid"]["h"]), "l": float(c["mid"]["l"]), "c": float(c["mid"]["c"]), "time": c["time"]}
           for c in j.get("candles", []) if c.get("complete")]
    return out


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


def main():
    if not TOKEN or not ACCOUNT:
        log("Missing OANDA_TOKEN or OANDA_ACCOUNT secret — nothing to do."); return 1
    log(f"Account {'LIVE' if ENV == 'live' else 'PRACTICE'} · pairs {','.join(PAIRS)} · {GRANULARITY} · risk {RISK_PCT}%"
        + (" · DRY RUN" if DRY_RUN else "") + (" · PAUSED" if PAUSED else ""))

    acct = api("GET", f"/v3/accounts/{ACCOUNT}/summary")["account"]
    nav, home = float(acct["NAV"]), acct["currency"]
    log(f"NAV {money(nav, home)} · open trades {acct.get('openTradeCount', 0)} · unrealized {money(float(acct.get('unrealizedPL', 0)))}")

    if TEST_TRADE:
        return test_trade(home)
    if PAUSED:
        log("Robot is paused (BOT_PAUSED=1): no new trades."); return 0

    # daily loss stop: realized P/L of trades closed today (UTC)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    closed = api("GET", f"/v3/accounts/{ACCOUNT}/trades?state=CLOSED&count=100").get("trades", [])
    day_pl = sum(float(t.get("realizedPL", 0)) for t in closed if str(t.get("closeTime", "")).startswith(today))
    day_pl += float(acct.get("unrealizedPL", 0))
    if day_pl <= -nav * DAILY_STOP_PCT / 100:
        log(f"Daily stop hit ({money(day_pl, home)} today) — no new trades until tomorrow.")
        if not any(str(t.get("closeTime", "")) > (datetime.now(timezone.utc).replace(second=0, microsecond=0) - __import__("datetime").timedelta(minutes=31)).isoformat() for t in closed): return 0
        notify("Robot paused for today", f"Daily loss limit reached: {day_pl:,.2f} {home} today. No new trades until tomorrow (UTC).", tags="stop_sign", priority="high"); return 0

    since = datetime.now(timezone.utc) - __import__("datetime").timedelta(minutes=31)
    for t in closed:                                    # tell the phone about robot trades that closed since the last run
        ct = str(t.get("closeTime", ""))[:19]
        if (t.get("clientExtensions") or {}).get("tag") != "rsi-bot" or not ct:
            continue
        if datetime.strptime(ct, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) >= since:
            pl = float(t.get("realizedPL", 0)); side = "BUY" if float(t.get("initialUnits", 0)) > 0 else "SELL"
            notify(f"Robot trade closed {'+' if pl >= 0 else ''}{pl:,.2f} {home}", f"{'✅ Profit' if pl >= 0 else '❌ Loss'}: {side} {t['instrument'].replace('_', '/')} closed at {t.get('averageClosePrice', '?')}\nResult {pl:+,.2f} {home}", tags="white_check_mark" if pl >= 0 else "x")
    open_trades = api("GET", f"/v3/accounts/{ACCOUNT}/openTrades").get("trades", [])
    busy = {t["instrument"] for t in open_trades}
    slots = MAX_OPEN - len(open_trades)

    insts = {i["name"]: i for i in api("GET", f"/v3/accounts/{ACCOUNT}/instruments?instruments={','.join(PAIRS)}")["instruments"]}
    pj = api("GET", f"/v3/accounts/{ACCOUNT}/pricing?instruments={','.join(PAIRS)}&includeHomeConversions=true")
    prices = {p["instrument"]: p for p in pj.get("prices", [])}
    conv = {c["currency"]: float(c["accountLoss"]) for c in pj.get("homeConversions", [])}   # 1 unit of currency -> home currency
    conv.setdefault(home, 1.0)

    for pair in PAIRS:
        try:
            cs = candles(pair)
            closes = [c["c"] for c in cs]
            r, a = rsi(closes), atr(cs)
            if r is None or a is None:
                log(f"{pair}: not enough candles"); continue
            px = prices.get(pair)
            if not px or not px.get("tradeable", True):
                log(f"{pair}: RSI {r:.1f} · market closed / not tradeable"); continue
            bid, ask = float(px["bids"][0]["price"]), float(px["asks"][0]["price"])
            spread = ask - bid
            side = "BUY" if r < RSI_LOW else "SELL" if r > RSI_HIGH else None
            note = f"{pair}: RSI {r:.1f} · ATR {a:.5f} · spread {spread:.5f}"
            if not side:
                log(note + " · no signal"); continue
            if pair in busy:
                log(note + f" · {side} signal but a {pair} trade is already open"); continue
            if slots <= 0:
                log(note + f" · {side} signal but {MAX_OPEN} trades already open"); continue
            if spread > MAX_SPREAD_ATR * a:
                log(note + f" · {side} signal skipped: spread too wide"); continue

            inst = insts[pair]
            prec = int(inst["displayPrecision"])
            quote = pair.split("_")[1]
            to_home = conv.get(quote)
            if not to_home:
                log(note + f" · cannot convert {quote} to {home}, skipped"); continue
            sl_dist, tp_dist = SL_ATR * a, TP_ATR * a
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
                               "clientExtensions": {"tag": "rsi-bot", "comment": f"RSI {r:.1f}"}}}
            log(note + f" · {side} {'***' if HIDE_MONEY else units} units · SL {fmt_price(sl, prec)} · TP {fmt_price(tp, prec)} · risk ≈ {money(risk_money, home)}")
            if DRY_RUN:
                continue
            res = api("POST", f"/v3/accounts/{ACCOUNT}/orders", order)
            if "orderFillTransaction" in res:
                f = res["orderFillTransaction"]
                log(f"{pair}: FILLED at {f.get('price')} (trade {f.get('tradeOpened', {}).get('tradeID', '?')})")
                notify(f"Robot {side} {pair.replace('_', '/')}", f"🤖 {side} {units:,} units {pair.replace('_', '/')} at {f.get('price')}\nRSI {r:.1f}\nStop-loss {fmt_price(sl, prec)} · Take-profit {fmt_price(tp, prec)}\nRisk ≈ {risk_money:,.2f} {home}", tags="robot,chart_with_upwards_trend" if side == "BUY" else "robot,chart_with_downwards_trend", priority="high")
                busy.add(pair); slots -= 1
            else:
                reason = (res.get("orderCancelTransaction") or {}).get("reason") or json.dumps(res)[:200]
                log(f"{pair}: order not filled — {reason}")
                notify(f"Robot order not filled {pair}", f"{side} {pair.replace('_', '/')} was refused by OANDA: {reason}", tags="warning")
        except Exception as e:  # one bad pair must not stop the others
            log(f"{pair}: error — {e}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"STOPPED: {e}")
        notify("Robot error", f"The robot stopped with an error:\n{str(e)[:300]}", tags="rotating_light", priority="high")
        sys.exit(1)
