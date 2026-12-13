# Crypto Rate & Order Desk Telegram Bot

Zero-dependency **Python 3** Telegram bot (`urllib`, `sqlite3`, `json`, `threading` — standard library only, zero `pip` bloat) built for live market rate calculation, configurable buy/sell spreads, and persistent order intake with instant operator alerts.

## Key Features
- **Zero External Dependencies:** Runs anywhere Python 3.9+ is installed without `pip install` or fragile third-party frameworks.
- **Live Market Rates + Safe Fallback:** Polls CoinGecko simple price API (`USDT`, `TON`, `SOL`, `BTC`, `ETH`) with a 60-second in-memory cache and static fallback prices if the external API rate-limits or times out.
- **Configurable Spread Engine:** Separate `spread_buy_pct` and `spread_sell_pct` math, min/max USD limits, and customizable settlement methods via `config.json`.
- **SQLite Persistence:** Stores every user order in local `orders.db` with user handle, asset, direction, quoted rate, and status tracking.
- **Built-In Diagnostics:** Run `python bot.py --self-test` to validate rate fetching, spread calculation, and SQLite write/read behavior offline or online.

---

## Setup & Usage

1. Copy `config.example.json` to `config.json` and customize pairs, spreads, and support handle:
   ```bash
   cp config.example.json config.json
   ```
2. Run the built-in self-test:
   ```bash
   python bot.py --self-test
   ```
3. Set your Telegram bot token and admin chat ID, then start the bot:
   ```bash
   export BOT_TOKEN="123456:ABC..."
   export ADMIN_CHAT_ID="123456789"
   python bot.py
   ```

## Bot Commands
- `/start` — Main calculator menu (Buy / Sell flow)
- `/rates` — Current quoted buy & sell rates across configured assets
- `/orders` — View recent submitted orders (for users / admin)
- `/myid` — Print Telegram chat ID (handy when configuring `ADMIN_CHAT_ID`)
