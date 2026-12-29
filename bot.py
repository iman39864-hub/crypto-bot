import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
from flask import Flask, jsonify, request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("crypto-bot")

# ==========================================
# پیکربندی محیطی (Environment Variables)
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
RESET_ON_BOOT = os.getenv("RESET_ON_BOOT", "true").strip().lower() in ("1", "true", "yes")
ADMIN_CHAT_ID_ENV = os.getenv("ADMIN_CHAT_ID", "").strip()

SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT",
    "AVAXUSDT", "DOTUSDT", "LINKUSDT", "TRXUSDT", "TONUSDT", "NEARUSDT", "ATOMUSDT",
    "LTCUSDT", "BCHUSDT", "UNIUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "SUIUSDT",
    "INJUSDT", "FILUSDT", "ETCUSDT", "XLMUSDT", "AAVEUSDT", "MKRUSDT", "RUNEUSDT",
]

# ==========================================
# وضعیت در حافظه (State)
# ==========================================
STATE_LOCK = threading.Lock()
ADMIN_CHAT_ID: Optional[int] = int(ADMIN_CHAT_ID_ENV) if ADMIN_CHAT_ID_ENV.isdigit() else None
PAPER_BALANCE: float = INITIAL_BALANCE
ACTIVE_POSITIONS: List[Dict[str, Any]] = []
TRADE_HISTORY: List[Dict[str, Any]] = []
LAST_SCAN_AT: Optional[str] = None
LAST_ERROR: Optional[str] = None


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def build_empty_db(admin_chat_id: Optional[int] = None) -> Dict[str, Any]:
    return {
        "paper_balance": INITIAL_BALANCE,
        "admin_chat_id": admin_chat_id,
        "active_positions": [],
        "trade_history": [],
        "reset_at": utc_now_str(),
    }


def save_database() -> None:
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
    global PAPER_BALANCE, ACTIVE_POSITIONS, TRADE_HISTORY, ADMIN_CHAT_ID, LAST_ERROR
    with STATE_LOCK:
        if not preserve_admin:
            ADMIN_CHAT_ID = None
        PAPER_BALANCE = INITIAL_BALANCE
        ACTIVE_POSITIONS = []
        TRADE_HISTORY = []
        LAST_ERROR = None
        empty_payload = build_empty_db(ADMIN_CHAT_ID)
        try:
            with open(DB_FILE, "w", encoding="utf-8") as f:
                json.dump(empty_payload, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.error("خطا در ریست فایل دیتابیس: %s", exc)
    logger.info("تمام آمار و پوزیشن‌ها صفر و ریست شدند. موجودی: %.2f $", INITIAL_BALANCE)


def load_database() -> None:
    global PAPER_BALANCE, ACTIVE_POSITIONS, TRADE_HISTORY, ADMIN_CHAT_ID
    if RESET_ON_BOOT:
        reset_all_data(preserve_admin=True)
        return

    if not os.path.exists(DB_FILE):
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
        logger.warning("فایل دیتابیس خراب یا ناقص بود، ریست انجام شد: %s", exc)
        reset_all_data(preserve_admin=True)


# ==========================================
# کیبورد شیشه‌ای و توابع ارتباط با بله
# ==========================================
def get_main_inline_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "📊 گزارش جامع", "callback_data": "cmd_report"},
                {"text": "📂 پوزیشن‌ها", "callback_data": "cmd_positions"},
            ],
            [
                {"text": "📈 وین‌ریت", "callback_data": "cmd_winrate"},
                {"text": "🔄 تازه‌سازی", "callback_data": "cmd_refresh"},
            ],
            [
                {"text": "♻️ ریست کامل", "callback_data": "cmd_reset"},
            ],
        ]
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
    keep_buttons: bool = True,
) -> None:
    if not BALE_BOT_TOKEN or not chat_id:
        logger.warning("BALE_BOT_TOKEN یا chat_id تنظیم نشده است.")
        return
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    elif keep_buttons:
        payload["reply_markup"] = get_main_inline_keyboard()
    try:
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
        resp = requests.post(
            f"{BASE_URL}/setWebhook",
            json={"url": webhook_url},
            timeout=15,
        )
        logger.info("تنظیم وب‌هوک بله به %s -> %s", webhook_url, resp.text)
    except Exception as exc:
        logger.error("خطا در تنظیم وب‌هوک: %s", exc)


# ==========================================
# گزارش‌ها و محاسبات
# ==========================================
def build_report_text() -> str:
    with STATE_LOCK:
        total = len(TRADE_HISTORY)
        wins = sum(1 for t in TRADE_HISTORY if float(t.get("pnl", 0.0)) > 0)
        losses = total - wins
        winrate = (wins / total * 100.0) if total > 0 else 0.0
        net_pnl = PAPER_BALANCE - INITIAL_BALANCE
        tp1_hits = sum(1 for t in TRADE_HISTORY if t.get("tp1_hit"))
        tp2_hits = sum(1 for t in TRADE_HISTORY if t.get("tp2_hit"))
        tp3_hits = sum(1 for t in TRADE_HISTORY if t.get("tp3_hit"))
        balance = PAPER_BALANCE
        active_count = len(ACTIVE_POSITIONS)

    sign = "+" if net_pnl >= 0 else ""
    return (
        "📊 گزارش جامع حساب دمو (ADX Filter + Real WinRate):\n"
        "──────────────────────\n"
        f"💳 موجودی کل حساب: {balance:.2f} $\n"
        f"🎯 کل معاملات بسته شده: {total}\n"
        f"✅ موفق: {wins} | ❌ ناموفق: {losses}\n"
        f"📈 درصد وین‌ریت واقعی: {winrate:.1f}%\n"
        f"💰 سود/زیان خالص کل: {sign}{net_pnl:.2f} $\n"
        f"📂 پوزیشن‌های باز فعلی: {active_count}\n\n"
        "📌 آمار تفکیکی اهداف:\n"
        f"• تعداد برخورد به TP1: `{tp1_hits}` بار\n"
        f"• تعداد برخورد به TP2: `{tp2_hits}` بار\n"
        f"• تعداد برخورد به TP3: `{tp3_hits}` بار\n"
        "──────────────────────"
    )


def build_positions_text() -> str:
    with STATE_LOCK:
        if not ACTIVE_POSITIONS:
            return "📂 در حال حاضر هیچ پوزیشن بازی وجود ندارد."
        lines = [f"📂 پوزیشن‌های باز ({len(ACTIVE_POSITIONS)}):"]
        for pos in ACTIVE_POSITIONS:
            lines.append(
                f"• {pos.get('symbol')} | {pos.get('side')} | ورود: {pos.get('entry')} | حجم: {pos.get('margin', 0):.2f}$"
            )
        return "\n".join(lines)


# ==========================================
# موتور اسکن و مدیریت معاملات دمو
# ==========================================
def fetch_ticker_price(symbol: str) -> Optional[float]:
    try:
        url = f"https://api.binance.com/api/v3/ticker/price?symbol={symbol}"
        resp = requests.get(url, timeout=8)
        if resp.ok:
            return float(resp.json()["price"])
    except Exception:
        pass
    return None


def compute_adx_signal(symbol: str) -> Optional[Dict[str, Any]]:
    """
    دریافت کندل‌های 1h برای محاسبه ساده ADX و جهت روند.
    در صورت عدم دسترسی به API، None برمی‌گرداند.
    """
    try:
        url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=1h&limit=40"
        resp = requests.get(url, timeout=10)
        if not resp.ok:
            return None
        klines = resp.json()
        if len(klines) < 20:
            return None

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
            pdm = up if (up > down and up > 0) else 0.0
            mdm = down if (down > up and down > 0) else 0.0
            trs.append(tr)
            plus_dm.append(pdm)
            minus_dm.append(mdm)

        period = 14
        atr = sum(trs[-period:]) / period
        if atr == 0:
            return None
        plus_di = 100.0 * (sum(plus_dm[-period:]) / period) / atr
        minus_di = 100.0 * (sum(minus_dm[-period:]) / period) / atr
        denom = plus_di + minus_di
        adx = 100.0 * abs(plus_di - minus_di) / denom if denom > 0 else 0.0

        if adx < ADX_THRESHOLD:
            return None

        side = "LONG" if plus_di > minus_di else "SHORT"
        entry = closes[-1]
        if side == "LONG":
            tp1, tp2, tp3 = entry * 1.01, entry * 1.02, entry * 1.035
            sl = entry * 0.985
        else:
            tp1, tp2, tp3 = entry * 0.99, entry * 0.98, entry * 0.965
            sl = entry * 1.015

        return {
            "symbol": symbol,
            "side": side,
            "adx": round(adx, 2),
            "entry": entry,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "sl": sl,
            "opened_at": utc_now_str(),
        }
    except Exception:
        return None


def evaluate_positions_and_scan() -> None:
    global LAST_SCAN_AT, LAST_ERROR
    try:
        with STATE_LOCK:
            positions_copy = list(ACTIVE_POSITIONS)

        # 1. بررسی پوزیشن‌های باز
        for pos in positions_copy:
            price = fetch_ticker_price(pos["symbol"])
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
                    global PAPER_BALANCE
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
                    save_database()

        # 2. اسکن برای ورود جدید
        with STATE_LOCK:
            can_open = len(ACTIVE_POSITIONS) < MAX_OPEN_POSITIONS and PAPER_BALANCE >= 10.0
            existing_symbols = {p["symbol"] for p in ACTIVE_POSITIONS}
            margin_to_use = round(PAPER_BALANCE * 0.25, 2)

        if can_open:
            for symbol in SYMBOLS:
                if symbol in existing_symbols:
                    continue
                signal = compute_adx_signal(symbol)
                if signal:
                    signal["margin"] = margin_to_use
                    signal["tp1_hit"] = False
                    signal["tp2_hit"] = False
                    signal["tp3_hit"] = False
                    with STATE_LOCK:
                        if len(ACTIVE_POSITIONS) < MAX_OPEN_POSITIONS:
                            ACTIVE_POSITIONS.append(signal)
                            save_database()
                    break

        LAST_SCAN_AT = utc_now_str()
        LAST_ERROR = None
    except Exception as exc:
        LAST_ERROR = str(exc)
        logger.error("خطا در حلقه اسکن: %s", exc)


def background_scanner_loop() -> None:
    while True:
        evaluate_positions_and_scan()
        time.sleep(SCAN_INTERVAL_SEC)


# ==========================================
# پردازش آپدیت‌های بله (بدون نیاز به /start)
# ==========================================
def handle_bale_update(update: Dict[str, Any]) -> None:
    global ADMIN_CHAT_ID

    if "callback_query" in update:
        cq = update["callback_query"]
        cq_id = cq.get("id", "")
        data = cq.get("data", "")
        msg = cq.get("message", {})
        chat_id = msg.get("chat", {}).get("id")
        if not chat_id:
            return

        with STATE_LOCK:
            ADMIN_CHAT_ID = chat_id
            save_database()

        if data == "cmd_report":
            answer_callback_query(cq_id, "در حال ارسال گزارش...")
            send_bale_message(chat_id, build_report_text())
        elif data == "cmd_positions":
            answer_callback_query(cq_id)
            send_bale_message(chat_id, build_positions_text())
        elif data == "cmd_winrate":
            with STATE_LOCK:
                total = len(TRADE_HISTORY)
                wins = sum(1 for t in TRADE_HISTORY if float(t.get("pnl", 0.0)) > 0)
                wr = (wins / total * 100.0) if total > 0 else 0.0
            answer_callback_query(cq_id)
            send_bale_message(chat_id, f"📈 وین‌ریت فعلی: {wr:.1f}% ({wins}/{total})")
        elif data == "cmd_refresh":
            evaluate_positions_and_scan()
            answer_callback_query(cq_id, "بروز شد")
            send_bale_message(chat_id, build_report_text())
        elif data == "cmd_reset":
            reset_all_data(preserve_admin=True)
            answer_callback_query(cq_id, "آمار صفر شد")
            send_bale_message(
                chat_id,
                f"♻️ تمام آمار و پوزیشن‌ها صفر و ریست شدند.\n💳 موجودی جدید: {INITIAL_BALANCE:.2f} $",
            )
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
            save_database()

    cmd = text.lower()
    if cmd in ("/start", "شروع", "منو"):
        send_bale_message(chat_id, build_report_text())
    elif cmd in ("/report", "/stats", "گزارش", "آمار"):
        send_bale_message(chat_id, build_report_text())
    elif cmd in ("/positions", "پوزیشن", "پوزیشن‌ها"):
        send_bale_message(chat_id, build_positions_text())
    elif cmd in ("/reset", "ریست", "صفر"):
        reset_all_data(preserve_admin=True)
        send_bale_message(
            chat_id,
            f"♻️ تمام آمار و پوزیشن‌ها صفر و ریست شدند.\n💳 موجودی جدید: {INITIAL_BALANCE:.2f} $",
        )
    else:
        send_bale_message(chat_id, "از کلیدهای شیشه‌ای زیر استفاده کنید:")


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
        "last_scan_at": LAST_SCAN_AT,
        "last_error": LAST_ERROR,
    })


@app.post("/webhook")
def webhook():
    update = request.get_json(silent=True) or {}
    handle_bale_update(update)
    return jsonify({"ok": True})


@app.post("/admin/reset")
def admin_reset():
    reset_all_data(preserve_admin=True)
    if ADMIN_CHAT_ID:
        send_bale_message(
            ADMIN_CHAT_ID,
            f"♻️ ریست کامل از طریق API انجام شد.\n💳 موجودی جدید: {INITIAL_BALANCE:.2f} $",
        )
    return jsonify({"ok": True, "balance": PAPER_BALANCE})


# راه‌اندازی اولیه
load_database()
PUBLIC_RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
if PUBLIC_RENDER_URL:
    set_bale_webhook(PUBLIC_RENDER_URL)

SCANNER_THREAD = threading.Thread(target=background_scanner_loop, daemon=True)
SCANNER_THREAD.start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
