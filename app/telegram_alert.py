import json
import logging
import os
import urllib.request
from typing import Any, Dict

logger = logging.getLogger("telegram-alert")


def send_telegram_alert(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Send a concise validated XAU/USD signal alert to Telegram if configured.
    Reads TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from environment.
    Safe no-op when unconfigured.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip() # os.getenv is used to get the environment variables next js
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip() # getenv is used to get the environment variables next js

    if not token or not chat_id:
        return {"sent": False, "reason": "Telegram not configured in backend env"}

    validation = payload.get("signal_validation") or {}
    ai = payload.get("ai_analysis") or {}
    signal = validation.get("validated_signal") or payload.get("signal", "WAIT")
    price = payload.get("price") or payload.get("current_price")
    sl = payload.get("stop_loss") or payload.get("sl")
    tp = payload.get("take_profit") or payload.get("tp")
    conf_score = validation.get("confidence_score")
    conf_label = validation.get("confidence_label")
    ai_summary = (ai.get("commentary") or {}).get("summary") or ai.get("reasoning") or ""
    model = ai.get("model") or "qwen3.5:4b"

    lines = [
        f"XAU/USD Signal: {signal}",
        f"Price: {price}",
    ]
    if sl is not None and tp is not None:
        lines.append(f"SL: {sl} | TP: {tp}")
    if conf_score is not None:
        lines.append(f"Confidence: {conf_score}% ({conf_label})")
    if ai_summary:
        lines.append(f"AI ({model}): {ai_summary[:280]}")

    text = "\n".join(lines)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")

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
