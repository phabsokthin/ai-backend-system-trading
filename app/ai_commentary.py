import os
import json
import logging
from typing import Optional
import urllib.request
import urllib.error
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("ai-commentary")

SYSTEM_PROMPT = (
    "You are an expert cautious gold (XAU/USD) market-analysis assistant. "
    "Analyze the supplied gold technical indicators (EMA 9/21/50/200, RSI 14, MACD, ATR 14), "
    "Support & Resistance levels, multi-timeframe trend alignment, economic news calendar, "
    "and previous news comparison data. "
    "Do not invent live prices, news, or economic data. "
    "Do not claim guaranteed profitability. "
    "In news_impact_view, analyze how upcoming news affects trading risk. "
    "In previous_news_view, assess how today's forecasts or actual numbers contrast against previous historical releases "
    "(e.g., whether economic momentum is accelerating or cooling, and what the resulting sentiment is for Gold). "
    "Also recommend safe dynamic risk parameters in risk_suggestion based on ATR, volatility, Support/Resistance distance, and news risk. "
    "Return ONLY valid JSON (keep each text field concise, 1-2 sentences) with these fields: "
    "trend (bullish, bearish, or neutral), "
    "ai_confidence (integer from 0 to 100), "
    "support_resistance_view (string explaining key price barriers), "
    "ema_macd_view (string explaining EMA 50/200 structure and MACD momentum), "
    "news_impact_view (string analyzing how upcoming news affects trading risk), "
    "previous_news_view (string analyzing comparison with previous news and historical trends), "
    "risk_suggestion (object with: risk_mode [conservative|balanced|aggressive], atr_stop_multiplier [1.0-3.0], risk_reward_ratio [1.2-3.0], min_sl_risk [2.0-10.0], max_sl_risk [5.0-20.0], risk_reasoning [short string]), "
    "risk_notes (array of short strings), "
    "summary (string), "
    "suggested_view (BUY, SELL, or WAIT). "
    "This is commentary only, not an executable order. "
    "If evidence is insufficient or high-impact news is imminent, use WAIT."
)


def _normalize_commentary(result: dict, model: str, provider: str) -> dict:
    """Sanitize and normalize untrusted AI JSON output."""
    if not isinstance(result, dict):
        result = {}

    suggested_view = str(result.get("suggested_view", "WAIT")).upper()
    if suggested_view not in {"BUY", "SELL", "WAIT"}:
        suggested_view = "WAIT"
    result["suggested_view"] = suggested_view

    trend = str(result.get("trend", "neutral")).lower()
    if trend not in {"bullish", "bearish", "neutral"}:
        trend = "neutral"
    result["trend"] = trend

    raw_conf = result.get("ai_confidence", 50)
    try:
        conf = int(round(float(raw_conf)))
    except (TypeError, ValueError):
        conf = 50
    result["ai_confidence"] = max(0, min(100, conf))

    if not isinstance(result.get("risk_notes"), list):
        result["risk_notes"] = []
    else:
        result["risk_notes"] = [str(n) for n in result["risk_notes"][:6]]

    for field, fallback in [
        ("summary", "No summary supplied"),
        ("support_resistance_view", ""),
        ("ema_macd_view", ""),
        ("news_impact_view", ""),
        ("previous_news_view", ""),
    ]:
        if not isinstance(result.get(field), str):
            result[field] = fallback

    # Sanitize and clamp AI risk_suggestion within safe guardrails
    def _clamp_float(val, low, high, default):
        try:
            num = float(val)
        except (TypeError, ValueError):
            num = default
        return round(max(low, min(high, num)), 2)

    raw_risk = result.get("risk_suggestion") if isinstance(result.get("risk_suggestion"), dict) else {}
    risk_mode = str(raw_risk.get("risk_mode", "balanced")).lower()
    if risk_mode not in {"conservative", "balanced", "aggressive"}:
        risk_mode = "balanced"

    min_sl = _clamp_float(raw_risk.get("min_sl_risk"), 2.0, 10.0, float(os.getenv("MIN_SL_RISK", "5.0")))
    max_sl = _clamp_float(raw_risk.get("max_sl_risk"), 5.0, 20.0, float(os.getenv("MAX_SL_RISK", "10.0")))
    if min_sl > max_sl:
        min_sl, max_sl = max_sl, min_sl

    risk_suggestion = {
        "risk_mode": risk_mode,
        "atr_stop_multiplier": _clamp_float(raw_risk.get("atr_stop_multiplier"), 1.0, 3.0, float(os.getenv("ATR_STOP_MULTIPLIER", "1.5"))),
        "risk_reward_ratio": _clamp_float(raw_risk.get("risk_reward_ratio"), 1.2, 3.0, float(os.getenv("RISK_REWARD_RATIO", "1.5"))),
        "min_sl_risk": min_sl,
        "max_sl_risk": max_sl,
        "risk_reasoning": str(raw_risk.get("risk_reasoning") or "Auto-calibrated from ATR, S/R, and news risk"),
    }
    result["risk_suggestion"] = risk_suggestion

    return {
        "enabled": True,
        "status": "ok",
        "provider": provider,
        "model": model,
        "ai_bias": suggested_view,
        "ai_confidence": result["ai_confidence"],
        "risk_suggestion": risk_suggestion,
        "reasoning": result["summary"],
        "commentary": result,
    }


def _extract_json(content: str) -> dict:
    """Parse JSON response, handling optional markdown fences or surrounding text."""
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _call_ollama(base_url: str, model: str, prompt_data: dict, timeout: float = 45.0) -> dict:
    """Call local Ollama /api/chat endpoint with stream=false and JSON formatting."""
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/api/chat"):
        endpoint = endpoint.removesuffix("/v1") + "/api/chat"

    logger.info("[AI] Calling Ollama %s (%s)...", model, endpoint)

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(prompt_data, default=str)},
        ],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {
            "temperature": 0.1,
            "num_predict": 1500,
        },
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_body = resp.read().decode("utf-8")

    data = json.loads(raw_body)
    content = (data.get("message") or {}).get("content", "")
    if not content:
        raise ValueError("Ollama returned an empty response")

    parsed = _extract_json(content)
    normalized = _normalize_commentary(parsed, model=model, provider="ollama")
    risk = normalized.get("risk_suggestion") or {}
    logger.info(
        "[AI] Ollama %s OK | bias=%s | confidence=%s%% | trend=%s | risk=%s (ATR x%s, RR 1:%s, SL %s-%s)",
        model,
        normalized.get("ai_bias"),
        normalized.get("ai_confidence"),
        (normalized.get("commentary") or {}).get("trend"),
        risk.get("risk_mode"),
        risk.get("atr_stop_multiplier"),
        risk.get("risk_reward_ratio"),
        risk.get("min_sl_risk"),
        risk.get("max_sl_risk"),
    )
    return normalized


def _call_openai_compatible(base_url: str, api_key: str, model: str, prompt_data: dict, timeout: float = 20.0) -> dict:
    """Call an OpenAI-compatible chat completions endpoint."""
    from openai import OpenAI

    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
        max_retries=1,
    )

    response = client.chat.completions.create(
        model=model,
        temperature=0.1,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(prompt_data, default=str)},
        ],
        response_format={"type": "json_object"},
    )

    content = response.choices[0].message.content
    if not content:
        raise ValueError("AI returned an empty response")

    parsed = _extract_json(content)
    return _normalize_commentary(parsed, model=model, provider="openai")


def _build_compact_prompt_data(market_analysis: dict, news_analysis: Optional[dict] = None) -> dict:
    """Trim redundant fields so local 4B models respond accurately and quickly."""
    sr = market_analysis.get("support_resistance") or {}
    news_summary = None
    if isinstance(news_analysis, dict):
        news_summary = {
            "status": news_analysis.get("status"),
            "has_news_today": news_analysis.get("has_news_today"),
            "todays_events_count": news_analysis.get("todays_events_count"),
            "market_news_note": news_analysis.get("market_news_note"),
            "active_blocking_event": news_analysis.get("active_blocking_event"),
            "next_event": news_analysis.get("next_event"),
            "todays_events": (news_analysis.get("todays_events") or [])[:5],
            "upcoming_events": (news_analysis.get("upcoming_events") or [])[:5],
            "recent_past_events": (news_analysis.get("recent_past_events") or [])[:5],
            "previous_news_comparison": news_analysis.get("previous_news_comparison"),
        }

    return {
        "symbol": market_analysis.get("symbol", "XAU/USD"),
        "price": market_analysis.get("price"),
        "entry_timeframe": market_analysis.get("entry_timeframe"),
        "analysis_timeframe": market_analysis.get("analysis_timeframe"),
        "technical_signal": market_analysis.get("signal"),
        "technical_reason": market_analysis.get("reason"),
        "technical_indicators": market_analysis.get("technical_indicators"),
        "support_resistance": {
            "pivot_point": sr.get("pivot_point"),
            "nearest_support": sr.get("nearest_support"),
            "nearest_resistance": sr.get("nearest_resistance"),
            "distance_to_support": sr.get("distance_to_support"),
            "distance_to_resistance": sr.get("distance_to_resistance"),
            "zone": sr.get("zone"),
            "swing_levels": sr.get("swing_levels"),
        },
        "timeframe_analysis": market_analysis.get("timeframe_analysis"),
        "news_analysis": news_summary,
    }


def get_ai_commentary(market_analysis: dict, news_analysis: Optional[dict] = None) -> dict:
    if os.getenv("AI_ENABLED", "false").lower() != "true":
        return {
            "enabled": False,
            "status": "disabled",
            "commentary": None,
        }

    provider = os.getenv("AI_PROVIDER", "ollama").strip().lower()
    base_url = os.getenv(
        "AI_BASE_URL",
        "http://localhost:11434" if provider == "ollama" else "https://api.openai.com/v1",
    )
    model = os.getenv(
        "AI_MODEL",
        "qwen3.5:4b" if provider == "ollama" else "gpt-4.1-mini",
    )
    timeout = float(os.getenv("AI_TIMEOUT_SECONDS", "120"))
    prompt_data = _build_compact_prompt_data(market_analysis, news_analysis)

    # Auto-detect Ollama when base_url targets port 11434 or /api/chat
    is_ollama = provider == "ollama" or "11434" in base_url or "/api/chat" in base_url

    try:
        if is_ollama:
            return _call_ollama(base_url=base_url, model=model, prompt_data=prompt_data, timeout=timeout)

        api_key = os.getenv("AI_API_KEY")
        if not api_key:
            return {
                "enabled": True,
                "status": "unavailable",
                "provider": provider,
                "model": model,
                "commentary": None,
                "reason": "AI_API_KEY is missing",
            }
        return _call_openai_compatible(base_url=base_url, api_key=api_key, model=model, prompt_data=prompt_data, timeout=timeout)

    except urllib.error.URLError as exc:
        logger.warning("Ollama AI unreachable at %s (model=%s): %s", base_url, model, exc)
        return {
            "enabled": True,
            "status": "unavailable",
            "provider": "ollama" if is_ollama else provider,
            "model": model,
            "commentary": None,
            "reason": f"Ollama local server unreachable at {base_url}; ensure Ollama is running with {model}",
        }
    except TimeoutError as exc:
        logger.warning("Ollama AI timed out after %ss (model=%s): %s", timeout, model, exc)
        return {
            "enabled": True,
            "status": "unavailable",
            "provider": "ollama" if is_ollama else provider,
            "model": model,
            "commentary": None,
            "reason": f"Ollama request timed out after {int(timeout)}s (model={model})",
        }
    except Exception as exc:
        logger.warning("AI commentary failed (provider=%s, model=%s): %s", provider, model, exc)
        return {
            "enabled": True,
            "status": "unavailable",
            "provider": "ollama" if is_ollama else provider,
            "model": model,
            "commentary": None,
            "reason": f"AI provider request failed ({type(exc).__name__}): check server logs and configuration",
        }
