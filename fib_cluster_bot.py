"""
Fibonacci Price Cluster Sniper -> Telegram signal bot (Bybit data, 5m only, fixed RR 1:2.2)

What it does
  * Reads BTCUSDT 5-minute candles from Bybit (public API, no API key needed).
  * Runs the same logic as the Pine Script: swings -> Fibonacci levels -> clusters -> rejection trigger.
  * Sends a Telegram message with TIME, entry, stop loss and take profit (1:2.2) when a signal appears.
  * Sends a second message when that trade hits TP or SL.
  * It does NOT place orders. It only notifies you.

Setup
  pip install requests python-dotenv
  Create a file named .env next to this script:
      TELEGRAM_TOKEN=123456:ABC...
      TELEGRAM_CHAT_ID=123456789
  Run:  python fib_cluster_bot.py
"""

import os
import sys
import time
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ======================================================================================
#  SETTINGS
# ======================================================================================
SYMBOL = "BTCUSDT"
CATEGORY = "linear"          # Bybit USDT perpetual
INTERVAL_MIN = 5             # 5 minute candles only
HISTORY = 1000               # candles loaded at start (warm-up)
DISPLAY_TZ = "Asia/Kolkata"  # time shown in Telegram messages
PRICE_DECIMALS = 2

# Strategy (same defaults as the Pine Script)
SWING_LEN = 5
MAX_LEGS = 8
MIN_LEG_ATR = 1.0
RATIOS = [0.382, 0.5, 0.618, 0.705, 0.786, 1.272, 1.618]
CLUSTER_TOL = 0.25
MIN_COUNT = 3
STRONG_COUNT = 5
MIN_ENTRY_COUNT = 3
BODY_PCT = 30.0
USE_TREND = False            # True = longs only above EMA200, shorts only below
COOLDOWN = 5
RR = 2.2                     # fixed reward:risk  -> 1:2.2
BUFFER_ATR = 0.1
MAX_SL_ATR = 3.0             # 0 = off
ONE_AT_A_TIME = True

BASE_URLS = ["https://api.bybit.com", "https://api.bytick.com"]
TG_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

TZ = ZoneInfo(DISPLAY_TZ)
CANDLE_MS = INTERVAL_MIN * 60 * 1000


# ======================================================================================
#  TELEGRAM
# ======================================================================================
def send_telegram(text: str) -> None:
    print(text.replace("<b>", "").replace("</b>", ""), flush=True)
    if not TG_TOKEN or not TG_CHAT:
        print("[!] Telegram token / chat id missing in .env", flush=True)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[!] Telegram error {r.status_code}: {r.text}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[!] Telegram send failed: {e}", flush=True)


def fmt_time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(TZ).strftime("%d %b %Y, %H:%M:%S %Z")


def fp(x: float) -> str:
    return f"{x:.{PRICE_DECIMALS}f}"


# ======================================================================================
#  BYBIT DATA
# ======================================================================================
def fetch_klines(limit: int = HISTORY):
    """Returns closed candles, oldest first: [(start_ms, o, h, l, c), ...]"""
    last_err = None
    for base in BASE_URLS:
        try:
            r = requests.get(
                f"{base}/v5/market/kline",
                params={"category": CATEGORY, "symbol": SYMBOL, "interval": str(INTERVAL_MIN), "limit": limit},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            if data.get("retCode") != 0:
                raise RuntimeError(data.get("retMsg"))
            rows = data["result"]["list"]  # newest first
            candles = [(int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])) for x in reversed(rows)]
            now_ms = int(time.time() * 1000)
            return [c for c in candles if c[0] + CANDLE_MS <= now_ms]  # drop the forming candle
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"Bybit request failed: {last_err}")


# ======================================================================================
#  STRATEGY ENGINE (port of the Pine Script)
# ======================================================================================
class Engine:
    def __init__(self):
        self.t, self.o, self.h, self.l, self.c = [], [], [], [], []
        self.atr = None
        self.tr_hist = []
        self.ema200 = None
        self.swings = []            # [price, bar, is_high]
        self.clusters = []          # dicts: top, bot, mid, cnt
        self.open_trades = []
        self.last_trade_bar = -100000

    # ---------- indicators ----------
    def _update_indicators(self):
        i = len(self.c) - 1
        if i == 0:
            tr = self.h[0] - self.l[0]
        else:
            pc = self.c[i - 1]
            tr = max(self.h[i] - self.l[i], abs(self.h[i] - pc), abs(self.l[i] - pc))
        self.tr_hist.append(tr)
        n = len(self.tr_hist)
        if n == 14:
            self.atr = sum(self.tr_hist) / 14
        elif n > 14:
            self.atr = (self.atr * 13 + tr) / 14
        k = 2 / 201
        self.ema200 = self.c[i] if self.ema200 is None else self.ema200 + k * (self.c[i] - self.ema200)

    # ---------- swings ----------
    def _pivots(self):
        i = len(self.c) - 1
        L = SWING_LEN
        ph = pl = None
        if i >= 2 * L:
            p = i - L
            if self.h[p] >= max(self.h[p - L:p]) and self.h[p] > max(self.h[p + 1:i + 1]):
                ph = (self.h[p], p)
            if self.l[p] <= min(self.l[p - L:p]) and self.l[p] < min(self.l[p + 1:i + 1]):
                pl = (self.l[p], p)
        return ph, pl

    def _add_swing(self, price, bar, is_high) -> bool:
        if self.swings and self.swings[-1][2] == is_high:
            last = self.swings[-1]
            if (price > last[0]) if is_high else (price < last[0]):
                last[0], last[1] = price, bar
                return True
            return False
        self.swings.append([price, bar, is_high])
        if len(self.swings) > MAX_LEGS + 1:
            self.swings.pop(0)
        return True

    # ---------- clusters ----------
    def _rebuild_clusters(self):
        atr = self.atr or 0.0
        self.clusters = []
        levels = []
        for k in range(1, len(self.swings)):
            a, b = self.swings[k - 1], self.swings[k]
            rng = b[0] - a[0]
            if abs(rng) >= atr * MIN_LEG_ATR:
                for r in RATIOS:
                    levels.append(b[0] - rng * r)
        if len(levels) < MIN_COUNT:
            return
        levels.sort()
        tol = atr * CLUSTER_TOL
        g_start = g_min = g_max = g_sum = levels[0]
        g_cnt = 1

        def save(gmin, gmax, gcnt, gsum):
            if gcnt >= MIN_COUNT:
                pad = atr * 0.05
                self.clusters.append({"top": gmax + pad, "bot": gmin - pad, "mid": gsum / gcnt, "cnt": gcnt})

        for v in levels[1:]:
            if v - g_start <= tol:
                g_max = v
                g_sum += v
                g_cnt += 1
            else:
                save(g_min, g_max, g_cnt, g_sum)
                g_start = g_min = g_max = g_sum = v
                g_cnt = 1
        save(g_min, g_max, g_cnt, g_sum)

    # ---------- trigger search ----------
    def _find_support(self, low, close, prev_close):
        best, best_cnt = None, 0
        for cl in self.clusters:
            if low <= cl["top"] and close >= cl["bot"] and prev_close > cl["mid"] and cl["cnt"] > best_cnt:
                best, best_cnt = cl, cl["cnt"]
        return best

    def _find_resistance(self, high, close, prev_close):
        best, best_cnt = None, 0
        for cl in self.clusters:
            if high >= cl["bot"] and close <= cl["top"] and prev_close < cl["mid"] and cl["cnt"] > best_cnt:
                best, best_cnt = cl, cl["cnt"]
        return best

    # ---------- main step: feed ONE closed candle, get a list of events ----------
    def on_candle(self, candle):
        t, o, h, l, c = candle
        self.t.append(t); self.o.append(o); self.h.append(h); self.l.append(l); self.c.append(c)
        i = len(self.c) - 1
        events = []
        self._update_indicators()

        # 1) swings and clusters
        ph, pl = self._pivots()
        changed = False
        if ph:
            changed = self._add_swing(ph[0], ph[1], True) or changed
        if pl:
            changed = self._add_swing(pl[0], pl[1], False) or changed
        if changed:
            self._rebuild_clusters()

        # 2) resolve open trades (a trade is never judged on its own candle)
        for tr in self.open_trades[:]:
            hit_sl = l <= tr["sl"] if tr["long"] else h >= tr["sl"]
            hit_tp = h >= tr["tp"] if tr["long"] else l <= tr["tp"]
            if hit_sl or hit_tp:
                won = hit_tp and not hit_sl   # both in one candle = loss (safe side)
                self.open_trades.remove(tr)
                events.append({"type": "close", "trade": tr, "won": won, "time": t})

        if i < 1 or not self.atr:
            return events
        atr = self.atr
        buf = atr * BUFFER_ATR
        prev_close = self.c[i - 1]

        # 3) trigger
        can_trade = (i - self.last_trade_bar > COOLDOWN) and (not ONE_AT_A_TIME or not self.open_trades)
        if not can_trade:
            return events

        rng = h - l
        body_ok = rng > 0 and abs(c - o) >= rng * BODY_PCT / 100.0
        bull = c > o and body_ok and c >= l + rng * 0.5
        bear = c < o and body_ok and c <= h - rng * 0.5

        sup = self._find_support(l, c, prev_close)
        if sup and sup["cnt"] >= MIN_ENTRY_COUNT and bull and (not USE_TREND or c > self.ema200):
            entry = c
            sl = min(sup["bot"], l) - buf
            risk = entry - sl
            if risk > 0 and (MAX_SL_ATR == 0 or risk <= MAX_SL_ATR * atr):
                tp = entry + risk * RR
                self.last_trade_bar = i
                trade = {"long": True, "entry": entry, "sl": sl, "tp": tp, "time": t, "cnt": sup["cnt"]}
                self.open_trades.append(trade)
                events.append({"type": "open", "trade": trade, "time": t})
                return events

        res = self._find_resistance(h, c, prev_close)
        if res and res["cnt"] >= MIN_ENTRY_COUNT and bear and (not USE_TREND or c < self.ema200):
            entry = c
            sl = max(res["top"], h) + buf
            risk = sl - entry
            if risk > 0 and (MAX_SL_ATR == 0 or risk <= MAX_SL_ATR * atr):
                tp = entry - risk * RR
                self.last_trade_bar = i
                trade = {"long": False, "entry": entry, "sl": sl, "tp": tp, "time": t, "cnt": res["cnt"]}
                self.open_trades.append(trade)
                events.append({"type": "open", "trade": trade, "time": t})
        return events


# ======================================================================================
#  MESSAGES
# ======================================================================================
def msg_open(ev) -> str:
    tr = ev["trade"]
    side = "LONG" if tr["long"] else "SHORT"
    icon = "🟢" if tr["long"] else "🔴"
    strength = ("Strong " if tr["cnt"] >= STRONG_COUNT else "") + f"Fib Cluster x{tr['cnt']}"
    risk = abs(tr["entry"] - tr["sl"])
    return (
        f"{icon} <b>{side} SIGNAL</b> | {SYMBOL} | {INTERVAL_MIN}m\n"
        f"🕒 Time: {fmt_time(ev['time'] + CANDLE_MS)}\n"
        f"📊 {strength}\n\n"
        f"Entry: <b>{fp(tr['entry'])}</b>\n"
        f"Stop Loss: <b>{fp(tr['sl'])}</b>  ({risk / tr['entry'] * 100:.2f}%)\n"
        f"Take Profit: <b>{fp(tr['tp'])}</b>\n"
        f"Risk:Reward = 1:{RR}"
    )


def msg_close(ev) -> str:
    tr = ev["trade"]
    side = "LONG" if tr["long"] else "SHORT"
    if ev["won"]:
        head, res = "✅", f"<b>TP HIT</b> (+{RR}R)"
    else:
        head, res = "❌", "<b>SL HIT</b> (-1R)"
    return (
        f"{head} {side} {SYMBOL} {res}\n"
        f"🕒 Time: {fmt_time(ev['time'] + CANDLE_MS)}\n"
        f"Entry {fp(tr['entry'])} | SL {fp(tr['sl'])} | TP {fp(tr['tp'])}"
    )


# ======================================================================================
#  MAIN LOOP
# ======================================================================================
def main():
    engine = Engine()
    print("Loading history...", flush=True)
    candles = fetch_klines()
    for cd in candles:
        engine.on_candle(cd)          # warm-up: no notifications
    last_t = candles[-1][0]
    send_telegram(
        f"🤖 <b>Fib Cluster Sniper bot started</b>\n{SYMBOL} {INTERVAL_MIN}m | RR 1:{RR}\n"
        f"Last candle: {fmt_time(last_t + CANDLE_MS)}"
    )

    while True:
        try:
            # wait for the next 5m candle to close (+3s safety)
            now = time.time()
            next_close = (int(now // (INTERVAL_MIN * 60)) + 1) * INTERVAL_MIN * 60
            time.sleep(max(1, next_close - now + 3))

            fresh = [c for c in fetch_klines(50) if c[0] > last_t]
            for cd in fresh:
                for ev in engine.on_candle(cd):
                    send_telegram(msg_open(ev) if ev["type"] == "open" else msg_close(ev))
                last_t = cd[0]
        except KeyboardInterrupt:
            print("Stopped.")
            sys.exit(0)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            time.sleep(15)


if __name__ == "__main__":
    main()
