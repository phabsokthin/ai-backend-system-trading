import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any

from app.market_data import get_gold_candles
from app.indicators import generate_multi_timeframe_signal
from app.news_filter import check_news_filter
from app.risk import calculate_risk_levels, resolve_risk_params
from app.ai_commentary import get_ai_commentary
from app.signal_validator import validate_signal
from app.telegram_alert import send_telegram_alert
from app.market_hours import is_market_closed
from app.trade_manager import process_trade_signal, load_active_trade

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_FILE = LOG_DIR / "analysis.jsonl"

LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logger = logging.getLogger("gold-scheduler")

LATEST_ANALYSIS: Optional[Dict[str, Any]] = None
_LAST_RECORDED_CANDLE_TIME: Optional[str] = None
_LAST_RECORDED_PRICE: Optional[float] = None
_LAST_RECORDED_ACTION: Optional[str] = None
_LAST_RECORDED_SIGNAL: Optional[str] = None


def get_latest_analysis() -> Optional[Dict[str, Any]]:
    global LATEST_ANALYSIS
    if LATEST_ANALYSIS is not None:
        return LATEST_ANALYSIS

    # Fallback to reading the last line of the log file if available
    if LOG_FILE.exists():
        try:
            with LOG_FILE.open("r", encoding="utf-8") as file:
                lines = [line.strip() for line in file if line.strip()]
                if lines:
                    return json.loads(lines[-1])
        except Exception:
            pass

    return None


def _fetch_tf_candles(interval: str, limit: int = 100):
    """Fetch candles for a timeframe from MT5 (when enabled) with Twelve Data fallback."""
    candles = None
    try:
        from app.mt5_bridge import get_mt5_candles, ensure_connected, is_mt5_enabled
        if is_mt5_enabled() and ensure_connected():
            candles = get_mt5_candles("XAUUSD", interval, limit=limit)
    except Exception as e:
        logger.warning("MT5 %s candle fetch failed: %s", interval, e)

    if candles is None or len(candles) == 0:
        try:
            candles = get_gold_candles(interval=interval, outputsize=limit)
        except Exception as e:
            logger.warning("Twelve Data %s candle fetch failed: %s", interval, e)

    return candles


def scheduled_analysis():
    """
    Fetch 4-timeframe gold candles (4H + 1H macro, 15min + 5min entry),
    evaluate Support & Resistance, enforce 5-10 SL risk & 1.5R TP,
    prevent duplicate entries, manage active trades, and log analysis.
    """
    global LATEST_ANALYSIS
    started_at = datetime.now(timezone.utc).isoformat()

    market_closed, closed_reason = is_market_closed()
    if market_closed:
        logger.info("Gold (XAU/USD) market is closed (%s) — skipping scheduled analysis.", closed_reason)
        return LATEST_ANALYSIS

    try:
        logger.info("Starting scheduled XAU/USD 4H/1H + 15m/5m multi-timeframe analysis")

        entry_candles = _fetch_tf_candles("5min", limit=100)
        if entry_candles is None or len(entry_candles) == 0:
            raise RuntimeError("Could not fetch entry candles from MT5 or Twelve Data")

        m15_candles = _fetch_tf_candles("15min", limit=100)
        htf_candles = _fetch_tf_candles("1h", limit=100)
        h4_candles = _fetch_tf_candles("4h", limit=100)

        # Technical 4-timeframe signal & Support/Resistance
        technical = generate_multi_timeframe_signal(
            entry_df=entry_candles,
            htf_df=htf_candles,
            entry_tf="5min",
            htf_tf="1h",
            m15_df=m15_candles,
            h4_df=h4_candles,
        )

        news = check_news_filter()
        news_analysis = news.get("news_analysis")

        raw_signal = technical.get("signal", "WAIT")
        price = technical.get("price")
        atr = technical.get("technical_indicators", {}).get("atr14")
        sr_levels = technical.get("support_resistance", {})
        has_setup = technical.get("has_setup", False)

        signal = raw_signal
        reason = technical.get("reason", "No valid signal")

        # News filter always takes execution priority
        news_blocked = not news.get("allowed", False)
        if news_blocked:
            signal = "WAIT"
            reason = f"Execution suspended by news filter: {news.get('reason')}"

        # Ollama Local AI interpretation (qwen3.5:4b) — also suggests safe dynamic risk config
        ai_analysis = get_ai_commentary(technical, news_analysis)
        risk_params = resolve_risk_params(ai_analysis)

        # Calculate risk levels (SL, TP1, TP2, TP3) using AI-calibrated params (or .env fallback)
        risk_levels = calculate_risk_levels(
            signal=raw_signal if raw_signal in ("BUY", "SELL") else None,
            price=price,
            atr=atr,
            risk_reward=risk_params["risk_reward"],
            atr_multiplier=risk_params["atr_multiplier"],
            support_resistance=sr_levels,
            min_sl_risk=risk_params["min_sl_risk"],
            max_sl_risk=risk_params["max_sl_risk"],
        )

        # Extract potential setup SL and TP
        potential_sl = risk_levels.get("sl") if risk_levels else None
        potential_tp = risk_levels.get("tp") if risk_levels else None
        potential_tp1 = risk_levels.get("tp1") if risk_levels else None
        potential_tp2 = risk_levels.get("tp2") if risk_levels else None
        potential_tp3 = risk_levels.get("tp3") if risk_levels else None

        # Execute trade guard: Prevent duplicate entries and require confirmed SL/TP
        trade_exec = process_trade_signal(
            current_price=price,
            signal=signal,
            sl=potential_sl,
            tp=potential_tp,
            reason=reason,
            timeframe="5min",
            tp1=potential_tp1,
            tp2=potential_tp2,
            tp3=potential_tp3,
            candles_df=entry_candles,
        )

        # Handle trade closure (SL hit or TP hit or offline expiration)
        trade_action = trade_exec.get("action", "")
        trade_status = trade_exec.get("trade_status", "")
        is_closed = trade_action in ("CLOSE_SL", "CLOSE_TP", "CLOSE_INVALID", "CLOSE_OFFLINE") or trade_status in ("CLOSED_SL", "CLOSED_TP", "CLOSED_INVALID", "CLOSED_OFFLINE")

        # Use effective SL and TP only if an active position exists or a new entry is confirmed
        if is_closed and not trade_exec.get("is_new_entry"):
            signal = "WAIT"
            effective_sl = None
            effective_tp = None
            setup = None
            has_setup = False
        else:
            effective_sl = trade_exec.get("sl", potential_sl)
            effective_tp = trade_exec.get("tp", potential_tp)

            # Build setup card only if there is an active position or confirmed new entry
            setup = None
            if (technical.get("setup") or risk_levels) and (trade_exec.get("is_new_entry") or trade_status == "ACTIVE_POSITION"):
                base_setup = technical.get("setup") or {}
                if trade_status == "ACTIVE_POSITION":
                    effective_tp1 = trade_exec.get("tp1")
                    effective_tp2 = trade_exec.get("tp2") or effective_tp
                    effective_tp3 = trade_exec.get("tp3")
                else:
                    effective_tp1 = trade_exec.get("tp1") or (risk_levels.get("tp1") if risk_levels else base_setup.get("tp1"))
                    effective_tp2 = trade_exec.get("tp2") or (risk_levels.get("tp2") if risk_levels else base_setup.get("tp2")) or effective_tp
                    effective_tp3 = trade_exec.get("tp3") or (risk_levels.get("tp3") if risk_levels else base_setup.get("tp3"))

                setup_uid = (trade_exec.get("active_position") or {}).get("id") or f"setup_{started_at}_{raw_signal}"
                setup = {
                    "id": setup_uid,
                    "setup_id": setup_uid,
                    "status": "PENDING_NEWS_CLEARANCE" if news_blocked else trade_status or "ACTIVE",
                    "direction": raw_signal,
                    "entry_price": trade_exec.get("entry_price", price),
                    "stop_loss": effective_sl,
                    "take_profit": effective_tp,
                    "sl": effective_sl,
                    "tp": effective_tp,
                    "tp1": effective_tp1,
                    "tp2": effective_tp2,
                    "tp3": effective_tp3,
                    "risk_reward_ratio": risk_levels.get("risk_reward_ratio", 1.5) if risk_levels else 1.5,
                    "confidence": base_setup.get("confidence", "MEDIUM"),
                    "reasons": base_setup.get("reasons", [reason]),
                }
            else:
                has_setup = False

        current_candle_time = str(entry_candles.iloc[-1]["datetime"]) if "datetime" in entry_candles.columns else started_at

        tf_analysis = technical.get("timeframe_analysis", {})
        h4_info = tf_analysis.get("4h") or {}
        m15_info = tf_analysis.get("15min") or {}

        # Signal Validation (confidence calibration, SL/TP & risk checks)
        base_confidence = (technical.get("setup") or {}).get("confidence", "LOW")
        validation = validate_signal(
            raw_signal=raw_signal,
            final_signal=signal,
            price=price,
            risk_levels=risk_levels,
            news_filter=news,
            ai_analysis=ai_analysis,
            technical_indicators=technical.get("technical_indicators"),
            market_closed=market_closed,
            duplicate_prevented=bool(trade_exec.get("duplicate_prevented")),
            base_confidence=base_confidence,
        )
        if setup is not None:
            setup["confidence"] = validation["confidence_label"]
            setup["confidence_score"] = validation["confidence_score"]

        result = {
            "timestamp_utc": started_at,
            "candle_time": current_candle_time,
            "symbol": "XAU/USD",
            "version": "2.2.0",
            "entry_timeframe": "5min",
            "analysis_timeframe": "4h / 1h",
            "signal": signal,
            "action": trade_exec.get("action"),
            "is_new_entry": trade_exec.get("is_new_entry"),
            "duplicate_prevented": trade_exec.get("duplicate_prevented"),
            "trade_status": trade_exec.get("trade_status"),
            "message": trade_exec.get("message"),
            "reason": reason or trade_exec.get("message") or "Market analysis completed",
            "price": price,
            "current_price": price,
            "has_setup": bool(setup),
            "take_profit": effective_tp,
            "stop_loss": effective_sl,
            "tp": effective_tp,
            "sl": effective_sl,
            "active_position": trade_exec.get("active_position"),
            "setup": setup,
            "support_resistance": sr_levels,
            "technical_indicators": technical.get("technical_indicators"),
            "multi_timeframe": {
                "h4_trend": h4_info.get("trend"),
                "h4_rsi": h4_info.get("rsi14"),
                "htf_trend": technical.get("higher_timeframe_analysis", {}).get("trend"),
                "htf_rsi": technical.get("higher_timeframe_analysis", {}).get("rsi14"),
                "m15_trend": m15_info.get("trend"),
                "m15_rsi": m15_info.get("rsi14"),
                "entry_signal": raw_signal,
            },
            "risk_levels": risk_levels,
            "risk_config": risk_params,
            "ai_analysis": ai_analysis,
            "signal_validation": validation,
            "news_filter": news,
            "news_analysis": news_analysis,
            "trading_mode": "analysis_only",
            "real_orders_enabled": False,
        }

        if trade_exec.get("is_new_entry") or (signal in ("BUY", "SELL") and setup is not None and not trade_exec.get("duplicate_prevented")):
            try:
                tg_res = send_telegram_alert(result)
                result["telegram_alert"] = tg_res
                logger.info("[TELEGRAM] XAU/USD signal=%s | result=%s", signal, tg_res)
            except Exception as tg_err:
                logger.warning("[TELEGRAM] XAU/USD alert error: %s", tg_err)

        global _LAST_RECORDED_CANDLE_TIME, _LAST_RECORDED_PRICE, _LAST_RECORDED_ACTION, _LAST_RECORDED_SIGNAL

        trade_action = trade_exec.get("action", "")
        is_action_change = trade_exec.get("is_new_entry") or (trade_action and str(trade_action).startswith("CLOSE"))
        is_new_candle = (_LAST_RECORDED_CANDLE_TIME is None) or (_LAST_RECORDED_CANDLE_TIME != current_candle_time)
        price_moved = (_LAST_RECORDED_PRICE is None) or (abs(float(price or 0) - float(_LAST_RECORDED_PRICE or 0)) >= 0.50)
        signal_changed = (_LAST_RECORDED_SIGNAL is None) or (_LAST_RECORDED_SIGNAL != signal)
        action_changed = (_LAST_RECORDED_ACTION is None) or (_LAST_RECORDED_ACTION != trade_action)

        should_record_new_snapshot = is_action_change or is_new_candle or price_moved or signal_changed or action_changed

        LATEST_ANALYSIS = result

        if should_record_new_snapshot:
            with LOG_FILE.open("a", encoding="utf-8") as file:
                file.write(json.dumps(result, default=str) + "\n")

            _LAST_RECORDED_CANDLE_TIME = current_candle_time
            _LAST_RECORDED_PRICE = price
            _LAST_RECORDED_ACTION = trade_action
            _LAST_RECORDED_SIGNAL = signal

            # Store analysis result in MongoDB
            try:
                from app.mongo_db import save_analysis, save_signal_to_db
                save_analysis(result, update_only=False)
                if signal in ("BUY", "SELL"):
                    save_signal_to_db(result)
            except Exception as mongo_err:
                logger.debug("MongoDB analysis storage skipped: %s", mongo_err)
        else:
            # Duplicate cycle: update MongoDB latest record in-place without adding duplicate row
            try:
                from app.mongo_db import save_analysis, save_signal_to_db
                save_analysis(result, update_only=True)
                if signal in ("BUY", "SELL"):
                    save_signal_to_db(result)
            except Exception as mongo_err:
                logger.debug("MongoDB analysis update skipped: %s", mongo_err)
            logger.info("Analysis duplicate of candle %s; updated latest state without duplicate row.", current_candle_time)

        logger.info(
            "XAU/USD analysis complete: action=%s signal=%s is_new_entry=%s price=%s TP=%s SL=%s duplicate_prevented=%s | AI=%s(%s,%s,%s%%) | validation=%s(%s%%) | msg=%s",
            trade_exec.get("action"),
            signal,
            trade_exec.get("is_new_entry"),
            price,
            effective_tp,
            effective_sl,
            trade_exec.get("duplicate_prevented"),
            ai_analysis.get("status"),
            ai_analysis.get("model"),
            ai_analysis.get("ai_bias"),
            ai_analysis.get("ai_confidence"),
            validation.get("confidence_label"),
            validation.get("confidence_score"),
            trade_exec.get("message"),
        )

        return result

    except Exception:
        logger.exception("Scheduled analysis failed; no trade was placed")
        return None


def scheduled_btc_analysis():
    """
    24/7 scheduled BTC/USD analysis job (every 5 minutes):
    - Fetches 4H/1H/15m/5m candles from Binance (zero Twelve Data quota usage)
    - Runs Python technical engine + Ollama Local AI (qwen3.5:4b) + Signal Validation
    - Saves every analysis to MongoDB ('analysis' collection with symbol='BTC/USD')
    - Saves every BUY/SELL signal to MongoDB ('signals' collection)
    - Sends Telegram alert when validated signal is approved
    """
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        from app.market_data import get_live_price_from_twelvedata
        logger.info("Starting scheduled BTC/USD 24/7 multi-timeframe analysis")

        entry_candles = get_gold_candles(interval="5min", outputsize=100, symbol="BTC/USD")
        m15_candles = get_gold_candles(interval="15min", outputsize=100, symbol="BTC/USD")
        htf_candles = get_gold_candles(interval="1h", outputsize=100, symbol="BTC/USD")
        h4_candles = get_gold_candles(interval="4h", outputsize=100, symbol="BTC/USD")

        technical = generate_multi_timeframe_signal(
            entry_df=entry_candles,
            htf_df=htf_candles,
            entry_tf="5min",
            htf_tf="1h",
            m15_df=m15_candles,
            h4_df=h4_candles,
        )

        spot = get_live_price_from_twelvedata("BTC/USD")
        price = spot if spot is not None else technical.get("price")
        sr_levels = technical.get("support_resistance", {})
        raw_signal = technical.get("signal", "WAIT")
        raw_reason = technical.get("reason", "No valid technical signal")

        news = check_news_filter()
        news_analysis = news.get("news_analysis")
        news_blocked = not news.get("allowed", False)
        final_signal = "WAIT" if news_blocked else raw_signal
        final_reason = f"Execution blocked by news filter: {news.get('reason')}" if news_blocked else raw_reason

        btc_ctx = dict(technical)
        btc_ctx["symbol"] = "BTC/USD"
        ai_analysis = get_ai_commentary(btc_ctx, news_analysis)
        risk_params = resolve_risk_params(ai_analysis)

        atr = float(technical.get("technical_indicators", {}).get("atr14") or 100.0)
        btc_min_sl = max(25.0, round(atr * 0.8, 2))
        btc_max_sl = max(btc_min_sl * 2.0, round(atr * 3.5, 2))

        risk_levels = calculate_risk_levels(
            signal=raw_signal if raw_signal in ("BUY", "SELL") else None,
            price=price,
            atr=atr,
            risk_reward=risk_params["risk_reward"],
            atr_multiplier=risk_params["atr_multiplier"],
            support_resistance=sr_levels,
            min_sl_risk=btc_min_sl,
            max_sl_risk=btc_max_sl,
        )

        base_confidence = (technical.get("setup") or {}).get("confidence", "LOW")
        validation = validate_signal(
            raw_signal=raw_signal,
            final_signal=final_signal,
            price=price,
            risk_levels=risk_levels,
            news_filter=news,
            ai_analysis=ai_analysis,
            technical_indicators=technical.get("technical_indicators"),
            market_closed=False,  # Crypto trades 24/7
            duplicate_prevented=False,
            base_confidence=base_confidence,
        )

        current_candle_time = str(entry_candles.iloc[-1]["datetime"]) if "datetime" in entry_candles.columns else started_at
        tf_analysis = technical.get("timeframe_analysis", {})

        payload = {
            "timestamp_utc": started_at,
            "candle_time": current_candle_time,
            "symbol": "BTC/USD",
            "version": "2.2.0",
            "entry_timeframe": "5min",
            "analysis_timeframe": "4h / 1h",
            "signal": final_signal,
            "reason": final_reason,
            "price": price,
            "current_price": price,
            "has_setup": bool(raw_signal in ("BUY", "SELL") and risk_levels),
            "take_profit": risk_levels.get("tp") if risk_levels else None,
            "stop_loss": risk_levels.get("sl") if risk_levels else None,
            "tp": risk_levels.get("tp") if risk_levels else None,
            "sl": risk_levels.get("sl") if risk_levels else None,
            "support_resistance": sr_levels,
            "technical_indicators": technical.get("technical_indicators"),
            "multi_timeframe": {
                "h4_trend": (tf_analysis.get("4h") or {}).get("trend"),
                "h4_rsi": (tf_analysis.get("4h") or {}).get("rsi14"),
                "htf_trend": technical.get("higher_timeframe_analysis", {}).get("trend"),
                "htf_rsi": technical.get("higher_timeframe_analysis", {}).get("rsi14"),
                "m15_trend": (tf_analysis.get("15min") or {}).get("trend"),
                "m15_rsi": (tf_analysis.get("15min") or {}).get("rsi14"),
                "entry_signal": raw_signal,
            },
            "risk_levels": risk_levels,
            "risk_config": risk_params,
            "ai_analysis": ai_analysis,
            "signal_validation": validation,
            "news_filter": news,
            "news_analysis": news_analysis,
            "trading_mode": "analysis_only",
            "real_orders_enabled": False,
        }

        if validation.get("approved") or final_signal in ("BUY", "SELL"):
            try:
                tg_res = send_telegram_alert(payload)
                payload["telegram_alert"] = tg_res
                logger.info("[TELEGRAM] BTC/USD signal=%s | result=%s", final_signal, tg_res)
            except Exception as tg_err:
                logger.warning("[TELEGRAM] BTC/USD alert error: %s", tg_err)

        try:
            from app.mongo_db import save_analysis, save_signal_to_db
            analysis_id = save_analysis(payload)
            if payload.get("signal") in ("BUY", "SELL"):
                save_signal_to_db(payload, analysis_id=analysis_id)
        except Exception as mongo_err:
            logger.warning("MongoDB BTC/USD storage failed: %s", mongo_err)

        logger.info(
            "BTC/USD analysis complete: signal=%s price=%s | AI=%s(%s,%s,%s%%) | validation=%s(%s%%)",
            final_signal,
            price,
            ai_analysis.get("status"),
            ai_analysis.get("model"),
            ai_analysis.get("ai_bias"),
            ai_analysis.get("ai_confidence"),
            validation.get("confidence_label"),
            validation.get("confidence_score"),
        )
        return payload
    except Exception:
        logger.exception("Scheduled BTC/USD analysis failed")
        return None

