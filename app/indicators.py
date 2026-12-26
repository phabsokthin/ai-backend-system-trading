import os
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import pandas as pd

from app.risk import calculate_risk_levels


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    for column in ["open", "high", "low", "close"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")

    df = df.dropna(
        subset=["open", "high", "low", "close"]
    ).reset_index(drop=True)

    # EMA 9, 21, 50, 200
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema21"] = df["close"].ewm(span=21, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()

    # MACD (12, 26, 9)
    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["macd"] = ema12 - ema26
    df["macd_signal"] = df["macd"].ewm(span=9, adjust=False).mean()
    df["macd_hist"] = df["macd"] - df["macd_signal"]

    # RSI 14
    change = df["close"].diff()
    gain = change.clip(lower=0)
    loss = -change.clip(upper=0)

    avg_gain = gain.ewm(
        alpha=1 / 14,
        min_periods=14,
        adjust=False,
    ).mean()

    avg_loss = loss.ewm(
        alpha=1 / 14,
        min_periods=14,
        adjust=False,
    ).mean()

    rs = avg_gain / avg_loss
    df["rsi14"] = 100 - (100 / (1 + rs))

    # ATR 14
    previous_close = df["close"].shift(1)

    true_range = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    df["atr14"] = true_range.ewm(
        alpha=1 / 14,
        min_periods=14,
        adjust=False,
    ).mean()

    return df


def calculate_support_resistance(
    df: pd.DataFrame,
    htf_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    Calculate Support and Resistance levels for Gold (XAU/USD):
    - Classic Pivot Points (P, R1, R2, R3, S1, S2, S3)
    - Fibonacci Pivot Points (Fib R1-R3, Fib S1-S3)
    - Dynamic Swing Highs and Swing Lows (recent price action)
    - Nearest Resistance & Nearest Support to current price
    - Price Zone classification
    """
    if len(df) < 10:
        return {}

    current_price = float(df.iloc[-1]["close"])

    # Determine reference candle for Pivot Points (prefer HTF e.g. Daily / 4H / 1H if available)
    ref_df = htf_df if (htf_df is not None and len(htf_df) >= 2) else df
    # Use previous completed candle for standard pivot calculation
    prev_candle = ref_df.iloc[-2] if len(ref_df) >= 2 else ref_df.iloc[-1]

    high = float(prev_candle["high"])
    low = float(prev_candle["low"])
    close = float(prev_candle["close"])
    pivot = (high + low + close) / 3.0
    hl_range = high - low

    # Classic Pivot Levels
    r1 = (2.0 * pivot) - low
    s1 = (2.0 * pivot) - high
    r2 = pivot + hl_range
    s2 = pivot - hl_range
    r3 = high + 2.0 * (pivot - low)
    s3 = low - 2.0 * (high - pivot)

    # Fibonacci Pivot Levels
    fib_r1 = pivot + (0.382 * hl_range)
    fib_s1 = pivot - (0.382 * hl_range)
    fib_r2 = pivot + (0.618 * hl_range)
    fib_s2 = pivot - (0.618 * hl_range)
    fib_r3 = pivot + (1.000 * hl_range)
    fib_s3 = pivot - (1.000 * hl_range)

    # Recent Swing Highs and Swing Lows (last 20-40 bars on current df)
    lookback = min(len(df), 40)
    recent_slice = df.iloc[-lookback:]
    swing_high = float(recent_slice["high"].max())
    swing_low = float(recent_slice["low"].min())

    # Collect candidate resistance levels (strictly above current price)
    all_resistances = [r for r in [r1, r2, r3, fib_r1, fib_r2, fib_r3, swing_high] if r > current_price]
    # Collect candidate support levels (strictly below current price)
    all_supports = [s for s in [s1, s2, s3, fib_s1, fib_s2, fib_s3, swing_low] if s < current_price]

    nearest_res = min(all_resistances) if all_resistances else round(current_price * 1.005, 3)
    nearest_sup = max(all_supports) if all_supports else round(current_price * 0.995, 3)

    dist_to_res = round(nearest_res - current_price, 3)
    dist_to_sup = round(current_price - nearest_sup, 3)

    # Classify current price zone
    if dist_to_sup <= 1.0:
        zone = "TESTING_SUPPORT"
    elif dist_to_res <= 1.0:
        zone = "TESTING_RESISTANCE"
    elif current_price > swing_high:
        zone = "BREAKOUT_HIGH"
    elif current_price < swing_low:
        zone = "BREAKOUT_LOW"
    else:
        zone = "CONSOLIDATION_RANGE"

    return {
        "current_price": round(current_price, 3),
        "pivot_point": round(pivot, 3),
        "classic": {
            "r3": round(r3, 3),
            "r2": round(r2, 3),
            "r1": round(r1, 3),
            "pivot": round(pivot, 3),
            "s1": round(s1, 3),
            "s2": round(s2, 3),
            "s3": round(s3, 3),
        },
        "fibonacci": {
            "r3": round(fib_r3, 3),
            "r2": round(fib_r2, 3),
            "r1": round(fib_r1, 3),
            "pivot": round(pivot, 3),
            "s1": round(fib_s1, 3),
            "s2": round(fib_s2, 3),
            "s3": round(fib_s3, 3),
        },
        "swing_levels": {
            "swing_high": round(swing_high, 3),
            "swing_low": round(swing_low, 3),
        },
        "nearest_resistance": round(nearest_res, 3),
        "nearest_support": round(nearest_sup, 3),
        "distance_to_resistance": dist_to_res,
        "distance_to_support": dist_to_sup,
        "zone": zone,
    }


def analyze_timeframe_trend(df: pd.DataFrame, timeframe_label: str = "1h") -> Dict[str, Any]:
    """Analyze trend direction and momentum for a specific timeframe."""
    if len(df) < 20:
        return {
            "timeframe": timeframe_label,
            "trend": "UNKNOWN",
            "rsi": None,
            "atr": None,
            "ema9": None,
            "ema21": None,
        }

    df_ind = add_indicators(df)
    latest = df_ind.iloc[-1]

    price = float(latest["close"])
    ema9 = float(latest["ema9"]) if not pd.isna(latest.get("ema9")) else price
    ema21 = float(latest["ema21"]) if not pd.isna(latest.get("ema21")) else price
    ema50 = float(latest["ema50"]) if not pd.isna(latest.get("ema50")) else price
    rsi = float(latest["rsi14"]) if not pd.isna(latest.get("rsi14")) else 50.0
    atr = float(latest["atr14"]) if not pd.isna(latest.get("atr14")) else 2.0

    # Trend logic
    if ema9 > ema21 and price >= ema50:
        trend = "BULLISH"
    elif ema9 < ema21 and price <= ema50:
        trend = "BEARISH"
    elif ema9 > ema21:
        trend = "BULLISH_WEAK"
    elif ema9 < ema21:
        trend = "BEARISH_WEAK"
    else:
        trend = "NEUTRAL"

    return {
        "timeframe": timeframe_label,
        "trend": trend,
        "price": round(price, 3),
        "ema9": round(ema9, 3),
        "ema21": round(ema21, 3),
        "ema50": round(ema50, 3),
        "rsi14": round(rsi, 2),
        "atr14": round(atr, 3),
    }


def generate_multi_timeframe_signal(
    entry_df: pd.DataFrame,
    htf_df: Optional[pd.DataFrame] = None,
    entry_tf: str = "5min",
    htf_tf: str = "1h",
    m15_df: Optional[pd.DataFrame] = None,
    h4_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    Perform strict 4-timeframe analysis for high-probability setups:
    - Macro (4H + 1H): Trend direction alignment & Support/Resistance
    - Confirmation (15min): Intraday momentum & trend agreement
    - Entry Trigger (5min): EMA9/EMA21/EMA50 alignment, RSI sweet spot, candle confirmation, S&R clearance
    - Auto Setup: Generates clamped SL (5-10 risk), TP1 (1.0R), TP2 (1.5R), TP3 (2.5R+)
    """
    if len(entry_df) < 30:
        return {
            "signal": "WAIT",
            "reason": "Not enough entry timeframe candles",
            "has_setup": False,
            "setup": None,
        }

    entry_df_ind = add_indicators(entry_df)
    latest = entry_df_ind.iloc[-1]
    prev_bar = entry_df_ind.iloc[-2] if len(entry_df_ind) >= 2 else latest

    price = float(latest["close"])
    open_price = float(latest["open"])
    prev_close = float(prev_bar["close"])
    ema9 = float(latest["ema9"])
    ema21 = float(latest["ema21"])
    ema50 = float(latest["ema50"]) if not pd.isna(latest.get("ema50")) else price
    ema200 = float(latest["ema200"]) if not pd.isna(latest.get("ema200")) else price
    macd_val = float(latest["macd"]) if not pd.isna(latest.get("macd")) else 0.0
    macd_sig = float(latest["macd_signal"]) if not pd.isna(latest.get("macd_signal")) else 0.0
    macd_hist = float(latest["macd_hist"]) if not pd.isna(latest.get("macd_hist")) else 0.0
    rsi = float(latest["rsi14"])
    atr = float(latest["atr14"]) if latest["atr14"] > 0 else 2.5

    # 1H & 4H Higher Timeframe analysis
    htf_analysis = analyze_timeframe_trend(htf_df, htf_tf) if htf_df is not None and len(htf_df) >= 20 else {
        "timeframe": htf_tf,
        "trend": "NEUTRAL",
        "price": price,
        "rsi14": rsi,
        "atr14": atr,
    }
    h4_analysis = analyze_timeframe_trend(h4_df, "4h") if h4_df is not None and len(h4_df) >= 20 else None
    m15_analysis = analyze_timeframe_trend(m15_df, "15min") if m15_df is not None and len(m15_df) >= 20 else None

    # Support and Resistance levels (anchor to 1H/4H macro candles when available)
    sr_ref_df = h4_df if (h4_df is not None and len(h4_df) >= 2) else htf_df
    sr_levels = calculate_support_resistance(entry_df, sr_ref_df)

    h1_trend = htf_analysis.get("trend", "NEUTRAL")
    h1_rsi = float(htf_analysis.get("rsi14") or 50.0)
    h4_trend = h4_analysis.get("trend") if h4_analysis else None
    h4_rsi = float(h4_analysis.get("rsi14") or 50.0) if h4_analysis else None
    m15_trend = m15_analysis.get("trend") if m15_analysis else None
    m15_rsi = float(m15_analysis.get("rsi14") or 50.0) if m15_analysis else None

    nearest_res = sr_levels.get("nearest_resistance")
    nearest_sup = sr_levels.get("nearest_support")
    zone = sr_levels.get("zone", "CONSOLIDATION_RANGE")

    signal = "WAIT"
    reasons: List[str] = []
    confidence = "LOW"

    # Strict macro alignment: both 4H (when available) and 1H must agree strongly
    macro_bullish = (h1_trend == "BULLISH") and (h4_trend is None or h4_trend == "BULLISH") and h1_rsi < 74.0 and (h4_rsi is None or h4_rsi < 74.0)
    macro_bearish = (h1_trend == "BEARISH") and (h4_trend is None or h4_trend == "BEARISH") and h1_rsi > 26.0 and (h4_rsi is None or h4_rsi > 26.0)

    # 15m confirmation alignment (when available)
    m15_bullish = m15_trend is None or (m15_trend in ("BULLISH", "BULLISH_WEAK") and 42.0 <= (m15_rsi or 50.0) <= 72.0)
    m15_bearish = m15_trend is None or (m15_trend in ("BEARISH", "BEARISH_WEAK") and 28.0 <= (m15_rsi or 50.0) <= 58.0)

    # 5m price-action & room-to-target filters
    bullish_candle = (price > open_price) or (price > prev_close)
    bearish_candle = (price < open_price) or (price < prev_close)
    room_above = (nearest_res is None) or ((nearest_res - price) >= 5.0) or (zone == "BREAKOUT_HIGH")
    room_below = (nearest_sup is None) or ((price - nearest_sup) >= 5.0) or (zone == "BREAKOUT_LOW")

    # BUY: Full 4H + 1H + 15m + 5m alignment
    if (
        macro_bullish
        and m15_bullish
        and ema9 > ema21
        and price > ema21
        and price >= ema50
        and 45.0 <= rsi <= 68.0
        and bullish_candle
        and room_above
    ):
        signal = "BUY"
        confidence = "HIGH"
        if h4_trend:
            reasons.append(f"Macro aligned BULLISH: 4H ({h4_trend}) + 1H ({h1_trend})")
        else:
            reasons.append(f"Macro aligned BULLISH: {htf_tf} ({h1_trend})")
        if m15_trend:
            reasons.append(f"15min confirmation: {m15_trend} (RSI {round(m15_rsi or 50.0, 1)})")
        reasons.append(f"Entry ({entry_tf}) EMA9 ({round(ema9, 2)}) > EMA21 ({round(ema21, 2)}) >= EMA50 ({round(ema50, 2)}), RSI {round(rsi, 2)}")

    # SELL: Full 4H + 1H + 15m + 5m alignment
    elif (
        macro_bearish
        and m15_bearish
        and ema9 < ema21
        and price < ema21
        and price <= ema50
        and 32.0 <= rsi <= 55.0
        and bearish_candle
        and room_below
    ):
        signal = "SELL"
        confidence = "HIGH"
        if h4_trend:
            reasons.append(f"Macro aligned BEARISH: 4H ({h4_trend}) + 1H ({h1_trend})")
        else:
            reasons.append(f"Macro aligned BEARISH: {htf_tf} ({h1_trend})")
        if m15_trend:
            reasons.append(f"15min confirmation: {m15_trend} (RSI {round(m15_rsi or 50.0, 1)})")
        reasons.append(f"Entry ({entry_tf}) EMA9 ({round(ema9, 2)}) < EMA21 ({round(ema21, 2)}) <= EMA50 ({round(ema50, 2)}), RSI {round(rsi, 2)}")

    # High-probability S&R pullback ONLY when macro (4H + 1H) and 15m agree
    elif macro_bullish and m15_bullish and zone == "TESTING_SUPPORT" and ema9 >= ema21 and 40.0 <= rsi <= 65.0 and bullish_candle and room_above:
        signal = "BUY"
        confidence = "HIGH"
        reasons.append(f"Trend-aligned support bounce at {nearest_sup} (4H: {h4_trend or 'N/A'}, 1H: {h1_trend}, 15m: {m15_trend or 'N/A'})")

    elif macro_bearish and m15_bearish and zone == "TESTING_RESISTANCE" and ema9 <= ema21 and 35.0 <= rsi <= 60.0 and bearish_candle and room_below:
        signal = "SELL"
        confidence = "HIGH"
        reasons.append(f"Trend-aligned resistance rejection at {nearest_res} (4H: {h4_trend or 'N/A'}, 1H: {h1_trend}, 15m: {m15_trend or 'N/A'})")

    else:
        reasons.append(
            f"Waiting for clear 4H/1H + 15m/5m setup: 4H={h4_trend or 'N/A'}, 1H={h1_trend}, 15m={m15_trend or 'N/A'}, "
            f"5m EMA={'BULL' if ema9 > ema21 else 'BEAR'}, RSI={round(rsi, 1)}"
        )

    # Calculate Stop Loss and Take Profit
    atr_mult = float(os.getenv("ATR_STOP_MULTIPLIER", "1.5"))
    rr_ratio = float(os.getenv("RISK_REWARD_RATIO", "1.5"))

    has_setup = signal in ("BUY", "SELL")
    setup = None

    if has_setup:
        risk_levels = calculate_risk_levels(
            signal=signal,
            price=price,
            atr=atr,
            risk_reward=rr_ratio,
            atr_multiplier=atr_mult,
            support_resistance=sr_levels,
        )
        if risk_levels:
            setup = {
                "status": "ACTIVE_SETUP",
                "direction": signal,
                "entry_price": risk_levels["entry_price"],
                "stop_loss": risk_levels["stop_loss"],
                "take_profit": risk_levels["take_profit"],
                "sl": risk_levels["sl"],
                "tp": risk_levels["tp"],
                "tp1": risk_levels["tp1"],
                "tp2": risk_levels["tp2"],
                "tp3": risk_levels["tp3"],
                "risk_reward_ratio": risk_levels["risk_reward_ratio"],
                "risk_distance": risk_levels["sl_distance"],
                "reward_distance": risk_levels["tp_distance"],
                "confidence": confidence,
                "reasons": reasons,
            }

    return {
        "signal": signal,
        "reason": "; ".join(reasons) if reasons else "No matching entry conditions",
        "price": round(price, 3),
        "entry_timeframe": entry_tf,
        "analysis_timeframe": htf_tf,
        "has_setup": has_setup,
        "setup": setup,
        "take_profit": setup["tp"] if setup else None,
        "stop_loss": setup["sl"] if setup else None,
        "tp": setup["tp"] if setup else None,
        "sl": setup["sl"] if setup else None,
        "technical_indicators": {
            "ema9": round(ema9, 3),
            "ema21": round(ema21, 3),
            "ema50": round(ema50, 3),
            "ema200": round(ema200, 3),
            "rsi14": round(rsi, 2),
            "atr14": round(atr, 3),
            "macd": {
                "macd": round(macd_val, 3),
                "signal": round(macd_sig, 3),
                "hist": round(macd_hist, 3),
            },
        },
        "support_resistance": sr_levels,
        "higher_timeframe_analysis": htf_analysis,
        "timeframe_analysis": {
            "4h": h4_analysis,
            "1h": htf_analysis,
            "15min": m15_analysis,
        },
    }


def generate_signal(df: pd.DataFrame) -> dict:
    """
    Standard single-timeframe signal generator with Support & Resistance and SL/TP auto-setup.
    Maintained for backward compatibility.
    """
    if len(df) < 50:
        return {
            "signal": "WAIT",
            "reason": "Not enough historical candles",
            "has_setup": False,
            "setup": None,
        }

    return generate_multi_timeframe_signal(
        entry_df=df,
        htf_df=None,
        entry_tf="5min",
        htf_tf="1h",
    )


def format_candles_for_frontend(df: pd.DataFrame, limit: int = 60) -> List[Dict[str, Any]]:
    """
    Format OHLC candlestick records with timestamps and indicator overlays
    for direct use by frontend charting libraries (TradingView Lightweight Charts, ApexCharts, etc.).
    """
    if df is None or df.empty:
        return []

    # Calculate indicators if not already computed
    df_calc = add_indicators(df)
    subset = df_calc.tail(min(limit, len(df_calc))).copy()

    candles = []
    for _, row in subset.iterrows():
        # Prefer exact raw Unix timestamp from MT5 or market data if available
        if "time" in row and pd.notna(row["time"]) and float(row["time"]) > 0:
            ts = int(row["time"])
            dt_str = str(row.get("datetime", ""))
            if not dt_str or dt_str == "nan":
                dt_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        else:
            dt_val = row["datetime"]
            if hasattr(dt_val, "tzinfo") and dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=timezone.utc)
            if hasattr(dt_val, "timestamp"):
                ts = int(dt_val.timestamp())
                dt_str = dt_val.strftime("%Y-%m-%d %H:%M:%S")
            else:
                try:
                    parsed_dt = pd.to_datetime(dt_val, utc=True)
                    ts = int(parsed_dt.timestamp())
                    dt_str = parsed_dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    ts = 0
                    dt_str = str(dt_val)

        candle = {
            "time": ts,
            "datetime": dt_str,
            "open": round(float(row["open"]), 3),
            "high": round(float(row["high"]), 3),
            "low": round(float(row["low"]), 3),
            "close": round(float(row["close"]), 3),
            "ema9": round(float(row["ema9"]), 3) if ("ema9" in row and not pd.isna(row["ema9"])) else None,
            "ema21": round(float(row["ema21"]), 3) if ("ema21" in row and not pd.isna(row["ema21"])) else None,
            "ema50": round(float(row["ema50"]), 3) if ("ema50" in row and not pd.isna(row["ema50"])) else None,
            "ema200": round(float(row["ema200"]), 3) if ("ema200" in row and not pd.isna(row["ema200"])) else None,
            "rsi": round(float(row["rsi14"]), 2) if ("rsi14" in row and not pd.isna(row["rsi14"])) else None,
            "atr": round(float(row["atr14"]), 3) if ("atr14" in row and not pd.isna(row["atr14"])) else None,
            "macd": round(float(row["macd"]), 3) if ("macd" in row and not pd.isna(row["macd"])) else None,
            "macd_signal": round(float(row["macd_signal"]), 3) if ("macd_signal" in row and not pd.isna(row["macd_signal"])) else None,
            "macd_hist": round(float(row["macd_hist"]), 3) if ("macd_hist" in row and not pd.isna(row["macd_hist"])) else None,
        }
        candles.append(candle)

    return candles