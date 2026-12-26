import os
from typing import Optional, Dict, Any


def _get_env_float(name: str, default: float) -> float:
    """Parse a positive/valid float environment variable with a safe fallback."""
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def get_sl_risk_bounds(
    min_sl_risk: Optional[float] = None,
    max_sl_risk: Optional[float] = None,
) -> tuple[float, float]:
    """Return validated (min_sl_risk, max_sl_risk) bounds for setup Stop Loss distance."""
    min_risk = _get_env_float("MIN_SL_RISK", 5.0) if min_sl_risk is None else float(min_sl_risk)
    max_risk = _get_env_float("MAX_SL_RISK", 10.0) if max_sl_risk is None else float(max_sl_risk)

    min_risk = max(min_risk, 0.5)
    max_risk = max(max_risk, 0.5)
    if min_risk > max_risk:
        min_risk, max_risk = max_risk, min_risk
    return min_risk, max_risk


def resolve_risk_params(ai_analysis: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Resolve effective risk parameters.
    Uses Ollama AI's clamped risk_suggestion when AI_AUTO_RISK=true and AI status is ok;
    otherwise falls back to .env defaults.
    """
    defaults = {
        "source": "env_default",
        "risk_mode": "balanced",
        "atr_multiplier": _get_env_float("ATR_STOP_MULTIPLIER", 1.5),
        "risk_reward": _get_env_float("RISK_REWARD_RATIO", 1.5),
        "min_sl_risk": _get_env_float("MIN_SL_RISK", 5.0),
        "max_sl_risk": _get_env_float("MAX_SL_RISK", 10.0),
        "risk_reasoning": "Using .env default risk configuration",
    }

    if os.getenv("AI_AUTO_RISK", "true").lower() != "true":
        return defaults

    if not isinstance(ai_analysis, dict) or ai_analysis.get("status") != "ok":
        return defaults

    suggestion = ai_analysis.get("risk_suggestion") or (ai_analysis.get("commentary") or {}).get("risk_suggestion")
    if not isinstance(suggestion, dict):
        return defaults

    min_sl, max_sl = get_sl_risk_bounds(
        suggestion.get("min_sl_risk"),
        suggestion.get("max_sl_risk"),
    )
    atr_mult = max(1.0, min(3.0, float(suggestion.get("atr_stop_multiplier", defaults["atr_multiplier"]))))
    rr_ratio = max(1.2, min(3.0, float(suggestion.get("risk_reward_ratio", defaults["risk_reward"]))))

    return {
        "source": f"ollama:{ai_analysis.get('model', 'qwen3.5:4b')}",
        "risk_mode": suggestion.get("risk_mode", "balanced"),
        "atr_multiplier": round(atr_mult, 2),
        "risk_reward": round(rr_ratio, 2),
        "min_sl_risk": round(min_sl, 2),
        "max_sl_risk": round(max_sl, 2),
        "risk_reasoning": suggestion.get("risk_reasoning", "Auto-calibrated by Ollama AI"),
    }


def calculate_risk_levels(
    signal: Optional[str],
    price: Optional[float],
    atr: Optional[float],
    risk_reward: Optional[float] = None,
    atr_multiplier: Optional[float] = None,
    support_resistance: Optional[Dict[str, Any]] = None,
    min_sl_risk: Optional[float] = None,
    max_sl_risk: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Calculate Stop Loss (SL) and Take Profit (TP1, TP2, TP3) levels
    based on ATR, Support & Resistance levels, and clamped SL risk bounds (default 5.0 to 10.0).
    """
    if not signal or signal not in ("BUY", "SELL"):
        return None

    if price is None or atr is None or atr <= 0:
        return None

    if risk_reward is None:
        risk_reward = _get_env_float("RISK_REWARD_RATIO", 1.5)

    if atr_multiplier is None:
        atr_multiplier = _get_env_float("ATR_STOP_MULTIPLIER", 1.5)

    min_risk, max_risk = get_sl_risk_bounds(min_sl_risk, max_sl_risk)

    entry_price = round(float(price), 3)
    distance = atr * atr_multiplier

    nearest_sup = None
    nearest_res = None
    if support_resistance:
        nearest_sup = support_resistance.get("nearest_support")
        nearest_res = support_resistance.get("nearest_resistance")

    if signal == "BUY":
        # Stop loss below nearest support or ATR buffer, clamped to [min_risk, max_risk]
        if nearest_sup and nearest_sup < entry_price:
            raw_sl = min(entry_price - distance, nearest_sup - (atr * 0.2))
        else:
            raw_sl = entry_price - distance

        raw_risk = entry_price - raw_sl
        actual_risk = round(min(max(raw_risk, min_risk), max_risk), 3)
        stop_loss = round(entry_price - actual_risk, 3)

        # High-probability progression: TP1 (1.0R) < TP2 (1.5R) < TP3 (2.5R+)
        tp1 = entry_price + (actual_risk * 1.0)
        tp2 = max(tp1 + (actual_risk * 0.5), entry_price + (actual_risk * risk_reward))
        tp3_target = max(nearest_res, entry_price + (actual_risk * 2.5)) if nearest_res else (entry_price + (actual_risk * 2.5))
        tp3 = max(tp2 + (actual_risk * 0.5), tp3_target)
        take_profit = tp2

    elif signal == "SELL":
        # Stop loss above nearest resistance or ATR buffer, clamped to [min_risk, max_risk]
        if nearest_res and nearest_res > entry_price:
            raw_sl = max(entry_price + distance, nearest_res + (atr * 0.2))
        else:
            raw_sl = entry_price + distance

        raw_risk = raw_sl - entry_price
        actual_risk = round(min(max(raw_risk, min_risk), max_risk), 3)
        stop_loss = round(entry_price + actual_risk, 3)

        # High-probability progression: TP1 (1.0R) > TP2 (1.5R) > TP3 (2.5R+)
        tp1 = entry_price - (actual_risk * 1.0)
        tp2 = min(tp1 - (actual_risk * 0.5), entry_price - (actual_risk * risk_reward))
        tp3_target = min(nearest_sup, entry_price - (actual_risk * 2.5)) if nearest_sup else (entry_price - (actual_risk * 2.5))
        tp3 = min(tp2 - (actual_risk * 0.5), tp3_target)
        take_profit = tp2

    else:
        return None

    return {
        "signal": signal,
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "take_profit": round(take_profit, 3),
        "sl": stop_loss,
        "tp": round(take_profit, 3),
        "tp1": round(tp1, 3),
        "tp2": round(tp2, 3),
        "tp3": round(tp3, 3),
        "distance": round(distance, 3),
        "raw_sl_distance": round(raw_risk, 3),
        "sl_distance": round(abs(entry_price - stop_loss), 3),
        "tp_distance": round(abs(take_profit - entry_price), 3),
        "min_sl_risk": min_risk,
        "max_sl_risk": max_risk,
        "risk_reward_ratio": risk_reward,
        "atr_multiplier": atr_multiplier,
        "method": "ATR and Support/Resistance hybrid levels (clamped 5-10 risk)",
    }
