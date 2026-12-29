import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("crypto-bot")

# ==========================================
# پیکربندی محیطی
# ==========================================
BALE_BOT_TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
BALE_API_BASE = os.getenv("BALE_API_BASE", "https://tapi.bale.ai").rstrip("/")
BASE_URL = f"{BALE_API_BASE}/bot{BALE_BOT_TOKEN}"

INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "100.0"))
DB_FILE = os.getenv("DB_FILE", "positions_db.json")
SCAN_INTERVAL_SEC = int(os.getenv("SCAN_INTERVAL_SEC", "60"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
LEVERAGE = int(os.getenv("LEVERAGE", "10"))
ADX_THRESHOLD = float(os.getenv("ADX_THRESHOLD", "25.0"))
RESET_ON_BOOT = os.getenv("RESET_ON_BOOT", "false").strip().lower() in ("1", "true", "yes")
ADMIN_CHAT_ID_ENV = os.getenv("ADMIN_CHAT_ID", "").strip()
BALE_PARSE_MODE = os.getenv("BALE_PARSE_MODE", "HTML").strip()

SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT",
    "AVAXUSDT", "DOTUSDT", "LINKUSDT", "TRXUSDT", "TONUSDT", "NEARUSDT", "ATOMUSDT",
    "LTCUSDT", "BCHUSDT", "UNIUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "SUIUSDT",
    "INJUSDT", "FILUSDT", "ETCUSDT", "XLMUSDT", "AAVEUSDT", "MKRUSDT", "RUNEUSDT",
]

# ==========================================
# وضعیت در حافظه
# ==========================================
STATE_LOCK = threading.Lock()
ADMIN_CHAT_ID: Optional[int] = int(ADMIN_CHAT_ID_ENV) if ADMIN_CHAT_ID_ENV.isdigit() else None
PAPER_BALANCE: float = INITIAL_BALANCE
ACTIVE_POSITIONS: List[Dict[str, Any]] = []
TRADE_HISTORY: List[Dict[str, Any]] = []
LAST_SCAN_AT: Optional[str] = None
LAST_ERROR: Optional[str] = None
LAST_FETCH_ERROR: Optional[str] = None
LAST_FAILED_COUNT: int = 0
SCAN_CYCLES: int = 0

BTN_REPORT = "📊 گزارش جامع"
BTN_POSITIONS = "📂 پوزیشن‌ها"
BTN_WINRATE = "📈 وین‌ریت"
BTN_REFRESH = "🔄 اسکن فوری"
BTN_STATUS = "⚙️ وضعیت ربات"
BTN_RESET = "♻️ ریست کامل"


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def progress_bar(percent: float, length: int = 10) -> str:
    clamped = max(0.0, min(100.0, percent))
    filled = round((clamped / 100.0) * length)
    return "▓" * filled + "░" * (length - filled)


def save_database_unlocked() -> None:
    payload = {
        "paper_balance": PAPER_BALANCE,
        "admin_chat_id": ADMIN_CHAT_ID,
        "active_positions": ACTIVE_POSITIONS,
        "trade_history": TRADE_HISTORY,
        "updated_at": utc_now_str(),
    }
    tmp_file = f"{DB_FILE}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, DB_FILE)
    except Exception as exc:
        logger.error("خطا در ذخیره دیتابیس: %s", exc)


def reset_all_data(preserve_admin: bool = True) -> None:
    global PAPER_BALANCE, ACTIVE_POSITIONS, TRADE_HISTORY, ADMIN_CHAT_ID
    global LAST_ERROR, LAST_FETCH_ERROR, LAST_FAILED_COUNT, SCAN_CYCLES
    with STATE_LOCK:
        if not preserve_admin:
            ADMIN_CHAT_ID = None
        PAPER_BALANCE = INITIAL_BALANCE
        ACTIVE_POSITIONS = []
        TRADE_HISTORY = []
        LAST_ERROR = None
        LAST_FETCH_ERROR = None
        LAST_FAILED_COUNT = 0
        SCAN_CYCLES = 0
        save_database_unlocked()
    logger.info("ریست کامل انجام شد. موجودی اولیه: %.2f $", INITIAL_BALANCE)


def load_database() -> None:
    global PAPER_BALANCE, ACTIVE_POSITIONS, TRADE_HISTORY, ADMIN_CHAT_ID
    if RESET_ON_BOOT or not os.path.exists(DB_FILE):
        reset_all_data(preserve_admin=True)
        return

    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        with STATE_LOCK:
            PAPER_BALANCE = float(data.get("paper_balance", INITIAL_BALANCE))
            ACTIVE_POSITIONS = list(data.get("active_positions", []))
            TRADE_HISTORY = list(data.get("trade_history", []))
            saved_admin = data.get("admin_chat_id")
            if ADMIN_CHAT_ID is None and saved_admin is not None:
                ADMIN_CHAT_ID = int(saved_admin)
    except Exception as exc:
        logger.warning("فایل دیتابیس نامعتبر بود، ریست شد: %s", exc)
        reset_all_data(preserve_admin=True)


# ==========================================
# منوی ثابت پایین صفحه و ارتباط با بله
# ==========================================
def get_bottom_reply_keyboard() -> Dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BTN_REPORT}, {"text": BTN_POSITIONS}],
            [{"text": BTN_WINRATE}, {"text": BTN_REFRESH}],
            [{"text": BTN_STATUS}, {"text": BTN_RESET}],
        ],
        "resize_keyboard": True,
        "one_time_keyboard": False,
        "is_persistent": True,
    }


def answer_callback_query(callback_query_id: str, text: Optional[str] = None) -> None:
    if not BALE_BOT_TOKEN or not callback_query_id:
        return
    payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
        payload["show_alert"] = False
    try:
        requests.post(f"{BASE_URL}/answerCallbackQuery", json=payload, timeout=10)
    except Exception as exc:
        logger.error("خطا در پاسخ به callback_query: %s", exc)


def send_bale_message(
    chat_id: int,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    keep_menu: bool = True,
) -> None:
    if not BALE_BOT_TOKEN or not chat_id:
        return
    payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
    if BALE_PARSE_MODE:
        payload["parse_mode"] = BALE_PARSE_MODE
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    elif keep_menu:
        payload["reply_markup"] = get_bottom_reply_keyboard()
    try:
        resp = requests.post(f"{BASE_URL}/sendMessage", json=payload, timeout=15)
        if not resp.ok and BALE_PARSE_MODE:
            payload.pop("parse_mode", None)
            resp = requests.post(f"{BASE_URL}/sendMessage", json=payload, timeout=15)
        if not resp.ok:
            logger.error("خطای ارسال پیام بله (%s): %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.error("استثنا در ارسال پیام بله: %s", exc)


def set_bale_webhook(public_url: str) -> None:
    if not BALE_BOT_TOKEN or not public_url:
        return
    webhook_url = f"{public_url.rstrip('/')}/webhook"
    try:
        resp = requests.post(f"{BASE_URL}/setWebhook", json={"url": webhook_url}, timeout=15)
        logger.info("تنظیم وب‌هوک بله -> %s", resp.text)
    except Exception as exc:
        logger.error("خطا در تنظیم وب‌هوک: %s", exc)


# ==========================================
# قالب‌های گزارش
# ==========================================
def build_report_text() -> str:
    with STATE_LOCK:
        total = len(TRADE_HISTORY)
        wins = sum(1 for t in TRADE_HISTORY if float(t.get("pnl", 0.0)) > 0)
        losses = total - wins
        winrate = (wins / total * 100.0) if total > 0 else 0.0
        net_pnl = PAPER_BALANCE - INITIAL_BALANCE
        roi_pct = (net_pnl / INITIAL_BALANCE * 100.0) if INITIAL_BALANCE > 0 else 0.0
        tp1_hits = sum(1 for t in TRADE_HISTORY if t.get("tp1_hit"))
        tp2_hits = sum(1 for t in TRADE_HISTORY if t.get("tp2_hit"))
        tp3_hits = sum(1 for t in TRADE_HISTORY if t.get("tp3_hit"))
        balance = PAPER_BALANCE
        active_count = len(ACTIVE_POSITIONS)
        milestone_pct = (total / 100.0) * 100.0

    pnl_icon = "🟢" if net_pnl >= 0 else "🔴"
    sign = "+" if net_pnl >= 0 else ""
    return (
        "✨ <b>داشبورد حساب دمو | ADX Filter</b> ✨\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💳 <b>موجودی:</b> {balance:.2f} $  ({sign}{roi_pct:.1f}%)\n"
        f"{pnl_icon} <b>سود/زیان خالص:</b> {sign}{net_pnl:.2f} $\n"
        f"🎯 <b>معاملات بسته:</b> {total}  (✅ {wins} | ❌ {losses})\n"
        f"📂 <b>پوزیشن باز:</b> {active_count} / {MAX_OPEN_POSITIONS}\n\n"
        f"📈 <b>وین‌ریت:</b> {winrate:.1f}%\n"
        f"<code>[{progress_bar(winrate)}]</code>\n\n"
        f"🏁 <b>مسیر ۱۰۰ معامله:</b> {min(total, 100)}/100\n"
        f"<code>[{progress_bar(milestone_pct)}]</code>\n\n"
        "🎯 <b>برخورد اهداف:</b>\n"
        f"  ▫️ TP1: <b>{tp1_hits}</b>   ▫️ TP2: <b>{tp2_hits}</b>   ▫️ TP3: <b>{tp3_hits}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━"
    )


def build_positions_text() -> str:
    with STATE_LOCK:
        if not ACTIVE_POSITIONS:
            return (
                "📂 <b>پوزیشن‌های فعال</b>\n"
                "────────────────────\n"
                "فعلاً معاملهٔ بازی ثبت نشده؛ اسکنر منتظر سیگنال ADX ≥ "
                f"{ADX_THRESHOLD:.0f} است."
            )
        lines = [f"📂 <b>پوزیشن‌های فعال ({len(ACTIVE_POSITIONS)}/{MAX_OPEN_POSITIONS})</b>", "────────────────────"]
        for p in ACTIVE_POSITIONS:
            side_icon = "🟢 LONG" if p.get("side") == "LONG" else "🔴 SHORT"
            tp_marks = (
                ("✓" if p.get("tp1_hit") else "·")
                + ("✓" if p.get("tp2_hit") else "·")
                + ("✓" if p.get("tp3_hit") else "·")
            )
            lines.append(
                f"{side_icon} <b>{p.get('symbol')}</b> (ADX {p.get('adx')})\n"
                f"  ورود: {p.get('entry')} | مارجین: {float(p.get('margin', 0)):.2f}$ | TP: {tp_marks}"
            )
        return "\n".join(lines)


def build_status_text() -> str:
    with STATE_LOCK:
        last_scan = LAST_SCAN_AT or "هنوز انجام نشده"
        err = LAST_ERROR or LAST_FETCH_ERROR or "بدون خطا ✅"
        cycles = SCAN_CYCLES
        failed_cnt = LAST_FAILED_COUNT
    return (
        "⚙️ <b>وضعیت فنی ربات</b>\n"
        "────────────────────\n"
        f"🌐 جفت‌ارزها: {len(SYMBOLS)} نماد\n"
        f"⚡ اهرم: {LEVERAGE}x | آستانه ADX: {ADX_THRESHOLD}\n"
        f"⏱ فاصله اسکن: {SCAN_INTERVAL_SEC}s | سیکل‌ها: {cycles}\n"
        f"🕒 آخرین اسکن: {last_scan}\n"
        f"⚠️ خطای نماد در آخرین سیکل: {failed_cnt}\n"
        f"🩺 سلامت: {err}"
    )


# ==========================================
# موتور اسکن با Failover و تشخیص خطا
# ==========================================
def fetch_ticker_price_with_fallback(symbol: str) -> Optional[float]:
    endpoints = [
        f"https://api.binance.com/api/v3/ticker/price?symbol={symbol}",
        f"https://data-api.binance.vision/api/v3/ticker/price?symbol={symbol}",
    ]
    for url in endpoints:
        try:
            resp = requests.get(url, timeout=8)
            if resp.ok:
                return float(resp.json()["price"])
        except Exception:
            continue
    return None


def fetch_klines_with_fallback(
    symbol: str, interval: str = "1h", limit: int = 40
) -> Tuple[Optional[List[Any]], Optional[str]]:
    endpoints = [
        f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}",
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}",
    ]
    last_err: Optional[str] = None
    for url in endpoints:
        try:
            resp = requests.get(url, timeout=10)
            if resp.ok:
                return resp.json(), None
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
    return None, last_err


def compute_adx_signal(symbol: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    klines, fetch_err = fetch_klines_with_fallback(symbol, interval="1h", limit=40)
    if fetch_err or not klines or len(klines) < 20:
        return None, fetch_err or "short_klines"

    try:
        highs = [float(k[2]) for k in klines]
        lows = [float(k[3]) for k in klines]
        closes = [float(k[4]) for k in klines]

        trs, plus_dm, minus_dm = [], [], []
        for i in range(1, len(klines)):
            h, l, prev_c = highs[i], lows[i], closes[i - 1]
            prev_h, prev_l = highs[i - 1], lows[i - 1]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            up = h - prev_h
            down = prev_l - l
            trs.append(tr)
            plus_dm.append(up if (up > down and up > 0) else 0.0)
            minus_dm.append(down if (down > up and down > 0) else 0.0)

        period = 14
        atr = sum(trs[-period:]) / period
        if atr == 0:
            return None, None
        plus_di = 100.0 * (sum(plus_dm[-period:]) / period) / atr
        minus_di = 100.0 * (sum(minus_dm[-period:]) / period) / atr
        denom = plus_di + minus_di
        adx = 100.0 * abs(plus_di - minus_di) / denom if denom > 0 else 0.0

        if adx < ADX_THRESHOLD:
            return None, None

        side = "LONG" if plus_di > minus_di else "SHORT"
        entry = closes[-1]
        if side == "LONG":
            tp1, tp2, tp3, sl = entry * 1.01, entry * 1.02, entry * 1.035, entry * 0.985
        else:
            tp1, tp2, tp3, sl = entry * 0.99, entry * 0.98, entry * 0.965, entry * 1.015

        return {
            "symbol": symbol,
            "side": side,
            "adx": round(adx, 1),
            "entry": entry,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "sl": sl,
            "opened_at": utc_now_str(),
        }, None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def evaluate_positions_and_scan() -> None:
    global LAST_SCAN_AT, LAST_ERROR, LAST_FETCH_ERROR, LAST_FAILED_COUNT
    global PAPER_BALANCE, SCAN_CYCLES

    closed_notices: List[str] = []
    opened_notices: List[str] = []
    failed_count = 0
    first_fetch_err: Optional[str] = None

    try:
        with STATE_LOCK:
            positions_copy = list(ACTIVE_POSITIONS)
            admin_id = ADMIN_CHAT_ID

        for pos in positions_copy:
            price = fetch_ticker_price_with_fallback(pos["symbol"])
            if price is None:
                continue
            side = pos["side"]
            entry = float(pos["entry"])
            margin = float(pos["margin"])

            if side == "LONG":
                if price >= pos["tp1"]:
                    pos["tp1_hit"] = True
                if price >= pos["tp2"]:
                    pos["tp2_hit"] = True
                if price >= pos["tp3"]:
                    pos["tp3_hit"] = True
                pnl_pct = ((price - entry) / entry) * LEVERAGE
                hit_sl = price <= pos["sl"]
                hit_tp3 = price >= pos["tp3"]
            else:
                if price <= pos["tp1"]:
                    pos["tp1_hit"] = True
                if price <= pos["tp2"]:
                    pos["tp2_hit"] = True
                if price <= pos["tp3"]:
                    pos["tp3_hit"] = True
                pnl_pct = ((entry - price) / entry) * LEVERAGE
                hit_sl = price >= pos["sl"]
                hit_tp3 = price <= pos["tp3"]

            if hit_sl or hit_tp3:
                pnl_usd = max(-margin, margin * pnl_pct)
                with STATE_LOCK:
                    PAPER_BALANCE = max(0.0, PAPER_BALANCE + pnl_usd)
                    ACTIVE_POSITIONS[:] = [p for p in ACTIVE_POSITIONS if p is not pos]
                    TRADE_HISTORY.append({
                        "symbol": pos["symbol"],
                        "side": side,
                        "entry": entry,
                        "exit": price,
                        "pnl": round(pnl_usd, 2),
                        "tp1_hit": bool(pos.get("tp1_hit")),
                        "tp2_hit": bool(pos.get("tp2_hit")),
                        "tp3_hit": bool(pos.get("tp3_hit")),
                        "closed_at": utc_now_str(),
                    })
                    save_database_unlocked()
                icon = "✅" if pnl_usd > 0 else "❌"
                sign = "+" if pnl_usd >= 0 else ""
                closed_notices.append(f"{icon} بسته شد: <b>{pos['symbol']}</b> ({side}) | {sign}{pnl_usd:.2f} $")

        with STATE_LOCK:
            can_open = len(ACTIVE_POSITIONS) < MAX_OPEN_POSITIONS and PAPER_BALANCE >= 10.0
            existing_symbols = {p["symbol"] for p in ACTIVE_POSITIONS}
            margin_to_use = round(PAPER_BALANCE * 0.25, 2)

        if can_open:
            for symbol in SYMBOLS:
                if symbol in existing_symbols:
                    continue
                signal, fetch_err = compute_adx_signal(symbol)
                if fetch_err:
                    failed_count += 1
                    if first_fetch_err is None:
                        first_fetch_err = f"{symbol}: {fetch_err}"
                    continue
                if signal:
                    signal.update({"margin": margin_to_use, "tp1_hit": False, "tp2_hit": False, "tp3_hit": False})
                    with STATE_LOCK:
                        if len(ACTIVE_POSITIONS) < MAX_OPEN_POSITIONS:
                            ACTIVE_POSITIONS.append(signal)
                            save_database_unlocked()
                    opened_notices.append(
                        f"🚀 باز شد: <b>{symbol}</b> ({signal['side']}) | ADX {signal['adx']} | مارجین {margin_to_use:.2f}$"
                    )
                    break

        with STATE_LOCK:
            SCAN_CYCLES += 1
            LAST_SCAN_AT = utc_now_str()
            LAST_FAILED_COUNT = failed_count
            LAST_FETCH_ERROR = first_fetch_err
            LAST_ERROR = None

        if admin_id and (closed_notices or opened_notices):
            summary = "\n".join(closed_notices + opened_notices)
            send_bale_message(admin_id, f"🔔 <b>به‌روزرسانی معاملات</b>\n{summary}")
    except Exception as exc:
        with STATE_LOCK:
            LAST_ERROR = str(exc)
        logger.error("خطا در حلقه اسکن: %s", exc)


def background_scanner_loop() -> None:
    while True:
        evaluate_positions_and_scan()
        time.sleep(SCAN_INTERVAL_SEC)


# ==========================================
# اجرای دستورات و وب‌هوک
# ==========================================
def execute_command(chat_id: int, command_key: str) -> None:
    if command_key == "report":
        send_bale_message(chat_id, build_report_text())
    elif command_key == "positions":
        send_bale_message(chat_id, build_positions_text())
    elif command_key == "winrate":
        with STATE_LOCK:
            total = len(TRADE_HISTORY)
            wins = sum(1 for t in TRADE_HISTORY if float(t.get("pnl", 0.0)) > 0)
            wr = (wins / total * 100.0) if total > 0 else 0.0
        send_bale_message(
            chat_id,
            f"📈 <b>وین‌ریت واقعی</b>\n<code>[{progress_bar(wr)}]</code> <b>{wr:.1f}%</b> ({wins}/{total})",
        )
    elif command_key == "refresh":
        evaluate_positions_and_scan()
        send_bale_message(chat_id, build_report_text())
    elif command_key == "status":
        send_bale_message(chat_id, build_status_text())
    elif command_key == "reset":
        reset_all_data(preserve_admin=True)
        send_bale_message(
            chat_id,
            "♻️ <b>ریست کامل انجام شد</b>\n"
            "────────────────────\n"
            f"💳 موجودی شروع: <b>{INITIAL_BALANCE:.2f} $</b>\n"
            "🎯 شمارنده معاملات و پوزیشن‌ها صفر شد.",
        )


def handle_bale_update(update: Dict[str, Any]) -> None:
    global ADMIN_CHAT_ID

    if "callback_query" in update:
        cq = update["callback_query"]
        chat_id = cq.get("message", {}).get("chat", {}).get("id")
        if not chat_id:
            return
        with STATE_LOCK:
            ADMIN_CHAT_ID = chat_id
            save_database_unlocked()
        mapping = {
            "cmd_report": ("report", "در حال ارسال گزارش..."),
            "cmd_positions": ("positions", None),
            "cmd_winrate": ("winrate", None),
            "cmd_refresh": ("refresh", "اسکن انجام شد"),
            "cmd_status": ("status", None),
            "cmd_reset": ("reset", "صفر شد"),
        }
        data = cq.get("data", "")
        if data in mapping:
            key, ack = mapping[data]
            answer_callback_query(cq.get("id", ""), ack)
            execute_command(chat_id, key)
        return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg.get("chat", {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id:
        return

    with STATE_LOCK:
        if ADMIN_CHAT_ID != chat_id:
            ADMIN_CHAT_ID = chat_id
            save_database_unlocked()

    cmd = text.lower()
    if text == BTN_REPORT or cmd in ("/start", "/report", "/stats", "گزارش", "آمار", "شروع", "منو"):
        execute_command(chat_id, "report")
    elif text == BTN_POSITIONS or cmd in ("/positions", "پوزیشن", "پوزیشن‌ها"):
        execute_command(chat_id, "positions")
    elif text == BTN_WINRATE or cmd in ("/winrate", "وین‌ریت"):
        execute_command(chat_id, "winrate")
    elif text in (BTN_REFRESH, "🔄 تازه‌سازی") or cmd in ("/refresh", "تازه‌سازی", "اسکن فوری"):
        execute_command(chat_id, "refresh")
    elif text == BTN_STATUS or cmd in ("/status", "وضعیت"):
        execute_command(chat_id, "status")
    elif text == BTN_RESET or cmd in ("/reset", "ریست", "صفر"):
        execute_command(chat_id, "reset")
    else:
        send_bale_message(
            chat_id,
            "✨ از منوی پایین صفحه برای گزارش، پوزیشن‌ها یا اسکن فوری استفاده کنید.",
        )


# ==========================================
# سرور Flask برای Render
# ==========================================
app = Flask(__name__)


@app.get("/")
def health():
    return jsonify({
        "status": "ok",
        "balance": PAPER_BALANCE,
        "closed_trades": len(TRADE_HISTORY),
        "open_positions": len(ACTIVE_POSITIONS),
        "scan_cycles": SCAN_CYCLES,
        "last_scan_at": LAST_SCAN_AT,
        "last_failed_count": LAST_FAILED_COUNT,
        "last_fetch_error": LAST_FETCH_ERROR,
        "last_error": LAST_ERROR,
    })


@app.post("/webhook")
def webhook():
    handle_bale_update(request.get_json(silent=True) or {})
    return jsonify({"ok": True})


@app.post("/admin/reset")
def admin_reset():
    reset_all_data(preserve_admin=True)
    if ADMIN_CHAT_ID:
        send_bale_message(ADMIN_CHAT_ID, f"♻️ ریست کامل انجام شد. موجودی: {INITIAL_BALANCE:.2f} $")
    return jsonify({"ok": True, "balance": PAPER_BALANCE})


load_database()
PUBLIC_RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
if PUBLIC_RENDER_URL:
    set_bale_webhook(PUBLIC_RENDER_URL)

SCANNER_THREAD = threading.Thread(target=background_scanner_loop, daemon=True)
SCANNER_THREAD.start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
