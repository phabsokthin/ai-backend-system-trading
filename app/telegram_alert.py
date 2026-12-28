import html
import json
import logging
import os
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("telegram-alert")


def _format_price(val: Any) -> str:
    try:
        return f"${float(val):,.3f}" if float(val) < 10000 else f"${float(val):,.2f}"
    except (TypeError, ValueError):
        return str(val)


def send_telegram_alert(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Send a clean HTML-formatted XAU/USD or BTC/USD signal card to Telegram.
    Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from python-gold-trading/.env.
    Safe no-op when unconfigured.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        logger.warning(
            "[TELEGRAM] Skipped %s alert — TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing in python-gold-trading/.env",
            payload.get("symbol", "XAU/USD"),
        )
        return {"sent": False, "reason": "Telegram not configured in backend env"}

    validation = payload.get("signal_validation") or {}
    ai = payload.get("ai_analysis") or {}
    setup = payload.get("setup") or {}
    active = payload.get("active_position") or {}

    symbol = str(payload.get("symbol") or "XAU/USD")
    signal = str(validation.get("validated_signal") or payload.get("signal", "WAIT")).upper()
    price = payload.get("price") or payload.get("current_price") or active.get("entry_price")
    sl = payload.get("stop_loss") or payload.get("sl") or setup.get("sl") or active.get("sl")
    tp = payload.get("take_profit") or payload.get("tp") or setup.get("tp") or active.get("tp")
    tp1 = setup.get("tp1") or active.get("tp1")
    tp2 = setup.get("tp2") or active.get("tp2") or tp
    tp3 = setup.get("tp3") or active.get("tp3")
    rr = validation.get("risk_reward_ratio") or setup.get("risk_reward_ratio")

    conf_score = validation.get("confidence_score")
    conf_label = validation.get("confidence_label") or "LOW"
    ai_summary = str((ai.get("commentary") or {}).get("summary") or ai.get("reasoning") or "").strip()
    model = str(ai.get("model") or "qwen3.5:4b")

    entry_tf = str(payload.get("entry_timeframe") or payload.get("timeframe") or active.get("timeframe") or "5min")
    analysis_tf = str(payload.get("analysis_timeframe") or "")
    tf_label = f"{entry_tf} (HTF: {analysis_tf})" if analysis_tf else entry_tf

    raw_ts = (
        payload.get("timestamp_utc")
        or payload.get("created_at")
        or active.get("entry_time")
        or datetime.now(timezone.utc).isoformat()
    )
    tz_name = os.getenv("FOREX_FACTORY_TIMEZONE", "Asia/Phnom_Penh").strip() or "UTC"
    try:
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        created_at = dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        created_at = str(raw_ts)

    if signal == "BUY":
        badge = "🟢 <b>BUY SIGNAL</b>"
    elif signal == "SELL":
        badge = "🔴 <b>SELL SIGNAL</b>"
    else:
        badge = "🟡 <b>WAIT</b>"

    asset_icon = "₿" if "BTC" in symbol.upper() else "🥇"

    lines = [
        f"{asset_icon} <b>{html.escape(symbol)}</b>  •  {badge}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"⏱ <b>Timeframe:</b> <code>{html.escape(tf_label)}</code>",
        f"📍 <b>Entry Price:</b> <code>{html.escape(_format_price(price))}</code>",
    ]

    if sl is not None:
        lines.append(f"🛑 <b>Stop Loss:</b> <code>{html.escape(_format_price(sl))}</code>")
    if tp1 is not None or tp2 is not None or tp3 is not None:
        tp_parts = []
        if tp1 is not None:
            tp_parts.append(f"TP1 <code>{html.escape(_format_price(tp1))}</code>")
        if tp2 is not None:
            tp_parts.append(f"TP2 <code>{html.escape(_format_price(tp2))}</code>")
        if tp3 is not None:
            tp_parts.append(f"TP3 <code>{html.escape(_format_price(tp3))}</code>")
        lines.append("🎯 <b>Targets:</b> " + " · ".join(tp_parts))
    elif tp is not None:
        lines.append(f"🎯 <b>Take Profit:</b> <code>{html.escape(_format_price(tp))}</code>")

    meta_parts = []
    if conf_score is not None:
        meta_parts.append(f"<b>{conf_score}%</b> ({html.escape(str(conf_label))})")
    if rr is not None:
        meta_parts.append(f"R:R <code>1:{rr}</code>")
    if meta_parts:
        lines.append("📊 <b>Confidence:</b> " + "  •  ".join(meta_parts))

    lines.append(f"🕒 <b>Created At:</b> <code>{html.escape(created_at)}</code>")

    if ai_summary:
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"🤖 <b>AI ({html.escape(model)}):</b>")
        lines.append(f"<i>{html.escape(ai_summary[:320])}</i>")

    text = "\n".join(lines)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")

    try:
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {"sent": bool(data.get("ok")), "message_id": (data.get("result") or {}).get("message_id")}
    except Exception as exc:
        logger.warning("Telegram alert delivery failed: %s", exc)
        return {"sent": False, "reason": str(exc)}
