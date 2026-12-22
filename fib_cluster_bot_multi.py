"""
Fib Cluster Sniper -> MULTI-COIN auto trading on Bybit (5m only, DEMO by default)

The strategy Engine is NOT changed: it is imported from fib_cluster_bot.py and one separate
Engine instance runs for every coin. Each coin follows the same rules (5m, RR 1:2.2,
one trade at a time per coin).

.env settings (in addition to the ones in fib_cluster_bot_auto.py)
  SYMBOLS=BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT
  MAX_OPEN_POSITIONS=3       # total trades allowed open at the same time across all coins

Run:  python fib_cluster_bot_multi.py
"""

import sys
import time
import traceback
from decimal import Decimal

import requests

from fib_cluster_bot import (
    BASE_URLS,
    CANDLE_MS,
    CATEGORY,
    HISTORY,
    INTERVAL_MIN,
    RR,
    STRONG_COUNT,
    Engine,
    fmt_time,
    send_telegram,
)
from fib_cluster_bot_auto import (
    LABEL,
    LEVERAGE,
    MARGIN_USE_MAX,
    RISK_PCT,
    _f,
    floor_to_step,
    get_balance,
    make_session,
    round_to_tick,
)

import os

SYMBOLS = [s.strip().upper() for s in os.getenv(
    "SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT").split(",") if s.strip()]
MAX_OPEN = int(os.getenv("MAX_OPEN_POSITIONS", "3"))


# ======================================================================================
#  DATA + FORMATTING (symbol aware)
# ======================================================================================
def fetch_klines_sym(symbol: str, limit: int = HISTORY):
    """Closed 5m candles, oldest first: [(start_ms, o, h, l, c), ...]"""
    last_err = None
    for base in BASE_URLS:
        try:
            r = requests.get(
                f"{base}/v5/market/kline",
                params={"category": CATEGORY, "symbol": symbol, "interval": str(INTERVAL_MIN), "limit": limit},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            if data.get("retCode") != 0:
                raise RuntimeError(data.get("retMsg"))
            rows = data["result"]["list"]
            candles = [(int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])) for x in reversed(rows)]
            now_ms = int(time.time() * 1000)
            return [c for c in candles if c[0] + CANDLE_MS <= now_ms]
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError(f"Bybit request failed for {symbol}: {last_err}")


def px(x: float, tick: str) -> str:
    return format(round_to_tick(x, tick), "f")


def msg_open_sym(symbol: str, tick: str, ev) -> str:
    tr = ev["trade"]
    side = "LONG" if tr["long"] else "SHORT"
    icon = "🟢" if tr["long"] else "🔴"
    strength = ("Strong " if tr["cnt"] >= STRONG_COUNT else "") + f"Fib Cluster x{tr['cnt']}"
    risk = abs(tr["entry"] - tr["sl"])
    return (
        f"{icon} <b>{side} SIGNAL</b> | {symbol} | {INTERVAL_MIN}m\n"
        f"🕒 Time: {fmt_time(ev['time'] + CANDLE_MS)}\n"
        f"📊 {strength}\n\n"
        f"Entry: <b>{px(tr['entry'], tick)}</b>\n"
        f"Stop Loss: <b>{px(tr['sl'], tick)}</b>  ({risk / tr['entry'] * 100:.2f}%)\n"
        f"Take Profit: <b>{px(tr['tp'], tick)}</b>\n"
        f"Risk:Reward = 1:{RR}"
    )


def msg_close_sym(symbol: str, tick: str, ev) -> str:
    tr = ev["trade"]
    side = "LONG" if tr["long"] else "SHORT"
    head, res = ("✅", f"<b>TP HIT</b> (+{RR}R)") if ev["won"] else ("❌", "<b>SL HIT</b> (-1R)")
    return (
        f"{head} {side} {symbol} {res}\n"
        f"🕒 Time: {fmt_time(ev['time'] + CANDLE_MS)}\n"
        f"Entry {px(tr['entry'], tick)} | SL {px(tr['sl'], tick)} | TP {px(tr['tp'], tick)}"
    )


# ======================================================================================
#  BYBIT HELPERS (symbol aware)
# ======================================================================================
def get_instrument_sym(session, symbol: str) -> dict:
    r = session.get_instruments_info(category=CATEGORY, symbol=symbol)
    it = r["result"]["list"][0]
    lot, price = it["lotSizeFilter"], it["priceFilter"]
    return {
        "qty_step": lot["qtyStep"],
        "min_qty": _f(lot["minOrderQty"]),
        "max_mkt_qty": _f(lot.get("maxMktOrderQty"), 1e18),
        "min_notional": _f(lot.get("minNotionalValue"), 0.0),
        "tick": price["tickSize"],
    }


def set_leverage_sym(session, symbol: str) -> None:
    try:
        session.set_leverage(category=CATEGORY, symbol=symbol,
                             buyLeverage=str(LEVERAGE), sellLeverage=str(LEVERAGE))
    except Exception as e:  # noqa: BLE001
        if "110043" in str(e) or "not modified" in str(e).lower():
            return
        raise


def open_symbols(session) -> set:
    """Symbols that currently have an open position."""
    r = session.get_positions(category=CATEGORY, settleCoin="USDT", limit=200)
    return {p["symbol"] for p in r["result"]["list"] if _f(p.get("size")) > 0}


def execute_trade_sym(session, symbol: str, inst: dict, trade: dict):
    """Returns (placed: bool, telegram_text: str)."""
    is_long = trade["long"]
    side = "Buy" if is_long else "Sell"
    name = "LONG" if is_long else "SHORT"
    tick = inst["tick"]

    open_now = open_symbols(session)
    if symbol in open_now:
        return False, f"⚠️ <b>{name} {symbol} skipped</b> ({LABEL}): a position is already open on this coin."
    if len(open_now) >= MAX_OPEN:
        return False, (f"⚠️ <b>{name} {symbol} skipped</b> ({LABEL}): "
                       f"{len(open_now)} positions already open (max {MAX_OPEN}).")

    tk = session.get_tickers(category=CATEGORY, symbol=symbol)["result"]["list"][0]
    last = _f(tk["lastPrice"])
    sl, tp = trade["sl"], trade["tp"]

    inside = (sl < last < tp) if is_long else (tp < last < sl)
    if not inside:
        return False, (f"⚠️ <b>{name} {symbol} skipped</b> ({LABEL}): price {px(last, tick)} is already "
                       f"outside SL {px(sl, tick)} / TP {px(tp, tick)}.")

    equity, avail = get_balance(session)
    if equity <= 0:
        return False, f"⚠️ <b>{name} {symbol} skipped</b> ({LABEL}): could not read account balance."

    risk_usdt = equity * RISK_PCT / 100.0
    per_unit = abs(last - sl)
    qty = risk_usdt / per_unit
    max_by_margin = avail * MARGIN_USE_MAX * LEVERAGE / last
    qty = min(qty, max_by_margin, inst["max_mkt_qty"])
    qty_d = floor_to_step(qty, inst["qty_step"])

    if float(qty_d) < inst["min_qty"] or float(qty_d) * last < inst["min_notional"]:
        return False, (f"⚠️ <b>{name} {symbol} skipped</b> ({LABEL}): calculated size {qty_d} is below the "
                       f"Bybit minimum (balance {equity:.2f} USDT, risk {RISK_PCT}%).")

    sl_s, tp_s = px(sl, tick), px(tp, tick)
    r = session.place_order(
        category=CATEGORY, symbol=symbol, side=side, orderType="Market",
        qty=format(qty_d, "f"), stopLoss=sl_s, takeProfit=tp_s, tpslMode="Full",
        slTriggerBy="LastPrice", tpTriggerBy="LastPrice", positionIdx=0,
    )
    order_id = r["result"].get("orderId", "?")
    real_rr = abs(tp - last) / per_unit
    risk_real = float(qty_d) * per_unit
    return True, (
        f"✅ <b>ORDER PLACED ({LABEL})</b> | {name} {symbol}\n"
        f"Qty: <b>{qty_d}</b> | Leverage: {LEVERAGE}x\n"
        f"Approx fill: {px(last, tick)}\n"
        f"SL: <b>{sl_s}</b> | TP: <b>{tp_s}</b>\n"
        f"Risk ≈ {risk_real:.2f} USDT ({RISK_PCT}% of {equity:.2f}) | actual RR ≈ 1:{real_rr:.2f}\n"
        f"Order ID: {order_id}"
    )


# ======================================================================================
#  MAIN LOOP
# ======================================================================================
def main():
    session = make_session()

    try:
        equity, _ = get_balance(session)
    except Exception as e:  # noqa: BLE001
        send_telegram(f"❌ <b>Bybit {LABEL} connection failed</b>\n{e}\nCheck API key, mode and server location.")
        time.sleep(600)
        sys.exit(1)

    engines, insts, last_t, skipped = {}, {}, {}, []
    for sym in SYMBOLS:
        try:
            insts[sym] = get_instrument_sym(session, sym)
            set_leverage_sym(session, sym)
            eng = Engine()
            candles = fetch_klines_sym(sym)
            for cd in candles:
                eng.on_candle(cd)            # warm-up: no notifications, no orders
            engines[sym] = eng
            last_t[sym] = candles[-1][0]
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            skipped.append(f"{sym} ({e})")

    if not engines:
        send_telegram("❌ <b>No coin could be started.</b> Check SYMBOLS and the Bybit connection.")
        time.sleep(600)
        sys.exit(1)

    text = (f"🤖 <b>Fib Cluster Sniper MULTI bot started ({LABEL})</b>\n"
            f"Coins: {', '.join(engines)}\n"
            f"{INTERVAL_MIN}m | RR 1:{RR} | risk {RISK_PCT}% | {LEVERAGE}x | max {MAX_OPEN} open\n"
            f"Balance: {equity:.2f} USDT")
    if skipped:
        text += "\n⚠️ Skipped: " + "; ".join(skipped)
    send_telegram(text)

    while True:
        try:
            now = time.time()
            next_close = (int(now // (INTERVAL_MIN * 60)) + 1) * INTERVAL_MIN * 60
            time.sleep(max(1, next_close - now + 3))

            for sym, eng in engines.items():
                try:
                    fresh = [c for c in fetch_klines_sym(sym, 50) if c[0] > last_t[sym]]
                    tick = insts[sym]["tick"]
                    for cd in fresh:
                        for ev in eng.on_candle(cd):
                            if ev["type"] == "open":
                                send_telegram(msg_open_sym(sym, tick, ev))
                                try:
                                    _, out = execute_trade_sym(session, sym, insts[sym], ev["trade"])
                                except Exception as e:  # noqa: BLE001
                                    traceback.print_exc()
                                    out = f"❌ <b>ORDER FAILED ({LABEL})</b> | {sym}\n{e}"
                                send_telegram(out)
                            else:
                                send_telegram(msg_close_sym(sym, tick, ev))
                                try:
                                    if sym in open_symbols(session):
                                        send_telegram(f"⚠️ Strategy shows {sym} closed, but a position is still "
                                                      f"open on Bybit. Please check it manually.")
                                except Exception:  # noqa: BLE001
                                    traceback.print_exc()
                        last_t[sym] = cd[0]
                except Exception:  # noqa: BLE001
                    traceback.print_exc()    # one failing coin must not stop the others
        except KeyboardInterrupt:
            print("Stopped.")
            sys.exit(0)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            time.sleep(15)


if __name__ == "__main__":
    main()
