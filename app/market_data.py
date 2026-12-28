import os
import time
from typing import Dict, Any, Optional
import requests
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

API_URL = "https://api.twelvedata.com/time_series"
PRICE_API_URL = "https://api.twelvedata.com/price"
BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
BINANCE_PRICE_URL = "https://api.binance.com/api/v3/ticker/price"

# In-memory cache to prevent Twelve Data rate limiting (8 requests/min on free tier)
_CANDLE_CACHE: Dict[str, Dict[str, Any]] = {}
_PRICE_CACHE: Dict[str, Dict[str, Any]] = {}


def _get_binance_candles(symbol: str, api_interval: str, outputsize: int) -> Optional[pd.DataFrame]:
    """Fetch BTC/USD klines from Binance public API (avoids Twelve Data 429 & matches TradingView)."""
    binance_symbol_map = {"BTC/USD": "BTCUSDT", "BTCUSD": "BTCUSDT"}
    b_symbol = binance_symbol_map.get(symbol.upper())
    if not b_symbol:
        return None

    interval_map = {
        "5min": "5m",
        "15min": "15m",
        "1h": "1h",
        "4h": "4h",
        "1day": "1d",
    }
    b_interval = interval_map.get(api_interval)
    if not b_interval:
        return None

    resp = requests.get(
        BINANCE_KLINES_URL,
        params={"symbol": b_symbol, "interval": b_interval, "limit": min(max(outputsize, 30), 1000)},
        timeout=10,
    )
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list) or len(rows) < 20:
        return None

    df = pd.DataFrame(
        [
            {
                "datetime": pd.to_datetime(int(r[0]), unit="ms", utc=True),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
            }
            for r in rows
        ]
    )
    return df.sort_values("datetime").drop_duplicates("datetime").reset_index(drop=True)


def get_live_price_from_twelvedata(symbol: str = "BTC/USD", ttl_seconds: float = 5.0) -> Optional[float]:
    """Fetch latest spot price (Binance public API for BTC/USD, Twelve Data for others)."""
    now = time.time()
    cached = _PRICE_CACHE.get(symbol)
    if cached and (now - cached["timestamp"] < ttl_seconds):
        return cached["price"]

    # Prefer Binance for BTC/USD to avoid Twelve Data 429 rate limits and match TradingView WS
    if symbol.upper() in ("BTC/USD", "BTCUSD"):
        try:
            resp = requests.get(BINANCE_PRICE_URL, params={"symbol": "BTCUSDT"}, timeout=5)
            resp.raise_for_status()
            raw = resp.json().get("price")
            if raw is not None:
                price = float(raw)
                _PRICE_CACHE[symbol] = {"timestamp": now, "price": price}
                return price
        except Exception:
            if cached:
                return cached["price"]

    api_key = os.getenv("TWELVE_DATA_API_KEY")
    if not api_key:
        return cached["price"] if cached else None

    try:
        response = requests.get(
            PRICE_API_URL,
            params={"symbol": symbol, "apikey": api_key},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        raw_price = data.get("price")
        if raw_price is not None:
            price = float(raw_price)
            _PRICE_CACHE[symbol] = {"timestamp": now, "price": price}
            return price
    except Exception:
        if cached:
            return cached["price"]
    return None


def get_gold_candles(
    interval: str = "5min",
    outputsize: int = 100,
    use_cache: bool = True,
    symbol: str = "XAU/USD",
) -> pd.DataFrame:
    """
    Fetch candlestick data from Twelve Data (defaults to XAU/USD, supports BTC/USD etc.).
    Supported intervals: '5min', '15min', '1h', '4h', '1day'.
    Uses an in-memory cache (30-180s TTL depending on timeframe) to prevent API rate limits.
    """
    # Normalize interval
    normalized_interval = interval.lower().strip()
    interval_mapping = {
        "5m": "5min",
        "5min": "5min",
        "15m": "15min",
        "15min": "15min",
        "1h": "1h",
        "4h": "4h",
        "1d": "1day",
        "1day": "1day",
        "daily": "1day",
    }
    api_interval = interval_mapping.get(normalized_interval, normalized_interval)

    cache_key = f"{symbol}_{api_interval}_{outputsize}"
    now = time.time()

    # Determine TTL: shorter for lower timeframe, longer for higher timeframe
    ttl_seconds = 45 if api_interval in ("5min", "15min") else (180 if api_interval in ("4h", "1day") else 120)

    MAX_FALLBACK_STALENESS = 900  # 15 minutes max fallback to prevent day-old candles

    if use_cache and cache_key in _CANDLE_CACHE:
        cached_entry = _CANDLE_CACHE[cache_key]
        if now - cached_entry["timestamp"] < ttl_seconds:
            return cached_entry["data"].copy()

    # Use Binance public klines for BTC/USD (zero Twelve Data quota usage + matches TradingView WS)
    if symbol.upper() in ("BTC/USD", "BTCUSD"):
        try:
            b_df = _get_binance_candles(symbol, api_interval, outputsize)
            if b_df is not None and not b_df.empty:
                _CANDLE_CACHE[cache_key] = {"timestamp": now, "data": b_df.copy()}
                return b_df
        except Exception:
            if cache_key in _CANDLE_CACHE:
                cached_entry = _CANDLE_CACHE[cache_key]
                if now - cached_entry["timestamp"] <= MAX_FALLBACK_STALENESS:
                    return cached_entry["data"].copy()

    api_key = os.getenv("TWELVE_DATA_API_KEY")
    if not api_key:
        # If cache exists and is fresh enough, fallback to it
        if cache_key in _CANDLE_CACHE:
            cached_entry = _CANDLE_CACHE[cache_key]
            if now - cached_entry["timestamp"] <= MAX_FALLBACK_STALENESS:
                return cached_entry["data"].copy()
        raise RuntimeError("Missing TWELVE_DATA_API_KEY in .env")

    try:
        response = requests.get(
            API_URL,
            params={
                "symbol": symbol,
                "interval": api_interval,
                "outputsize": outputsize,
                "timezone": "UTC",
                "apikey": api_key,
            },
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()

        if "values" not in data:
            # If rate-limited or error, fallback to cache ONLY if recent (< 15 mins)
            if cache_key in _CANDLE_CACHE:
                cached_entry = _CANDLE_CACHE[cache_key]
                if now - cached_entry["timestamp"] <= MAX_FALLBACK_STALENESS:
                    return cached_entry["data"].copy()
            raise RuntimeError(data.get("message", "No candle data returned"))

        df = pd.DataFrame(data["values"])

        for column in ["open", "high", "low", "close"]:
            df[column] = pd.to_numeric(df[column], errors="coerce")

        df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce", utc=True)

        df = (
            df.dropna(subset=["datetime", "open", "high", "low", "close"])
            .sort_values("datetime")
            .drop_duplicates("datetime")
            .reset_index(drop=True)
        )

        min_required = 20 if api_interval in ("1day", "4h") else 30
        if len(df) < min_required:
            if cache_key in _CANDLE_CACHE:
                cached_entry = _CANDLE_CACHE[cache_key]
                if now - cached_entry["timestamp"] <= MAX_FALLBACK_STALENESS:
                    return cached_entry["data"].copy()
            raise RuntimeError(f"Not enough valid candles for {api_interval} (got {len(df)})")

        _CANDLE_CACHE[cache_key] = {
            "timestamp": now,
            "data": df.copy(),
        }

        return df

    except Exception as exc:
        # Fallback to cache ONLY if within 15 minutes to avoid returning stale data from previous day
        if cache_key in _CANDLE_CACHE:
            cached_entry = _CANDLE_CACHE[cache_key]
            if now - cached_entry["timestamp"] <= MAX_FALLBACK_STALENESS:
                return cached_entry["data"].copy()
        raise exc