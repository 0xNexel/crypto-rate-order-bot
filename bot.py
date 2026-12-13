#!/usr/bin/env python3
"""Zero-dependency Crypto OTC / P2P Exchange Telegram Bot (Python 3 stdlib)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_config(config_path: Path) -> dict[str, Any]:
    """Load and validate OTC bot configuration from JSON."""
    if not config_path.exists():
        raise FileNotFoundError(f"Config not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    required = ["brand_name", "min_usd", "max_usd", "spread_buy_pct", "spread_sell_pct", "pairs", "fiat_methods"]
    for key in required:
        if key not in cfg:
            raise ValueError(f"Missing required config key: {key}")
    if not isinstance(cfg["pairs"], dict) or not cfg["pairs"]:
        raise ValueError("Config 'pairs' must be a non-empty object.")
    return cfg


class RateCache:
    """Fetches spot USD/RUB rates from CoinGecko with 60s cache and safe fallback."""

    def __init__(self, cfg: dict[str, Any], ttl_seconds: int = 60) -> None:
        self.cfg = cfg
        self.ttl_seconds = ttl_seconds
        self._cached_at: float = 0.0
        self._rates: dict[str, dict[str, float]] = {}
        self._source: str = "fallback"

    def _fallback_rates(self) -> dict[str, dict[str, float]]:
        usd_rub = float(self.cfg.get("usd_to_rub_fallback", 95.0))
        out: dict[str, dict[str, float]] = {}
        for symbol, meta in self.cfg["pairs"].items():
            usd = float(meta["fallback_usd"])
            out[symbol] = {"usd": usd, "rub": usd * usd_rub}
        return out

    def get_rates(self, allow_network: bool = True) -> tuple[dict[str, dict[str, float]], str]:
        now = time.monotonic()
        if self._rates and (now - self._cached_at) < self.ttl_seconds:
            return self._rates, self._source

        rates = self._fallback_rates()
        source = "fallback"

        if allow_network:
            ids = ",".join(meta["coingecko_id"] for meta in self.cfg["pairs"].values())
            url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd,rub"
            req = urllib.request.Request(url, headers={"User-Agent": "FastOTC-Bot/1.0", "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                parsed: dict[str, dict[str, float]] = {}
                for symbol, meta in self.cfg["pairs"].items():
                    cg_id = meta["coingecko_id"]
                    entry = payload.get(cg_id, {})
                    if "usd" in entry and "rub" in entry:
                        parsed[symbol] = {"usd": float(entry["usd"]), "rub": float(entry["rub"])}
                    else:
                        parsed[symbol] = rates[symbol]
                rates = parsed
                source = "coingecko"
            except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
                pass

        self._rates = rates
        self._source = source
        self._cached_at = now
        return rates, source


def calc_quote(
    spot_usd: float,
    spot_rub: float,
    amount_crypto: float,
    side: str,
    spread_buy_pct: float,
    spread_sell_pct: float,
) -> dict[str, float]:
    """Compute OTC quote applying buy/sell spread."""
    if amount_crypto <= 0:
        raise ValueError("Amount must be positive.")
    if side == "buy":
        factor = 1.0 + (spread_buy_pct / 100.0)
    elif side == "sell":
        factor = 1.0 - (spread_sell_pct / 100.0)
    else:
        raise ValueError(f"Unsupported side: {side}")

    unit_usd = spot_usd * factor
    unit_rub = spot_rub * factor
    return {
        "unit_usd": unit_usd,
        "unit_rub": unit_rub,
        "total_usd": unit_usd * amount_crypto,
        "total_rub": unit_rub * amount_crypto,
    }


class OrderStore:
    """SQLite persistence for OTC orders."""

    def __init__(self, db_path: str | Path) -> None:
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                side TEXT NOT NULL,
                asset TEXT NOT NULL,
                amount_crypto REAL NOT NULL,
                fiat_total REAL NOT NULL,
                method TEXT NOT NULL,
                contact TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new'
            )
            """
        )
        self.conn.commit()

    def create_order(
        self,
        user_id: int,
        username: str,
        side: str,
        asset: str,
        amount_crypto: float,
        fiat_total: float,
        method: str,
        contact: str,
        status: str = "new",
    ) -> int:
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        cur = self.conn.execute(
            """
            INSERT INTO orders (created_at, user_id, username, side, asset, amount_crypto, fiat_total, method, contact, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (created_at, user_id, username, side, asset, amount_crypto, fiat_total, method, contact, status),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def recent_orders(self, limit: int = 10) -> list[sqlite3.Row]:
        cur = self.conn.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return cur.fetchall()

    def close(self) -> None:
        self.conn.close()


class TelegramClient:
    """Minimal Bot API wrapper over urllib.request."""

    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/{method}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send_message(self, chat_id: int | str, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self.call("sendMessage", payload, timeout=15)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        self.call("answerCallbackQuery", payload, timeout=10)


def fmt_num(val: float, decimals: int = 2) -> str:
    return f"{val:,.{decimals}f}".replace(",", " ")


def build_main_menu() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Купить крипту", "callback_data": "act:buy"},
                {"text": "Продать крипту", "callback_data": "act:sell"},
            ],
            [
                {"text": "Актуальные курсы", "callback_data": "act:rates"},
                {"text": "Условия и лимиты", "callback_data": "act:limits"},
            ],
        ]
    }


def build_coins_keyboard(cfg: dict[str, Any], side: str) -> dict[str, Any]:
    buttons = [{"text": sym, "callback_data": f"coin:{side}:{sym}"} for sym in cfg["pairs"].keys()]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    rows.append([{"text": "Отмена", "callback_data": "act:cancel"}])
    return {"inline_keyboard": rows}


def build_methods_keyboard(cfg: dict[str, Any]) -> dict[str, Any]:
    rows = [[{"text": m, "callback_data": f"method:{idx}"}] for idx, m in enumerate(cfg["fiat_methods"])]
    rows.append([{"text": "Отмена", "callback_data": "act:cancel"}])
    return {"inline_keyboard": rows}


def format_rates_message(cfg: dict[str, Any], rates: dict[str, dict[str, float]], source: str) -> str:
    buy_pct = float(cfg["spread_buy_pct"])
    sell_pct = float(cfg["spread_sell_pct"])
    tag = "биржевой курс (CoinGecko)" if source == "coingecko" else "резервный курс конфига"
    lines = [
        f"Актуальные курсы — {cfg['brand_name']}",
        f"Источник: {tag}",
        "",
    ]
    for sym, spot in rates.items():
        q_buy = calc_quote(spot["usd"], spot["rub"], 1.0, "buy", buy_pct, sell_pct)
        q_sell = calc_quote(spot["usd"], spot["rub"], 1.0, "sell", buy_pct, sell_pct)
        lines.append(
            f"{sym}: покупка у нас {fmt_num(q_buy['unit_rub'])} ₽ (${fmt_num(q_buy['unit_usd'])}) | "
            f"продажа нам {fmt_num(q_sell['unit_rub'])} ₽ (${fmt_num(q_sell['unit_usd'])})"
        )
    return "\n".join(lines)


def format_limits_message(cfg: dict[str, Any]) -> str:
    methods = ", ".join(cfg["fiat_methods"])
    return (
        f"Условия обмена — {cfg['brand_name']}\n\n"
        f"Лимит на заявку: ${fmt_num(float(cfg['min_usd']), 0)} – ${fmt_num(float(cfg['max_usd']), 0)}\n"
        f"Режим работы: {cfg.get('working_hours', 'по графику')}\n"
        f"Способы расчёта: {methods}\n"
        f"Поддержка: {cfg.get('support_handle', 'оператор в боте')}"
    )


def run_self_test(cfg_path: Path) -> int:
    cfg = load_config(cfg_path)
    cache = RateCache(cfg)
    rates, source = cache.get_rates(allow_network=True)
    assert set(rates.keys()) == set(cfg["pairs"].keys()), "Missing symbols in rates"

    usdt = rates["USDT"]
    buy_q = calc_quote(usdt["usd"], usdt["rub"], 100.0, "buy", float(cfg["spread_buy_pct"]), float(cfg["spread_sell_pct"]))
    sell_q = calc_quote(usdt["usd"], usdt["rub"], 100.0, "sell", float(cfg["spread_buy_pct"]), float(cfg["spread_sell_pct"]))
    assert buy_q["total_usd"] > 100.0, "Buy quote must include positive spread"
    assert sell_q["total_usd"] < 100.0, "Sell quote must apply sell discount"

    store = OrderStore(":memory:")
    order_id = store.create_order(
        user_id=123456,
        username="test_user",
        side="buy",
        asset="USDT",
        amount_crypto=100.0,
        fiat_total=buy_q["total_rub"],
        method=cfg["fiat_methods"][0],
        contact="@test_user",
    )
    assert order_id == 1
    rows = store.recent_orders(5)
    assert len(rows) == 1 and rows[0]["asset"] == "USDT" and rows[0]["status"] == "new"
    store.close()

    print(
        f"SELF-TEST PASSED | brand='{cfg['brand_name']}' | rate_source={source} | "
        f"100 USDT buy={fmt_num(buy_q['total_rub'])} RUB (${fmt_num(buy_q['total_usd'])}) | "
        f"100 USDT sell={fmt_num(sell_q['total_rub'])} RUB (${fmt_num(sell_q['total_usd'])}) | sqlite_order_id={order_id}"
    )
    return 0


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    default_cfg = base_dir / "config.json"

    args = sys.argv[1:]
    if "--self-test" in args:
        idx = args.index("--self-test")
        cfg_arg = args[idx + 1] if len(args) > idx + 1 and not args[idx + 1].startswith("-") else os.environ.get("OTC_CONFIG", str(default_cfg))
        return run_self_test(Path(cfg_arg))

    cfg_arg = args[0] if args else os.environ.get("OTC_CONFIG", str(default_cfg))
    cfg = load_config(Path(cfg_arg))

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print(
            "BOT_TOKEN is required.\n"
            "Set environment variables before running:\n"
            "  $env:BOT_TOKEN='123456:ABC...'\n"
            "  $env:OPERATOR_CHAT_ID='123456789'  # optional; send /myid to the bot to get yours\n"
            f"  python {Path(__file__).name}",
            file=sys.stderr,
        )
        return 1

    operator_chat_id = os.environ.get("OPERATOR_CHAT_ID", "").strip()
    tg = TelegramClient(token)
    cache = RateCache(cfg)
    store = OrderStore(base_dir / "orders.db")
    user_state: dict[int, dict[str, Any]] = {}

    print(f"OTC bot started for '{cfg['brand_name']}'. Polling Telegram updates...")
    offset = 0

    try:
        while True:
            try:
                res = tg.call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1

                    if "callback_query" in upd:
                        cq = upd["callback_query"]
                        chat_id = cq["message"]["chat"]["id"]
                        data = cq.get("data", "")
                        tg.answer_callback(cq["id"])

                        if data == "act:cancel":
                            user_state.pop(chat_id, None)
                            tg.send_message(chat_id, "Заявка отменена. Выберите действие:", reply_markup=build_main_menu())
                        elif data == "act:rates":
                            rates, src = cache.get_rates()
                            tg.send_message(chat_id, format_rates_message(cfg, rates, src), reply_markup=build_main_menu())
                        elif data == "act:limits":
                            tg.send_message(chat_id, format_limits_message(cfg), reply_markup=build_main_menu())
                        elif data in ("act:buy", "act:sell"):
                            side = data.split(":", 1)[1]
                            label = "покупки" if side == "buy" else "продажи"
                            user_state.pop(chat_id, None)
                            tg.send_message(chat_id, f"Выберите монету для {label}:", reply_markup=build_coins_keyboard(cfg, side))
                        elif data.startswith("coin:"):
                            _, side, symbol = data.split(":", 2)
                            if symbol not in cfg["pairs"]:
                                tg.send_message(chat_id, "Монета не поддерживается.", reply_markup=build_main_menu())
                                continue
                            rates, _ = cache.get_rates()
                            spot = rates[symbol]
                            q = calc_quote(
                                spot["usd"],
                                spot["rub"],
                                1.0,
                                side,
                                float(cfg["spread_buy_pct"]),
                                float(cfg["spread_sell_pct"]),
                            )
                            user_state[chat_id] = {"step": "await_amount", "side": side, "asset": symbol}
                            action_word = "купить" if side == "buy" else "продать"
                            tg.send_message(
                                chat_id,
                                f"Выбрано: {symbol}\n"
                                f"Текущий курс: {fmt_num(q['unit_rub'])} ₽ (${fmt_num(q['unit_usd'])})\n\n"
                                f"Введите количество {symbol}, которое хотите {action_word} (например, 250):",
                            )
                        elif data.startswith("method:"):
                            state = user_state.get(chat_id)
                            if not state or state.get("step") != "await_method":
                                tg.send_message(chat_id, "Сессия истекла. Нажмите /start.", reply_markup=build_main_menu())
                                continue
                            try:
                                m_idx = int(data.split(":", 1)[1])
                                method = cfg["fiat_methods"][m_idx]
                            except (ValueError, IndexError):
                                tg.send_message(chat_id, "Способ не найден. Нажмите /start.")
                                continue
                            state["method"] = method
                            state["step"] = "await_contact"
                            hint = "кошелёк/сеть для получения и контакт (@username или телефон)" if state["side"] == "buy" else "реквизиты/банк для выплаты и контакт (@username или телефон)"
                            tg.send_message(chat_id, f"Способ расчёта: {method}\n\nУкажите {hint}:")
                        continue

                    msg = upd.get("message")
                    if not msg or "text" not in msg:
                        continue

                    chat_id = msg["chat"]["id"]
                    text = msg["text"].strip()
                    user_id = int(msg.get("from", {}).get("id", chat_id))
                    username = msg.get("from", {}).get("username") or msg.get("from", {}).get("first_name") or "client"

                    if text == "/myid":
                        tg.send_message(chat_id, f"Ваш chat_id: {chat_id}")
                        continue

                    if text == "/rates":
                        rates, src = cache.get_rates()
                        tg.send_message(chat_id, format_rates_message(cfg, rates, src))
                        continue

                    if text == "/orders":
                        if not operator_chat_id or str(chat_id) != operator_chat_id:
                            tg.send_message(chat_id, "Команда доступна только оператору обменника.")
                            continue
                        rows = store.recent_orders(10)
                        if not rows:
                            tg.send_message(chat_id, "Заявок пока нет.")
                            continue
                        out = ["Последние заявки:", ""]
                        for r in rows:
                            out.append(
                                f"#{r['id']} | {r['created_at']} | {r['side'].upper()} {r['amount_crypto']} {r['asset']} "
                                f"({fmt_num(r['fiat_total'])} ₽) | {r['method']} | @{r['username']} | {r['contact']}"
                            )
                        tg.send_message(chat_id, "\n".join(out))
                        continue

                    if text == "/start":
                        user_state.pop(chat_id, None)
                        rates, src = cache.get_rates()
                        intro = (
                            f"{cfg['brand_name']} — обмен криптовалют без скрытых комиссий.\n"
                            f"{cfg.get('working_hours', '')}\n\n"
                            f"{format_rates_message(cfg, rates, src)}\n\n"
                            "Выберите действие:"
                        ).strip()
                        tg.send_message(chat_id, intro, reply_markup=build_main_menu())
                        continue

                    state = user_state.get(chat_id)
                    if state and state.get("step") == "await_amount":
                        try:
                            amount = float(text.replace(",", "."))
                        except ValueError:
                            tg.send_message(chat_id, "Введите число, например `150` или `0.5`.")
                            continue
                        if amount <= 0:
                            tg.send_message(chat_id, "Сумма должна быть больше нуля.")
                            continue

                        rates, _ = cache.get_rates()
                        spot = rates[state["asset"]]
                        quote = calc_quote(
                            spot["usd"],
                            spot["rub"],
                            amount,
                            state["side"],
                            float(cfg["spread_buy_pct"]),
                            float(cfg["spread_sell_pct"]),
                        )
                        min_usd = float(cfg["min_usd"])
                        max_usd = float(cfg["max_usd"])
                        if quote["total_usd"] < min_usd or quote["total_usd"] > max_usd:
                            tg.send_message(
                                chat_id,
                                f"Сумма заявки (${fmt_num(quote['total_usd'])}) вне лимита ${fmt_num(min_usd, 0)}–${fmt_num(max_usd, 0)}. Введите другую сумму:",
                            )
                            continue

                        state["amount"] = amount
                        state["quote"] = quote
                        state["step"] = "await_method"
                        side_txt = "К оплате" if state["side"] == "buy" else "Вы получите"
                        tg.send_message(
                            chat_id,
                            f"Расчёт: {amount:g} {state['asset']}\n"
                            f"{side_txt}: {fmt_num(quote['total_rub'])} ₽ (${fmt_num(quote['total_usd'])})\n\n"
                            "Выберите способ расчёта:",
                            reply_markup=build_methods_keyboard(cfg),
                        )
                        continue

                    if state and state.get("step") == "await_contact":
                        quote = state["quote"]
                        order_id = store.create_order(
                            user_id=user_id,
                            username=username,
                            side=state["side"],
                            asset=state["asset"],
                            amount_crypto=float(state["amount"]),
                            fiat_total=float(quote["total_rub"]),
                            method=state["method"],
                            contact=text,
                        )
                        side_label = "ПОКУПКА" if state["side"] == "buy" else "ПРОДАЖА"
                        order_summary = (
                            f"Заявка #{order_id} ({side_label})\n"
                            f"Клиент: @{username} (id {user_id})\n"
                            f"Актив: {state['amount']:g} {state['asset']}\n"
                            f"Сумма: {fmt_num(quote['total_rub'])} ₽ (${fmt_num(quote['total_usd'])})\n"
                            f"Способ: {state['method']}\n"
                            f"Контакт / реквизиты: {text}"
                        )
                        user_state.pop(chat_id, None)

                        if operator_chat_id:
                            tg.send_message(operator_chat_id, order_summary)
                        else:
                            print("--- NEW OTC ORDER ---\n" + order_summary + "\n---------------------")

                        tg.send_message(
                            chat_id,
                            f"Заявка #{order_id} создана и передана оператору ({cfg.get('support_handle', 'поддержка')}).\n"
                            "Курс фиксируется после подтверждения сделки в чате.",
                            reply_markup=build_main_menu(),
                        )
                        continue

                    tg.send_message(chat_id, "Нажмите /start для меню обмена или /rates для просмотра курсов.")

            except urllib.error.URLError as exc:
                print(f"Network error: {exc}", file=sys.stderr)
                time.sleep(3)
            except Exception as exc:
                print(f"Unexpected error: {exc}", file=sys.stderr)
                time.sleep(2)
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
