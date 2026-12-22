# Fib Cluster Sniper - Bybit bot

- `fib_cluster_bot.py`        : strategy Engine + single-coin signals (Telegram). Do not edit.
- `fib_cluster_bot_auto.py`   : single coin, auto orders on Bybit (DEMO by default).
- `fib_cluster_bot_multi.py`  : MULTIPLE coins, auto orders on Bybit. Start THIS file.

5m only, fixed RR 1:2.2, market entry with exchange-side SL and TP.

## Run
1. Copy `.env.example` to `.env`, fill in Telegram + Bybit Demo API keys. Never commit `.env`.
2. `pip install -r requirements.txt`
3. `python fib_cluster_bot_multi.py`

Python 3.10 - 3.12.
