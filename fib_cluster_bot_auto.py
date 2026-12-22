"""
Fib Cluster Sniper -> AUTO TRADING on Bybit (DEMO by default)

The strategy logic is NOT changed. This file imports the Engine, data feed and Telegram
messages from fib_cluster_bot.py exactly as they are, and only adds order execution.

For every signal it:
  1. sends the normal Telegram signal message (with time),
  2. places a MARKET order on Bybit with exchange-side Stop Loss and Take Profit (1:2.2),
  3. sends a Telegram message saying whether the order was placed (qty, SL, TP) or why it was skipped.

.env settings
  TELEGRAM_TOKEN=...
  TELEGRAM_CHAT_ID=...
  BYBIT_API_KEY=...          # key created in Bybit "Demo Trading" mode
  BYBIT_API_SECRET=...
  BYBIT_MODE=demo            # demo (default) or live
  RISK_PCT=1.0               # % of equity risked per trade
  LEVERAGE=5
  CONFIRM_LIVE=YES           # needed only if BYBIT_MODE=live

Run:  python fib_cluster_bot_auto.py
"""

import os
import sys
import time
import traceback
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from pybit.unified_trading import HTTP

from fib_cluster_bot import (
    CANDLE_MS,
    CATEGORY,
    INTERVAL_MIN,
    RR,
    SYMBOL,
    Engine,
    fetch_klines,
    fmt_time,
    fp,
    msg_close,
    msg_open,
    send_telegram,
)

# ======================================================================================
#  SETTINGS
# ======================================================================================
API_KEY = os.getenv("BYBIT_API_KEY", "")
API_SECRET = os.getenv("BYBIT_API_SECRET", "")
MODE = os.getenv("BYBIT_MODE", "demo").strip().lower()
RISK_PCT = float(os.getenv("RISK_PCT", "1.0"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MARGIN_USE_MAX = 0.9          # never use more than 90% of available balance as margin

LABEL = "DEMO" if MODE == "demo" else "LIVE"


# ======================================================================================
#  HELPERS
# ======================================================================================
def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def floor_to_step(x: float, step: str) -> Decimal:
    s = Decimal(step)
    return (Decimal(str(x)) / s).to_integral_value(rounding=ROUND_DOWN) * s


def round_to_tick(x: float, tick: str) -> Decimal:
    t = Decimal(tick)
    return (Decimal(str(x)) / t).to_integral_value(rounding=ROUND_HALF_UP) * t


def make_session() -> HTTP:
    if MODE not in ("demo", "live"):
        raise SystemExit("BYBIT_MODE must be 'demo' or 'live'")
    if MODE == "live" and os.getenv("CONFIRM_LIVE", "") != "YES":
        raise SystemExit("LIVE mode needs CONFIRM_LIVE=YES in .env")
    if not API_KEY or not API_SECRET:
        raise SystemExit("BYBIT_API_KEY / BYBIT_API_SECRET missing in .env")
    return HTTP(demo=(MODE == "demo"), api_key=API_KEY, api_secret=API_SECRET, recv_window=10000)


def get_balance(session):
    """Returns (equity, available) in USDT."""
    r = session.get_wallet_balance(accountType="UNIFIED")
    acct = r["result"]["list"][0]
    equity = _f(acct.get("totalEquity"))
    avail = _f(acct.get("totalAvailableBalance"))
    if equity <= 0:
        for coin in acct.get("coin", []):
            if coin.get("coin") == "USDT":
                equity = _f(coin.get("equity")) or _f(coin.get("walletBalance"))
                avail = avail or equity
    return equity, avail


def has_open_position(session) -> bool:
    r = session.get_positions(category=CATEGORY, symbol=SYMBOL)
    return any(_f(p.get("size")) > 0 for p in r["result"]["list"])


def get_instrument(session) -> dict:
    r = session.get_instruments_info(category=CATEGORY, symbol=SYMBOL)
    it = r["result"]["list"][0]
    lot, price = it["lotSizeFilter"], it["priceFilter"]
    return {
        "qty_step": lot["qtyStep"],
        "min_qty": _f(lot["minOrderQty"]),
        "max_mkt_qty": _f(lot.get("maxMktOrderQty"), 1e12),
        "min_notional": _f(lot.get("minNotionalValue"), 0.0),
        "tick": price["tickSize"],
    }


def set_leverage(session) -> None:
    try:
        session.set_leverage(
            category=CATEGORY, symbol=SYMBOL, buyLeverage=str(LEVERAGE), sellLeverage=str(LEVERAGE)
        )
    except Exception as e:  # noqa: BLE001
        if "110043" in str(e) or "not modified" in str(e).lower():
            return  # leverage already set
        raise


# ======================================================================================
#  ORDER EXECUTION
# ======================================================================================
def execute_trade(session, inst: dict, trade: dict):
    """Returns (placed: bool, telegram_text: str)."""
    is_long = trade["long"]
    side = "Buy" if is_long else "Sell"
    name = "LONG" if is_long else "SHORT"

    if has_open_position(session):
        return False, f"⚠️ <b>{name} skipped</b> ({LABEL}): a position is already open on Bybit."

    tk = session.get_tickers(category=CATEGORY, symbol=SYMBOL)["result"]["list"][0]
    last = _f(tk["lastPrice"])
    sl, tp = trade["sl"], trade["tp"]

    # the signal price was the candle close; make sure the market has not already run past SL/TP
    inside = (sl < last < tp) if is_long else (tp < last < sl)
    if not inside:
        return False, (
            f"⚠️ <b>{name} skipped</b> ({LABEL}): price {fp(last)} is already outside "
            f"SL {fp(sl)} / TP {fp(tp)}."
        )

    equity, avail = get_balance(session)
    if equity <= 0:
        return False, f"⚠️ <b>{name} skipped</b> ({LABEL}): could not read account balance."

    risk_usdt = equity * RISK_PCT / 100.0
    per_unit = abs(last - sl)
    qty = risk_usdt / per_unit

    # margin cap
    max_by_margin = avail * MARGIN_USE_MAX * LEVERAGE / last
    qty = min(qty, max_by_margin, inst["max_mkt_qty"])
    qty_d = floor_to_step(qty, inst["qty_step"])

    if float(qty_d) < inst["min_qty"] or float(qty_d) * last < inst["min_notional"]:
        return False, (
            f"⚠️ <b>{name} skipped</b> ({LABEL}): calculated size {qty_d} is below Bybit minimum "
            f"(balance {equity:.2f} USDT, risk {RISK_PCT}%)."
        )

    sl_s = format(round_to_tick(sl, inst["tick"]), "f")
    tp_s = format(round_to_tick(tp, inst["tick"]), "f")

    r = session.place_order(
        category=CATEGORY,
        symbol=SYMBOL,
        side=side,
        orderType="Market",
        qty=format(qty_d, "f"),
        stopLoss=sl_s,
        takeProfit=tp_s,
        tpslMode="Full",
        slTriggerBy="LastPrice",
        tpTriggerBy="LastPrice",
        positionIdx=0,
    )
    order_id = r["result"].get("orderId", "?")
    real_rr = abs(tp - last) / per_unit
    risk_real = float(qty_d) * per_unit
    return True, (
        f"✅ <b>ORDER PLACED ({LABEL})</b> | {name} {SYMBOL}\n"
        f"Qty: <b>{qty_d}</b> | Leverage: {LEVERAGE}x\n"
        f"Approx fill: {fp(last)}\n"
        f"SL: <b>{sl_s}</b> | TP: <b>{tp_s}</b>\n"
        f"Risk ≈ {risk_real:.2f} USDT ({RISK_PCT}% of {equity:.2f}) | actual RR ≈ 1:{real_rr:.2f}\n"
        f"Order ID: {order_id}"
    )


# ======================================================================================
#  MAIN LOOP
# ======================================================================================
def main():
    session = make_session()

    # check keys / balance / instrument before doing anything
    try:
        equity, _ = get_balance(session)
        inst = get_instrument(session)
        set_leverage(session)
    except Exception as e:  # noqa: BLE001
        send_telegram(f"❌ <b>Bybit {LABEL} connection failed</b>\n{e}\nCheck API key, mode and server location.")
        time.sleep(600)  # avoid a fast restart loop on the host
        sys.exit(1)

    engine = Engine()
    print("Loading history...", flush=True)
    candles = fetch_klines()
    for cd in candles:
        engine.on_candle(cd)          # warm-up: no notifications, no orders
    last_t = candles[-1][0]
    send_telegram(
        f"🤖 <b>Fib Cluster Sniper AUTO bot started ({LABEL})</b>\n"
        f"{SYMBOL} {INTERVAL_MIN}m | RR 1:{RR} | risk {RISK_PCT}% | {LEVERAGE}x\n"
        f"Balance: {equity:.2f} USDT\n"
        f"Last candle: {fmt_time(last_t + CANDLE_MS)}"
    )

    while True:
        try:
            now = time.time()
            next_close = (int(now // (INTERVAL_MIN * 60)) + 1) * INTERVAL_MIN * 60
            time.sleep(max(1, next_close - now + 3))

            fresh = [c for c in fetch_klines(50) if c[0] > last_t]
            for cd in fresh:
                for ev in engine.on_candle(cd):
                    if ev["type"] == "open":
                        send_telegram(msg_open(ev))
                        try:
                            _, text = execute_trade(session, inst, ev["trade"])
                        except Exception as e:  # noqa: BLE001
                            traceback.print_exc()
                            text = f"❌ <b>ORDER FAILED ({LABEL})</b>\n{e}"
                        send_telegram(text)
                    else:
                        send_telegram(msg_close(ev))
                        try:
                            if has_open_position(session):
                                send_telegram("⚠️ Strategy shows this trade closed, but a position is still open on Bybit. Please check it manually.")
                        except Exception:  # noqa: BLE001
                            traceback.print_exc()
                last_t = cd[0]
        except KeyboardInterrupt:
            print("Stopped.")
            sys.exit(0)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            time.sleep(15)


if __name__ == "__main__":
    main()
