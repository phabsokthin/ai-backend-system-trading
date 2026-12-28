from typing import Any, Dict, List, Optional

from app.risk import get_sl_risk_bounds


def validate_signal(
    raw_signal: str,
    final_signal: str,
    price: Optional[float],
    risk_levels: Optional[Dict[str, Any]],
    news_filter: Optional[Dict[str, Any]],
    ai_analysis: Optional[Dict[str, Any]] = None,
    technical_indicators: Optional[Dict[str, Any]] = None,
    market_closed: bool = False,
    duplicate_prevented: bool = False,
    base_confidence: str = "LOW",
    min_sl_risk: Optional[float] = None,
    max_sl_risk: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Signal Validation layer:
    - Confidence calibration (technical base + EMA50/200 + MACD + Ollama AI agreement)
    - SL / TP directional & risk-bound validation
    - Risk checks (news filter, market hours, duplicate position guard)
    """
    risk_checks: List[Dict[str, Any]] = []
    warnings: List[str] = []

    norm_raw = (raw_signal or "WAIT").upper()
    norm_final = (final_signal or "WAIT").upper()
    eff_min = min_sl_risk if min_sl_risk is not None else (risk_levels or {}).get("min_sl_risk")
    eff_max = max_sl_risk if max_sl_risk is not None else (risk_levels or {}).get("max_sl_risk")
    min_risk, max_risk = get_sl_risk_bounds(eff_min, eff_max)

    # 1. Base technical confidence score (0-100)
    base_map = {"HIGH": 72, "MEDIUM": 55, "LOW": 35}
    score = base_map.get((base_confidence or "LOW").upper(), 40)

    # Check EMA 50/200 and MACD alignment as calibration factors
    if technical_indicators and price is not None and norm_raw in ("BUY", "SELL"):
        ema50 = technical_indicators.get("ema50")
        ema200 = technical_indicators.get("ema200")
        macd_info = technical_indicators.get("macd") or {}
        macd_hist = macd_info.get("hist")

        if ema50 is not None and ema200 is not None:
            if norm_raw == "BUY" and ema50 >= ema200 and price >= ema50:
                score += 8
                risk_checks.append({"check": "ema_structure", "passed": True, "detail": "EMA50 >= EMA200 bullish structure"})
            elif norm_raw == "SELL" and ema50 <= ema200 and price <= ema50:
                score += 8
                risk_checks.append({"check": "ema_structure", "passed": True, "detail": "EMA50 <= EMA200 bearish structure"})
            else:
                score -= 5
                risk_checks.append({"check": "ema_structure", "passed": False, "detail": "EMA50/200 structure mixed vs signal"})
                warnings.append("EMA 50/200 structure does not fully confirm signal direction")

        if macd_hist is not None:
            if (norm_raw == "BUY" and macd_hist > 0) or (norm_raw == "SELL" and macd_hist < 0):
                score += 7
                risk_checks.append({"check": "macd_momentum", "passed": True, "detail": f"MACD histogram confirms ({macd_hist})"})
            else:
                score -= 6
                risk_checks.append({"check": "macd_momentum", "passed": False, "detail": f"MACD histogram diverges ({macd_hist})"})
                warnings.append("MACD momentum diverges from technical signal")

    # 2. Ollama Local AI agreement & calibration
    ai_status = (ai_analysis or {}).get("status", "disabled")
    ai_bias = ((ai_analysis or {}).get("ai_bias") or ((ai_analysis or {}).get("commentary") or {}).get("suggested_view") or "WAIT").upper()
    ai_conf = (ai_analysis or {}).get("ai_confidence")
    model_agreement: Optional[bool] = None

    if ai_status == "ok":
        if norm_raw in ("BUY", "SELL"):
            model_agreement = ai_bias == norm_raw
            if model_agreement:
                score += 10
                risk_checks.append({"check": "ai_agreement", "passed": True, "detail": f"Ollama AI agrees ({ai_bias})"})
            elif ai_bias == "WAIT":
                score -= 5
                risk_checks.append({"check": "ai_agreement", "passed": False, "detail": "Ollama AI suggests WAIT"})
                warnings.append("Ollama AI is cautious and suggests WAIT")
            else:
                score -= 15
                risk_checks.append({"check": "ai_agreement", "passed": False, "detail": f"Ollama AI disagrees ({ai_bias} vs {norm_raw})"})
                warnings.append(f"Ollama AI disagrees with technical signal ({ai_bias} vs {norm_raw})")
        else:
            model_agreement = ai_bias == "WAIT"
            risk_checks.append({"check": "ai_agreement", "passed": model_agreement, "detail": f"Technical WAIT, Ollama AI {ai_bias}"})

        if isinstance(ai_conf, (int, float)):
            score = int(round((score * 0.7) + (max(0.0, min(100.0, float(ai_conf))) * 0.3)))
    else:
        risk_checks.append({"check": "ai_agreement", "passed": True, "detail": f"Ollama AI status: {ai_status}"})

    score = max(0, min(100, int(round(score))))
    if score >= 75:
        confidence_label = "HIGH"
    elif score >= 55:
        confidence_label = "MEDIUM"
    else:
        confidence_label = "LOW"

    # 3. SL / TP validation
    sl_valid = False
    tp_valid = False
    sl = None
    tp = None
    rr_ratio = None

    if norm_raw in ("BUY", "SELL") and risk_levels and price is not None:
        sl = risk_levels.get("sl") or risk_levels.get("stop_loss")
        tp = risk_levels.get("tp") or risk_levels.get("take_profit")
        rr_ratio = risk_levels.get("risk_reward_ratio")

        if sl is not None:
            sl_dist = abs(float(price) - float(sl))
            directional_ok = (norm_raw == "BUY" and float(sl) < float(price)) or (norm_raw == "SELL" and float(sl) > float(price))
            bounds_ok = (min_risk - 0.05) <= sl_dist <= (max_risk + 0.05)
            sl_valid = directional_ok and bounds_ok
            risk_checks.append({
                "check": "stop_loss",
                "passed": sl_valid,
                "detail": f"SL={sl} (risk {round(sl_dist, 2)} pts, bounds {min_risk}-{max_risk})",
            })
            if not sl_valid:
                warnings.append("Stop Loss failed directional or risk-bound validation")

        if tp is not None:
            directional_ok = (norm_raw == "BUY" and float(tp) > float(price)) or (norm_raw == "SELL" and float(tp) < float(price))
            tp_dist = abs(float(tp) - float(price))
            tp_valid = directional_ok and tp_dist > 0
            risk_checks.append({
                "check": "take_profit",
                "passed": tp_valid,
                "detail": f"TP={tp} (reward {round(tp_dist, 2)} pts, R:R {rr_ratio})",
            })
            if not tp_valid:
                warnings.append("Take Profit failed directional validation")

    # 4. Execution risk checks (news, market hours, duplicate guard)
    news_allowed = bool((news_filter or {}).get("allowed", True))
    risk_checks.append({
        "check": "news_filter",
        "passed": news_allowed,
        "detail": (news_filter or {}).get("reason", "No high-impact news blocking"),
    })
    if not news_allowed:
        warnings.append("High-impact economic news window is active")

    market_open = not market_closed
    risk_checks.append({
        "check": "market_hours",
        "passed": market_open,
        "detail": "Market open" if market_open else "Market closed",
    })

    no_duplicate = not duplicate_prevented
    risk_checks.append({
        "check": "duplicate_guard",
        "passed": no_duplicate,
        "detail": "No duplicate active position" if no_duplicate else "Active position already open (HOLD)",
    })

    validated_signal = norm_final
    approved = (
        norm_final in ("BUY", "SELL")
        and news_allowed
        and market_open
        and no_duplicate
        and sl_valid
        and tp_valid
    )

    if norm_final in ("BUY", "SELL") and not approved:
        validated_signal = "WAIT"

    return {
        "approved": approved,
        "raw_signal": norm_raw,
        "validated_signal": validated_signal,
        "confidence_score": score,
        "confidence_label": confidence_label,
        "model_agreement": model_agreement,
        "ai_bias": ai_bias if ai_status == "ok" else None,
        "sl_valid": sl_valid,
        "tp_valid": tp_valid,
        "sl": sl,
        "tp": tp,
        "risk_reward_ratio": rr_ratio,
        "risk_checks": risk_checks,
        "warnings": warnings,
    }
