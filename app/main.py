import os
import time
import asyncio
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler

from app.market_data import get_gold_candles, get_live_price_from_twelvedata
from app.indicators import (
    generate_signal,
    generate_multi_timeframe_signal,
    calculate_support_resistance,
    analyze_timeframe_trend,
    format_candles_for_frontend,
)
from app.news_filter import check_news_filter, get_detailed_news_analysis
from app.ai_commentary import get_ai_commentary
from app.risk import calculate_risk_levels, resolve_risk_params
from app.signal_validator import validate_signal
from app.telegram_alert import send_telegram_alert
from app.scheduler import scheduled_analysis, scheduled_btc_analysis, get_latest_analysis
from app.news_fetcher import refresh_news_calendar
from app.mongo_db import save_news_analysis_to_db, get_latest_news_from_db
from app.trade_manager import (
    process_trade_signal,
    load_active_trade,
    reset_active_trade,
    sync_active_position,
)
from app.market_hours import is_market_closed, get_market_status

from app.live_market import market
from pydantic import BaseModel, Field
from app.mt5_bridge import (
    send_order,
    get_account_summary,
    get_open_positions,
    close_position,
    get_mt5_live_tick,
    get_mt5_candles,
    is_mt5_enabled,
)

load_dotenv()

app = FastAPI(
    title="Python Gold Trading Analysis API",
    description="Automated XAU/USD pipeline: Twelve Data -> Python Analysis Engine (EMA, RSI, MACD, ATR, S/R) -> Ollama Local AI (qwen3.5:4b) -> Signal Validation (confidence, SL, TP, risk checks) -> Dashboard & Telegram Alerts.",
    version="2.2.0",
)

# Enable CORS for Next.js frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Background scheduler: one instance per API process
scheduler = BackgroundScheduler(timezone="UTC")


@app.on_event("startup")
def start_background_scheduler():
    # Initial news calendar fetch
    try:
        refresh_news_calendar()
        market.start()
        try:
            detailed = get_detailed_news_analysis()
            save_news_analysis_to_db(detailed)
        except Exception:
            pass
        # Seed recent historical news in MongoDB for previous news comparison
        try:
            from app.news_fetcher import sync_historical_news_events
            sync_historical_news_events(days_back=7)
        except Exception:
            pass
        print("Economic news calendar initialized successfully")
    except Exception as e:
        print(f"Warning: Initial news refresh encountered an issue: {e}")

    # Scheduled analysis job (every 5 minutes)
    scheduler.add_job(
        scheduled_analysis,
        trigger="interval",
        minutes=5,
        id="gold_analysis",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )

    # Scheduled BTC/USD analysis job (every 5 minutes, 24/7)
    scheduler.add_job(
        scheduled_btc_analysis,
        trigger="interval",
        minutes=5,
        id="btc_analysis",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )

    # Scheduled news refresh job (every 30 minutes)
    scheduler.add_job(
        refresh_news_calendar,
        trigger="interval",
        minutes=30,
        id="news_calendar_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    scheduler.start()
    print("Gold analysis, BTC/USD 24/7 analysis, and news schedulers started")

    # Verify Ollama local AI availability in terminal on startup
    ai_enabled = os.getenv("AI_ENABLED", "false").lower() == "true"
    ai_provider = os.getenv("AI_PROVIDER", "ollama").strip().lower()
    ai_base_url = os.getenv("AI_BASE_URL", "http://localhost:11434").rstrip("/")
    ai_model = os.getenv("AI_MODEL", "qwen3.5:4b").strip()
    if not ai_enabled:
        print("[AI] Disabled (set AI_ENABLED=true in .env to enable Ollama)")
    elif ai_provider == "ollama" or "11434" in ai_base_url:
        try:
            import json as _json
            import urllib.request as _urllib_req

            tags_url = ai_base_url.removesuffix("/api/chat").removesuffix("/v1") + "/api/tags"
            with _urllib_req.urlopen(tags_url, timeout=3) as resp:
                tags_data = _json.loads(resp.read().decode("utf-8"))
            models = [m.get("name") for m in tags_data.get("models", [])]
            if ai_model in models:
                print(f"[AI] Ollama RUNNING: {ai_base_url} | model={ai_model} (READY)")
            else:
                print(f"[AI] WARNING: Ollama running at {ai_base_url}, but model '{ai_model}' not found. Available: {models}")
        except Exception as ai_exc:
            print(f"[AI] WARNING: Ollama NOT reachable at {ai_base_url} ({ai_exc})")
    else:
        print(f"[AI] Enabled: provider={ai_provider} | model={ai_model}")


@app.on_event("shutdown")
def stop_background_scheduler():
    market.stop()
    if scheduler.running:
        scheduler.shutdown(wait=False)
        print("Gold analysis scheduler stopped")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "python-gold-trading",
        "version": app.version,
        "ai": {
            "enabled": os.getenv("AI_ENABLED", "false").lower() == "true",
            "provider": os.getenv("AI_PROVIDER", "ollama"),
            "base_url": os.getenv("AI_BASE_URL", "http://localhost:11434"),
            "model": os.getenv("AI_MODEL", "qwen3.5:4b"),
        },
        "scheduler_running": scheduler.running,
        "live_market": {
            "status": market.connection_status,
            "current_price": market.current_price,
            "last_tick_at": market.last_tick_at,
        },
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/market/status")
@app.get("/market/status")
def market_status():
    """Return whether the gold market is currently open or closed (weekends, holidays)."""
    return get_market_status()


_last_streamed_price: Optional[float] = None
_last_streamed_bid: Optional[float] = None
_last_streamed_ask: Optional[float] = None

@app.get("/api/live-price")
def get_live_price(symbol: str = Query("XAU/USD", description="Symbol name, e.g. XAU/USD or BTC/USD")):
    """Fast real-time price snapshot from Twelve Data or MT5 if enabled."""
    global _last_streamed_price, _last_streamed_bid, _last_streamed_ask

    norm_symbol = symbol.strip().upper()
    if norm_symbol != "XAU/USD":
        spot_price = get_live_price_from_twelvedata(norm_symbol)
        if spot_price is None:
            try:
                raw = get_gold_candles(interval="5min", outputsize=5, symbol=norm_symbol)
                if raw is not None and not raw.empty:
                    spot_price = float(raw.iloc[-1]["close"])
            except Exception:
                pass
        return {
            "success": spot_price is not None,
            "symbol": norm_symbol,
            "price": spot_price,
            "bid": spot_price,
            "ask": spot_price,
            "status": "connected" if spot_price is not None else "unavailable",
            "source": "Twelve Data",
            "last_tick_at": datetime.now(timezone.utc).isoformat(),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }
    if is_mt5_enabled():
        mt5_tick = get_mt5_live_tick("XAUUSD")
        if mt5_tick is not None and mt5_tick.get("price"):
            _last_streamed_price = mt5_tick["price"]
            _last_streamed_bid = mt5_tick["bid"]
            _last_streamed_ask = mt5_tick["ask"]
            return {
                "success": True,
                "symbol": "XAU/USD",
                "price": mt5_tick["price"],
                "bid": mt5_tick["bid"],
                "ask": mt5_tick["ask"],
                "status": "connected",
                "source": "MetaTrader 5",
                "last_tick_at": datetime.now(timezone.utc).isoformat(),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }

    # Primary / Fallback: Twelve Data live market price
    if market.current_price is not None:
        _last_streamed_price = market.current_price
        return {
            "success": True,
            "symbol": "XAU/USD",
            "price": market.current_price,
            "bid": _last_streamed_bid or market.current_price,
            "ask": _last_streamed_ask or market.current_price,
            "status": market.connection_status,
            "source": "Twelve Data",
            "last_tick_at": datetime.now(timezone.utc).isoformat(),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

    # If live tick is momentarily empty, use last streamed price or candle close
    current_price = _last_streamed_price
    if current_price is None:
        try:
            if is_mt5_enabled():
                raw = get_mt5_candles("XAUUSD", "5min", 5)
            else:
                raw = get_gold_candles(interval="5min", outputsize=5)
            if raw is not None and not raw.empty:
                current_price = float(raw.iloc[-1]["close"])
                _last_streamed_price = current_price
                _last_streamed_bid = current_price
                _last_streamed_ask = current_price
        except Exception:
            pass

    return {
        "success": True,
        "symbol": "XAU/USD",
        "price": current_price,
        "bid": _last_streamed_bid or current_price,
        "ask": _last_streamed_ask or current_price,
        "status": "connected" if current_price is not None else "connecting",
        "source": "Twelve Data" if not is_mt5_enabled() else ("MetaTrader 5" if _last_streamed_price is not None else "Connecting"),
        "last_tick_at": datetime.now(timezone.utc).isoformat(),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.websocket("/ws/live")
async def websocket_live_market(
    websocket: WebSocket,
    symbol: str = Query("XAU/USD", description="Symbol to stream, e.g. XAU/USD or BTC/USD"),
):
    """
    Real-Time WebSocket Feed for Next.js:
    Streams live XAU/USD or BTC/USD price ticks directly to the frontend chart.
    """
    global _last_streamed_price, _last_streamed_bid, _last_streamed_ask
    await websocket.accept()
    norm_symbol = symbol.strip().upper()
    try:
        if norm_symbol != "XAU/USD":
            last_sym_price: Optional[float] = None
            while True:
                spot = await asyncio.to_thread(get_live_price_from_twelvedata, norm_symbol, 2.0)
                if spot is not None:
                    last_sym_price = spot
                if last_sym_price is not None:
                    ts_now = time.time()
                    await websocket.send_json({
                        "type": "tick",
                        "symbol": norm_symbol,
                        "price": last_sym_price,
                        "bid": last_sym_price,
                        "ask": last_sym_price,
                        "status": "connected",
                        "source": "Twelve Data",
                        "last_tick_at": datetime.now(timezone.utc).isoformat(),
                        "timestamp": ts_now,
                        "time": ts_now,
                    })
                await asyncio.sleep(2.0)

        while True:
            mt5_tick = None
            if is_mt5_enabled():
                mt5_tick = await asyncio.to_thread(get_mt5_live_tick, "XAUUSD")

            if mt5_tick is not None and mt5_tick.get("price"):
                current_price = mt5_tick["price"]
                bid = mt5_tick["bid"]
                ask = mt5_tick["ask"]
                status = "connected"
                source = "MetaTrader 5"
                tick_timestamp = time.time()
                _last_streamed_price = current_price
                _last_streamed_bid = bid
                _last_streamed_ask = ask
            elif market.current_price is not None:
                current_price = market.current_price
                bid = current_price
                ask = current_price
                status = market.connection_status
                source = "Twelve Data"
                tick_timestamp = market.last_tick_at or time.time()
                _last_streamed_price = current_price
            elif _last_streamed_price is not None:
                current_price = _last_streamed_price
                bid = _last_streamed_bid or current_price
                ask = _last_streamed_ask or current_price
                status = "connected"
                source = "Twelve Data" if not is_mt5_enabled() else "MetaTrader 5"
                tick_timestamp = time.time()
            else:
                # Initial startup attempt to get candle close price as baseline
                try:
                    if is_mt5_enabled():
                        raw = await asyncio.to_thread(get_mt5_candles, "XAUUSD", "5min", 5)
                    else:
                        raw = await asyncio.to_thread(get_gold_candles, "5min", 5)
                    if raw is not None and not raw.empty:
                        current_price = float(raw.iloc[-1]["close"])
                        bid = current_price
                        ask = current_price
                        status = "connected"
                        source = "Twelve Data" if not is_mt5_enabled() else "MetaTrader 5"
                        tick_timestamp = time.time()
                        _last_streamed_price = current_price
                        _last_streamed_bid = bid
                        _last_streamed_ask = ask
                    else:
                        current_price = None
                except Exception:
                    current_price = None

            if current_price is not None:
                await websocket.send_json({
                    "type": "tick",
                    "symbol": "XAU/USD",
                    "price": current_price,
                    "bid": bid,
                    "ask": ask,
                    "status": status,
                    "source": source,
                    "last_tick_at": datetime.now(timezone.utc).isoformat(),
                    "timestamp": tick_timestamp,
                    "time": tick_timestamp,
                })
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass


@app.get("/api/candles")
@app.get("/api/v1/candles")
def get_candles_for_nextjs(
    symbol: str = Query("XAU/USD", description="Symbol name, default XAU/USD"),
    interval: str = Query("5min", description="Timeframe interval: 5min, 15min, 1h, 4h, 1day"),
    limit: int = Query(100, ge=1, le=5000, description="Number of recent candlestick records, default 100"),
    include_indicators: bool = Query(True, description="Include EMA9, EMA21, EMA50, RSI14, ATR14 overlays"),
):
    """
    Real-Time Candlestick Endpoint for Next.js Frontend:
    Uses MT5 terminal candles if connected so the chart price matches MT5 execution 100%.
    Falls back to LiveGoldMarket WebSocket and Twelve Data.
    """
    # 1. Try real-time candles from connected MT5 terminal first (if MT5 enabled and XAU/USD)
    norm_symbol = symbol.strip().upper()
    if norm_symbol != "XAU/USD":
        try:
            raw_candles = get_gold_candles(interval=interval, outputsize=max(limit + 50, 100), symbol=norm_symbol)
            if include_indicators:
                candles_data = format_candles_for_frontend(raw_candles, limit=limit)
            else:
                recent = raw_candles.tail(limit).copy()
                recent["datetime"] = recent["datetime"].astype(str)
                candles_data = recent.to_dict(orient="records")

            current_price = get_live_price_from_twelvedata(norm_symbol)
            if current_price is None and len(raw_candles) > 0:
                current_price = float(raw_candles.iloc[-1]["close"])

            return {
                "success": True,
                "symbol": norm_symbol,
                "interval": interval,
                "count": len(candles_data),
                "current_price": current_price,
                "connection_status": "connected",
                "source": "Twelve Data",
                "candles": candles_data,
            }
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Unable to retrieve {norm_symbol} candles: {exc}",
            )

    if is_mt5_enabled():
        try:
            mt5_df = get_mt5_candles(symbol=symbol, interval=interval, limit=limit)
            if mt5_df is not None and len(mt5_df) > 0:
                if include_indicators:
                    candles_data = format_candles_for_frontend(mt5_df, limit=limit)
                else:
                    recent = mt5_df.tail(limit).copy()
                    recent["datetime"] = recent["datetime"].astype(str)
                    candles_data = recent.to_dict(orient="records")

                current_price = float(mt5_df.iloc[-1]["close"]) if len(mt5_df) > 0 else None
                return {
                    "success": True,
                    "symbol": symbol,
                    "interval": interval,
                    "count": len(candles_data),
                    "current_price": current_price,
                    "connection_status": "connected",
                    "source": "MetaTrader 5",
                    "candles": candles_data,
                }
        except Exception:
            pass

    try:
        # Prefer live real-time market with in-memory WebSocket ticks
        result = market.get_candles(interval=interval, limit=limit)
        return result
    except Exception as exc:
        # Fallback to REST API if WebSocket market is initializing or temporarily busy
        try:
            raw_candles = get_gold_candles(interval=interval, outputsize=max(limit + 50, 100))
            if include_indicators:
                candles_data = format_candles_for_frontend(raw_candles, limit=limit)
            else:
                recent = raw_candles.tail(limit).copy()
                recent["datetime"] = recent["datetime"].astype(str)
                candles_data = recent.to_dict(orient="records")

            current_price = float(raw_candles.iloc[-1]["close"]) if len(raw_candles) > 0 else None

            return {
                "success": True,
                "symbol": symbol,
                "interval": interval,
                "count": len(candles_data),
                "current_price": current_price,
                "connection_status": market.connection_status,
                "source": "Twelve Data",
                "candles": candles_data,
            }
        except Exception as fb_exc:
            raise HTTPException(
                status_code=502,
                detail=f"Unable to retrieve candles: {exc} | {fb_exc}",
            )


@app.get("/api/chart-data")
def get_chart_data_for_nextjs(
    interval: str = Query("5min", description="Entry timeframe: 5min or 15min"),
    analysis_timeframe: str = Query("1h", description="Macro trend & S&R timeframe: 1h, 4h, or 1day"),
    limit: int = Query(100, ge=1, le=500, description="Number of candlestick records, default 100"),
):
    """
    Unified Charting Endpoint for Next.js:
    Returns both candlestick history and active chart overlay levels (SL, TP, S&R, Pivot).
    """
    try:
        entry_candles = get_gold_candles(interval=interval, outputsize=max(limit + 50, 100))
        m15_candles = None
        htf_candles = None
        h4_candles = None
        try:
            m15_candles = entry_candles if interval in ("15min", "15m") else get_gold_candles(interval="15min", outputsize=100)
        except Exception:
            pass
        try:
            htf_candles = get_gold_candles(interval=analysis_timeframe, outputsize=100)
        except Exception:
            pass
        try:
            h4_candles = htf_candles if analysis_timeframe == "4h" else get_gold_candles(interval="4h", outputsize=100)
        except Exception:
            pass

        analysis = generate_multi_timeframe_signal(
            entry_df=entry_candles,
            htf_df=htf_candles,
            entry_tf=interval,
            htf_tf=analysis_timeframe,
            m15_df=m15_candles,
            h4_df=h4_candles,
        )

        news = check_news_filter()
        sr_levels = analysis.get("support_resistance", {})
        price = analysis.get("price")
        raw_signal = analysis.get("signal", "WAIT")
        final_signal = "WAIT" if not news.get("allowed", False) else raw_signal

        risk_calc = calculate_risk_levels(
            signal=raw_signal if raw_signal in ("BUY", "SELL") else None,
            price=price,
            atr=analysis.get("technical_indicators", {}).get("atr14"),
            support_resistance=sr_levels,
        )

        trade_exec = process_trade_signal(
            current_price=price,
            signal=final_signal,
            sl=risk_calc.get("sl") if risk_calc else None,
            tp=risk_calc.get("tp") if risk_calc else None,
            reason=analysis.get("reason", ""),
            timeframe=interval,
            candles_df=entry_candles,
        )

        try:
            live_res = market.get_candles(interval=interval, limit=limit)
            chart_candles = live_res.get("candles", [])
            if market.current_price:
                price = market.current_price
        except Exception:
            chart_candles = format_candles_for_frontend(entry_candles, limit=limit)

        return {
            "success": True,
            "symbol": "XAU/USD",
            "interval": interval,
            "analysis_timeframe": analysis_timeframe,
            "current_price": price,
            "connection_status": market.connection_status,
            "last_tick_at": market.last_tick_at,
            "signal": final_signal,
            "action": trade_exec.get("action"),
            "trade_status": trade_exec.get("trade_status"),
            "take_profit": trade_exec.get("tp"),
            "stop_loss": trade_exec.get("sl"),
            "chart_levels": {
                "entry_price": trade_exec.get("entry_price", price),
                "take_profit": trade_exec.get("tp"),
                "stop_loss": trade_exec.get("sl"),
                "pivot_point": sr_levels.get("pivot_point"),
                "nearest_support": sr_levels.get("nearest_support"),
                "nearest_resistance": sr_levels.get("nearest_resistance"),
                "support_levels": [
                    sr_levels.get("classic", {}).get("s1"),
                    sr_levels.get("classic", {}).get("s2"),
                    sr_levels.get("classic", {}).get("s3"),
                ],
                "resistance_levels": [
                    sr_levels.get("classic", {}).get("r1"),
                    sr_levels.get("classic", {}).get("r2"),
                    sr_levels.get("classic", {}).get("r3"),
                ],
            },
            "active_position": trade_exec.get("active_position"),
            "candles_count": len(chart_candles),
            "candles": chart_candles,
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Unable to retrieve chart data for Next.js: {exc}",
        )


@app.get("/market-data/gold")
def gold_market_data(
    interval: str = Query("5min", description="Timeframe interval: 5min, 15min, 1h, 4h, 1day"),
    limit: int = Query(60, ge=1, le=200, description="Number of recent candles to return"),
    include_indicators: bool = Query(True, description="Include indicator overlays (EMA9, EMA21, EMA50, RSI, ATR)"),
):
    try:
        candles = get_gold_candles(interval=interval, outputsize=max(limit + 50, 100))

        if include_indicators:
            formatted_candles = format_candles_for_frontend(candles, limit=limit)
        else:
            recent = candles.tail(limit).copy()
            recent["datetime"] = recent["datetime"].astype(str)
            formatted_candles = recent.to_dict(orient="records")

        return {
            "symbol": "XAU/USD",
            "interval": interval,
            "count": len(formatted_candles),
            "candles": formatted_candles,
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Unable to retrieve valid gold market data: {exc}",
        )


@app.get("/analysis/gold")
def gold_analysis(
    analysis_timeframe: str = Query(
        "1h",
        regex="^(1h|4h|1day|1d)$",
        description="Higher Timeframe for macro trend and Support/Resistance: 1h, 4h, or 1day",
    ),
    entry_timeframe: str = Query(
        "5min",
        regex="^(5min|15min|5m|15m)$",
        description="Entry Timeframe for micro trigger: 5min or 15min",
    ),
):
    """
    Comprehensive Gold (XAU/USD) Analysis with Duplicate Entry Protection:
    - Multi-timeframe analysis (HTF: 1H, 4H, 1D; Entry LTF: 5min or 15min)
    - Full Support & Resistance levels (Pivot Points P, R1-R3, S1-S3, Swing Highs/Lows, Nearest S&R)
    - Auto Trade Setup with confirmed Take Profit (TP, TP1-TP3) and Stop Loss (SL)
    - Duplicate Entry Protection: If a position is active, it prevents duplicate entries and reports HOLD
    - Mandatory Confirmed SL & TP: Entries are blocked if SL or TP are missing
    - Economic News Analysis with real-time volatility notes and safety filter
    - Clear JSON formatted message return
    """
    try:
        # 1. Fetch Entry Timeframe candles
        entry_candles = get_gold_candles(interval=entry_timeframe, outputsize=100)

        # 2. Fetch 15m, 1H, and 4H candles for strict 4-timeframe confluence
        m15_candles = None
        htf_candles = None
        h4_candles = None
        try:
            m15_candles = entry_candles if entry_timeframe in ("15min", "15m") else get_gold_candles(interval="15min", outputsize=100)
        except Exception as e:
            print(f"Warning: could not fetch 15min candles: {e}")
        try:
            htf_candles = get_gold_candles(interval=analysis_timeframe, outputsize=100)
        except Exception as e:
            print(f"Warning: could not fetch {analysis_timeframe} candles: {e}")
        try:
            h4_candles = htf_candles if analysis_timeframe == "4h" else get_gold_candles(interval="4h", outputsize=100)
        except Exception as e:
            print(f"Warning: could not fetch 4h candles: {e}")

        # 3. Generate multi-timeframe technical analysis with S&R and setup
        analysis = generate_multi_timeframe_signal(
            entry_df=entry_candles,
            htf_df=htf_candles,
            entry_tf=entry_timeframe,
            htf_tf=analysis_timeframe,
            m15_df=m15_candles,
            h4_df=h4_candles,
        )

        # 4. Check Economic News calendar & news analysis
        news = check_news_filter()
        news_analysis = news.get("news_analysis")

        raw_signal = analysis.get("signal", "WAIT")
        raw_reason = analysis.get("reason", "No valid technical signal")
        price = analysis.get("price")
        sr_levels = analysis.get("support_resistance", {})
        technical_setup = analysis.get("setup")
        has_setup = analysis.get("has_setup", False)

        final_signal = raw_signal
        final_reason = raw_reason

        # News / Risk filter has top execution priority
        news_blocked = not news.get("allowed", False)
        if news_blocked:
            final_signal = "WAIT"
            final_reason = f"Execution blocked by news filter: {news.get('reason')}"

        # 5. Ollama Local AI interpretation (qwen3.5:4b) — also suggests safe dynamic risk config
        ai = get_ai_commentary(analysis, news_analysis)
        risk_params = resolve_risk_params(ai)

        # 6. Calculate SL and TP levels using AI-calibrated params (or .env fallback)
        risk_calc = calculate_risk_levels(
            signal=raw_signal if raw_signal in ("BUY", "SELL") else None,
            price=price,
            atr=analysis.get("technical_indicators", {}).get("atr14"),
            risk_reward=risk_params["risk_reward"],
            atr_multiplier=risk_params["atr_multiplier"],
            support_resistance=sr_levels,
            min_sl_risk=risk_params["min_sl_risk"],
            max_sl_risk=risk_params["max_sl_risk"],
        )

        potential_sl = risk_calc.get("sl") if risk_calc else (technical_setup.get("sl") if technical_setup else None)
        potential_tp = risk_calc.get("tp") if risk_calc else (technical_setup.get("tp") if technical_setup else None)

        # 6. Execute Trade Guard: Prevent duplicate entry and require confirmed SL/TP
        trade_exec = process_trade_signal(
            current_price=price,
            signal=final_signal,
            sl=potential_sl,
            tp=potential_tp,
            reason=final_reason,
            timeframe=entry_timeframe,
            candles_df=entry_candles,
        )

        trade_action = trade_exec.get("action", "")
        trade_status = trade_exec.get("trade_status", "")
        is_closed = trade_action in ("CLOSE_SL", "CLOSE_TP", "CLOSE_INVALID", "CLOSE_OFFLINE") or trade_status in ("CLOSED_SL", "CLOSED_TP", "CLOSED_INVALID", "CLOSED_OFFLINE")

        if is_closed and not trade_exec.get("is_new_entry"):
            final_signal = "WAIT"
            effective_sl = None
            effective_tp = None
            setup_data = None
            has_setup = False
        else:
            effective_sl = trade_exec.get("sl", potential_sl)
            effective_tp = trade_exec.get("tp", potential_tp)

            # Build auto setup structure
            setup_data = None
            if technical_setup or risk_calc:
                base_setup = technical_setup or {}
                setup_status = "PENDING_NEWS_CLEARANCE" if news_blocked else trade_exec.get("trade_status", "ACTIVE")

            setup_uid = (trade_exec.get("active_position") or {}).get("id") or f"setup_{datetime.now(timezone.utc).isoformat()}_{raw_signal}"
            setup_data = {
                "id": setup_uid,
                "setup_id": setup_uid,
                "status": setup_status,
                "direction": raw_signal,
                "entry_price": trade_exec.get("entry_price", price),
                "stop_loss": effective_sl,
                "take_profit": effective_tp,
                "sl": effective_sl,
                "tp": effective_tp,
                "tp1": risk_calc.get("tp1") if risk_calc else base_setup.get("tp1"),
                "tp2": risk_calc.get("tp2") if risk_calc else base_setup.get("tp2"),
                "tp3": risk_calc.get("tp3") if risk_calc else base_setup.get("tp3"),
                "risk_reward_ratio": risk_calc.get("risk_reward_ratio", 1.5) if risk_calc else 1.5,
                "risk_distance": risk_calc.get("sl_distance") if risk_calc else base_setup.get("risk_distance"),
                "reward_distance": risk_calc.get("tp_distance") if risk_calc else base_setup.get("reward_distance"),
                "confidence": base_setup.get("confidence", "MEDIUM"),
                "reasons": base_setup.get("reasons", [raw_reason]),
            }

            if news_blocked:
                setup_data["news_restriction"] = f"Trade setup is technically ready ({raw_signal}), but entry is delayed until high-impact news window clears."

        # 7. Signal Validation (confidence calibration, SL/TP & risk checks)
        base_confidence = (technical_setup or {}).get("confidence", "LOW")
        gold_market_closed, _ = is_market_closed()
        validation = validate_signal(
            raw_signal=raw_signal,
            final_signal=final_signal,
            price=price,
            risk_levels=risk_calc,
            news_filter=news,
            ai_analysis=ai,
            technical_indicators=analysis.get("technical_indicators"),
            market_closed=gold_market_closed,
            duplicate_prevented=bool(trade_exec.get("duplicate_prevented")),
            base_confidence=base_confidence,
        )
        if setup_data is not None:
            setup_data["confidence"] = validation["confidence_label"]
            setup_data["confidence_score"] = validation["confidence_score"]

        payload = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "symbol": "XAU/USD",
            "version": app.version,
            "price": price,
            "current_price": price,
            "action": trade_exec.get("action"),
            "signal": final_signal,
            "is_new_entry": trade_exec.get("is_new_entry"),
            "duplicate_prevented": trade_exec.get("duplicate_prevented"),
            "trade_status": trade_exec.get("trade_status"),
            "message": trade_exec.get("message"),
            "reason": final_reason or trade_exec.get("message") or "Analysis completed",
            "has_setup": has_setup,
            "take_profit": effective_tp,
            "stop_loss": effective_sl,
            "tp": effective_tp,
            "sl": effective_sl,
            "active_position": trade_exec.get("active_position"),
            "setup": setup_data,
            "support_resistance": sr_levels,
            "multi_timeframe": {
                "analysis_timeframe": analysis_timeframe,
                "h4_trend": (analysis.get("timeframe_analysis", {}).get("4h") or {}).get("trend"),
                "h4_rsi": (analysis.get("timeframe_analysis", {}).get("4h") or {}).get("rsi14"),
                "htf_trend": analysis.get("higher_timeframe_analysis", {}).get("trend"),
                "htf_rsi": analysis.get("higher_timeframe_analysis", {}).get("rsi14"),
                "m15_trend": (analysis.get("timeframe_analysis", {}).get("15min") or {}).get("trend"),
                "m15_rsi": (analysis.get("timeframe_analysis", {}).get("15min") or {}).get("rsi14"),
                "entry_timeframe": entry_timeframe,
                "ltf_signal": raw_signal,
                "timeframe_aligned": raw_signal != "WAIT" and (raw_signal in analysis.get("higher_timeframe_analysis", {}).get("trend", "")),
            },
            "technical_indicators": analysis.get("technical_indicators"),
            "news_filter": news,
            "news_analysis": news_analysis,
            "risk_levels": risk_calc,
            "risk_config": risk_params,
            "ai_analysis": ai,
            "signal_validation": validation,
            "pipeline_flow": [
                "Market Data Provider (Twelve Data)",
                "Python Analysis Engine (EMA, RSI, MACD, ATR, S/R)",
                f"Ollama Local AI ({ai.get('model') or os.getenv('AI_MODEL', 'qwen3.5:4b')})",
                "Signal Validation (Confidence, SL, TP, Risk checks)",
                "Dashboard & Telegram Alerts",
            ],
            "trading_mode": "analysis_only",
            "real_orders_enabled": False,
        }

        if payload.get("is_new_entry") or (payload.get("signal") in ("BUY", "SELL") and payload.get("has_setup") and not payload.get("duplicate_prevented")):
            try:
                payload["telegram_alert"] = send_telegram_alert(payload)
            except Exception:
                pass

        # Store every analysis result in MongoDB; BUY/SELL signals are also stored in 'signals' collection
        try:
            from app.mongo_db import save_analysis, save_signal_to_db
            analysis_id = save_analysis(payload)
            if payload.get("signal") in ("BUY", "SELL"):
                save_signal_to_db(payload, analysis_id=analysis_id)
        except Exception:
            pass

        return payload

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Analysis failed; no trade should be placed: {exc}",
        )


@app.get("/api/analysis/btc")
@app.get("/analysis/btc")
def btc_analysis(
    analysis_timeframe: str = Query(
        "1h",
        regex="^(1h|4h|1day|1d)$",
        description="Higher Timeframe for macro trend and Support/Resistance: 1h, 4h, or 1day",
    ),
    entry_timeframe: str = Query(
        "5min",
        regex="^(5min|15min|5m|15m)$",
        description="Entry Timeframe for micro trigger: 5min or 15min",
    ),
):
    """
    Comprehensive Bitcoin (BTC/USD) Analysis Pipeline:
    Twelve Data BTC/USD -> Python Analysis Engine -> Ollama Local AI (qwen3.5:4b) -> Signal Validation.
    """
    try:
        entry_candles = get_gold_candles(interval=entry_timeframe, outputsize=100, symbol="BTC/USD")
        m15_candles = None
        htf_candles = None
        h4_candles = None
        try:
            m15_candles = entry_candles if entry_timeframe in ("15min", "15m") else get_gold_candles(interval="15min", outputsize=100, symbol="BTC/USD")
        except Exception:
            pass
        try:
            htf_candles = get_gold_candles(interval=analysis_timeframe, outputsize=100, symbol="BTC/USD")
        except Exception:
            pass
        try:
            h4_candles = htf_candles if analysis_timeframe == "4h" else get_gold_candles(interval="4h", outputsize=100, symbol="BTC/USD")
        except Exception:
            pass

        analysis = generate_multi_timeframe_signal(
            entry_df=entry_candles,
            htf_df=htf_candles,
            entry_tf=entry_timeframe,
            htf_tf=analysis_timeframe,
            m15_df=m15_candles,
            h4_df=h4_candles,
        )

        live_spot = get_live_price_from_twelvedata("BTC/USD")
        price = live_spot if live_spot is not None else analysis.get("price")
        sr_levels = analysis.get("support_resistance", {})
        raw_signal = analysis.get("signal", "WAIT")
        raw_reason = analysis.get("reason", "No valid technical signal")

        news = check_news_filter()
        news_analysis = news.get("news_analysis")
        news_blocked = not news.get("allowed", False)
        final_signal = "WAIT" if news_blocked else raw_signal
        final_reason = f"Execution blocked by news filter: {news.get('reason')}" if news_blocked else raw_reason

        # Run Ollama Local AI (with BTC/USD symbol context)
        btc_analysis_ctx = dict(analysis)
        btc_analysis_ctx["symbol"] = "BTC/USD"
        ai = get_ai_commentary(btc_analysis_ctx, news_analysis)
        risk_params = resolve_risk_params(ai)

        # BTC/USD moves in larger dollar increments than Gold; scale SL bounds by ATR
        atr = float(analysis.get("technical_indicators", {}).get("atr14") or 100.0)
        btc_min_sl = max(25.0, round(atr * 0.8, 2))
        btc_max_sl = max(btc_min_sl * 2.0, round(atr * 3.5, 2))

        risk_calc = calculate_risk_levels(
            signal=raw_signal if raw_signal in ("BUY", "SELL") else None,
            price=price,
            atr=atr,
            risk_reward=risk_params["risk_reward"],
            atr_multiplier=risk_params["atr_multiplier"],
            support_resistance=sr_levels,
            min_sl_risk=btc_min_sl,
            max_sl_risk=btc_max_sl,
        )

        base_confidence = (analysis.get("setup") or {}).get("confidence", "LOW")
        validation = validate_signal(
            raw_signal=raw_signal,
            final_signal=final_signal,
            price=price,
            risk_levels=risk_calc,
            news_filter=news,
            ai_analysis=ai,
            technical_indicators=analysis.get("technical_indicators"),
            market_closed=False,  # Crypto trades 24/7
            duplicate_prevented=False,
            base_confidence=base_confidence,
        )

        payload = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "symbol": "BTC/USD",
            "version": app.version,
            "price": price,
            "current_price": price,
            "signal": final_signal,
            "reason": final_reason,
            "has_setup": bool(raw_signal in ("BUY", "SELL") and risk_calc),
            "take_profit": risk_calc.get("tp") if risk_calc else None,
            "stop_loss": risk_calc.get("sl") if risk_calc else None,
            "tp": risk_calc.get("tp") if risk_calc else None,
            "sl": risk_calc.get("sl") if risk_calc else None,
            "support_resistance": sr_levels,
            "multi_timeframe": {
                "analysis_timeframe": analysis_timeframe,
                "h4_trend": (analysis.get("timeframe_analysis", {}).get("4h") or {}).get("trend"),
                "h4_rsi": (analysis.get("timeframe_analysis", {}).get("4h") or {}).get("rsi14"),
                "htf_trend": analysis.get("higher_timeframe_analysis", {}).get("trend"),
                "htf_rsi": analysis.get("higher_timeframe_analysis", {}).get("rsi14"),
                "m15_trend": (analysis.get("timeframe_analysis", {}).get("15min") or {}).get("trend"),
                "m15_rsi": (analysis.get("timeframe_analysis", {}).get("15min") or {}).get("rsi14"),
                "entry_timeframe": entry_timeframe,
                "ltf_signal": raw_signal,
            },
            "technical_indicators": analysis.get("technical_indicators"),
            "news_filter": news,
            "news_analysis": news_analysis,
            "risk_levels": risk_calc,
            "risk_config": risk_params,
            "ai_analysis": ai,
            "signal_validation": validation,
            "trading_mode": "analysis_only",
            "real_orders_enabled": False,
        }

        if validation.get("approved") or final_signal in ("BUY", "SELL"):
            try:
                payload["telegram_alert"] = send_telegram_alert(payload)
            except Exception:
                pass

        # Store every BTC/USD analysis result in MongoDB; BUY/SELL signals are also stored in 'signals' collection
        try:
            from app.mongo_db import save_analysis, save_signal_to_db
            analysis_id = save_analysis(payload)
            if payload.get("signal") in ("BUY", "SELL"):
                save_signal_to_db(payload, analysis_id=analysis_id)
        except Exception:
            pass

        return payload
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"BTC/USD analysis failed: {exc}",
        )


@app.get("/api/trades/active")
@app.get("/trades/active")
def get_active_position():
    """Retrieve the currently open trade position, entry details, and active SL/TP."""
    # 1. Audit active position with current market price & historical candles
    sync_result = sync_active_position()
    trade = sync_result.get("position")
    latest = get_latest_analysis()
    
    # If active trade is confirmed open and not hit SL/TP
    if sync_result.get("active") and trade and trade.get("status") == "OPEN":
        direction = trade.get("direction", "BUY").upper()
        entry_price = float(trade["entry_price"])
        raw_sl = trade.get("stop_loss") or trade.get("sl")
        raw_tp = trade.get("take_profit") or trade.get("tp")

        # Setup cannot hold if SL or TP is hidden
        if raw_sl is None or raw_tp is None:
            reset_active_trade()
            return {
                "status": "FLAT",
                "active": False,
                "message": "Closed position: Stop Loss or Take Profit was missing/hidden.",
                "position": None,
                "setup": None,
            }

        trade_sl = float(raw_sl)
        trade_tp = float(raw_tp)
        actual_risk = max(abs(entry_price - trade_sl), 0.5)

        tp1 = trade.get("tp1")
        tp2 = trade.get("tp2") or trade_tp
        tp3 = trade.get("tp3")

        # Validate order consistency:
        # BUY: entry < tp1 < tp2 < tp3
        # SELL: entry > tp1 > tp2 > tp3
        is_consistent = False
        if tp1 is not None and tp2 is not None and tp3 is not None:
            if direction == "BUY" and entry_price < tp1 < tp2 < tp3:
                is_consistent = True
            elif direction == "SELL" and entry_price > tp1 > tp2 > tp3:
                is_consistent = True

        if not is_consistent:
            if direction == "BUY":
                tp1 = round(entry_price + (actual_risk * 1.0), 3)
                tp2 = round(trade_tp, 3) if trade_tp > tp1 else round(entry_price + (actual_risk * 1.5), 3)
                tp3 = round(max(entry_price + (actual_risk * 2.5), tp2 + (actual_risk * 0.5)), 3)
            else:
                tp1 = round(entry_price - (actual_risk * 1.0), 3)
                tp2 = round(trade_tp, 3) if trade_tp < tp1 else round(entry_price - (actual_risk * 1.5), 3)
                tp3 = round(min(entry_price - (actual_risk * 2.5), tp2 - (actual_risk * 0.5)), 3)

            trade["tp1"] = tp1
            trade["tp2"] = tp2
            trade["tp3"] = tp3

        setup = {
            "direction": direction,
            "entry_price": entry_price,
            "stop_loss": trade_sl,
            "take_profit": trade_tp,
            "sl": trade_sl,
            "tp": trade_tp,
            "tp1": tp1,
            "tp2": tp2,
            "tp3": tp3,
            "status": "OPEN",
            "reason": trade.get("entry_reason", ""),
        }
        trade_with_tps = dict(trade)
        trade_with_tps["tp1"] = tp1
        trade_with_tps["tp2"] = tp2
        trade_with_tps["tp3"] = tp3

        return {
            "status": "ACTIVE_POSITION",
            "active": True,
            "message": f"Active {direction} position open from {entry_price}",
            "position": trade_with_tps,
            "setup": setup,
        }

    # 2. Check sync result or latest analysis: if trade was closed by SL/TP, ensure setup is completely hidden
    if not sync_result.get("active") and sync_result.get("exec_result"):
        exec_res = sync_result["exec_result"]
        action = exec_res.get("action", "")
        trade_status = exec_res.get("trade_status", "")
        if action in ("CLOSE_SL", "CLOSE_TP") or trade_status in ("CLOSED_SL", "CLOSED_TP"):
            return {
                "status": "FLAT",
                "active": False,
                "message": exec_res.get("message", "Position closed on SL/TP"),
                "position": None,
                "setup": None,
            }

    if latest:
        action = latest.get("action", "")
        trade_status = latest.get("trade_status", "")
        if action in ("CLOSE_SL", "CLOSE_TP") or trade_status in ("CLOSED_SL", "CLOSED_TP"):
            return {
                "status": "FLAT",
                "active": False,
                "message": latest.get("message", "Position closed on SL/TP"),
                "position": None,
                "setup": None,
            }

        # Only return setup if it's a confirmed new entry and not closed
        latest_setup = latest.get("setup")
        if latest_setup and latest.get("is_new_entry"):
            status_str = latest_setup.get("status", "")
            if status_str not in ("CLOSED_SL", "CLOSED_TP", "CLOSED", "FLAT"):
                return {
                    "status": "ACTIVE_SETUP",
                    "active": True,
                    "message": f"Confirmed {latest_setup.get('direction')} setup at {latest_setup.get('entry_price')}",
                    "position": None,
                    "setup": latest_setup,
                }

    return {
        "status": "FLAT",
        "active": False,
        "message": "No active position currently open. Waiting for new setup.",
        "position": None,
        "setup": None,
    }


@app.post("/api/trades/reset")
@app.post("/trades/reset")
def reset_position():
    """Emergency reset to close/clear the active position state."""
    return reset_active_trade()



class OrderRequest(BaseModel):
    action: str = Field(..., description="BUY or SELL")
    volume: float = Field(default=0.01, description="Lot size, e.g. 0.01")
    symbol: str = Field(default="XAUUSD", description="Symbol, e.g. XAUUSD")
    price: Optional[float] = Field(default=None, description="Expected chart price")
    max_slippage: Optional[float] = Field(default=2.0, description="Max allowed difference between chart and MT5 in USD")
    sl: Optional[float] = Field(default=None, description="Stop Loss price")
    tp: Optional[float] = Field(default=None, description="Take Profit price")
    comment: Optional[str] = Field(default="GoldPilot Web Order", description="Order comment")


@app.post("/api/trades/order")
@app.post("/trades/order")
def execute_trade_order(req: OrderRequest):
    """Execute a real-time BUY or SELL order directly in MetaTrader 5."""
    result = send_order(
        action=req.action,
        volume=req.volume,
        symbol=req.symbol,
        expected_price=req.price,
        max_slippage=req.max_slippage or 2.0,
        sl=req.sl,
        tp=req.tp,
        comment=req.comment or "GoldPilot Web Order",
    )
    if not result.get("success"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error", "Order failed to execute in MT5"),
        )
    return result


@app.get("/api/trades/account")
@app.get("/trades/account")
def get_mt5_account():
    """Get connected MT5 account balance, equity, and status."""
    return get_account_summary()


@app.get("/api/trades/positions")
@app.get("/trades/positions")
def get_mt5_positions(symbol: str = ""):
    """Get open MT5 positions."""
    return {"positions": get_open_positions(symbol)}


class ClosePositionRequest(BaseModel):
    ticket: Optional[int] = Field(default=None, description="Position ticket number")
    symbol: Optional[str] = Field(default="XAUUSD", description="Symbol to close positions for")
    side: Optional[str] = Field(default=None, description="Optional side to close: BUY, SELL, or ALL")


@app.post("/api/trades/close")
@app.post("/trades/close")
def close_trade_position(req: ClosePositionRequest):
    """Close an open position, by ticket, side, or all positions for symbol in MetaTrader 5."""
    result = close_position(ticket=req.ticket, symbol=req.symbol or "", side=req.side)
    if not result.get("success"):
        raise HTTPException(
            status_code=400,
            detail=result.get("error") or result.get("message", "Failed to close position"),
        )
    reset_active_trade()
    return result



@app.get("/analysis/gold/multi-timeframe")
def gold_multi_timeframe_overview():
    """
    Overview across all key timeframes: 1Day, 4Hour, 1Hour, 15Min, 5Min.
    Shows global macro trend, key S&R levels, and setups on both 5min and 15min.
    """
    try:
        df_1d = get_gold_candles(interval="1day", outputsize=50)
        df_4h = get_gold_candles(interval="4h", outputsize=50)
        df_1h = get_gold_candles(interval="1h", outputsize=50)
        df_15m = get_gold_candles(interval="15min", outputsize=50)
        df_5m = get_gold_candles(interval="5min", outputsize=50)

        # Macro Support & Resistance from Daily and 4H
        sr_macro = calculate_support_resistance(df_1h, df_1d)

        # Timeframe trends
        trend_1d = analyze_timeframe_trend(df_1d, "1day")
        trend_4h = analyze_timeframe_trend(df_4h, "4h")
        trend_1h = analyze_timeframe_trend(df_1h, "1h")

        # Setups for 5m and 15m using full 4H + 1H + 15m confluence
        setup_5m = generate_multi_timeframe_signal(df_5m, df_1h, entry_tf="5min", htf_tf="1h", m15_df=df_15m, h4_df=df_4h)
        setup_15m = generate_multi_timeframe_signal(df_15m, df_4h, entry_tf="15min", htf_tf="4h", m15_df=df_15m, h4_df=df_4h)

        # News analysis
        news = check_news_filter()

        return {
            "symbol": "XAU/USD",
            "current_price": float(df_5m.iloc[-1]["close"]),
            "timeframe_trends": {
                "1day": trend_1d.get("trend"),
                "4h": trend_4h.get("trend"),
                "1h": trend_1h.get("trend"),
            },
            "support_resistance": sr_macro,
            "entry_5min": {
                "signal": setup_5m.get("signal"),
                "has_setup": setup_5m.get("has_setup"),
                "tp": setup_5m.get("tp"),
                "sl": setup_5m.get("sl"),
                "setup": setup_5m.get("setup"),
            },
            "entry_15min": {
                "signal": setup_15m.get("signal"),
                "has_setup": setup_15m.get("has_setup"),
                "tp": setup_15m.get("tp"),
                "sl": setup_15m.get("sl"),
                "setup": setup_15m.get("setup"),
            },
            "news_analysis": news.get("news_analysis"),
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Multi-timeframe overview failed: {exc}",
        )


@app.get("/api/news/btc")
@app.get("/news/btc")
def btc_news_endpoint(limit: int = Query(20, ge=5, le=50)):
    """Retrieve live Bitcoin / crypto news headlines with sentiment tags plus USD macro catalysts affecting BTC/USD."""
    import requests as _requests

    bullish_kw = (
        "etf inflow", "inflows", "rally", "surge", "bull", "ath", "all-time high",
        "adoption", "approval", "approved", "accumulate", "buying", "breakout",
        "rate cut", "dovish", "upgrade", "institutional", "gains", "soars",
    )
    bearish_kw = (
        "outflow", "outflows", "crash", "plunge", "bear", "ban", "hack", "exploit",
        "lawsuit", "sec", "fine", "crackdown", "selloff", "sell-off", "liquidation",
        "rate hike", "hawkish", "drops", "falls", "fear", "slump", "recession",
    )

    articles = []
    source_status = "ok"
    try:
        resp = _requests.get(
            "https://min-api.cryptocompare.com/data/v2/news/",
            params={"categories": "BTC", "lang": "EN"},
            timeout=10,
        )
        resp.raise_for_status()
        raw_items = resp.json().get("Data", [])[:limit]
        for item in raw_items:
            title = str(item.get("title") or "")
            body = str(item.get("body") or "")
            hay = f"{title} {body}".lower()
            bull_hits = sum(1 for k in bullish_kw if k in hay)
            bear_hits = sum(1 for k in bearish_kw if k in hay)
            if bull_hits > bear_hits:
                sentiment = "BULLISH"
            elif bear_hits > bull_hits:
                sentiment = "BEARISH"
            else:
                sentiment = "NEUTRAL"

            ts = item.get("published_on")
            published_iso = (
                datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                if ts
                else datetime.now(timezone.utc).isoformat()
            )
            articles.append({
                "id": str(item.get("id") or published_iso),
                "title": title,
                "body": body[:240] + ("..." if len(body) > 240 else ""),
                "source": (item.get("source_info") or {}).get("name") or item.get("source") or "Crypto News",
                "url": item.get("url") or "",
                "imageurl": item.get("imageurl") or "",
                "categories": item.get("categories") or "BTC",
                "published_at": published_iso,
                "sentiment": sentiment,
            })
    except Exception as exc:
        source_status = f"unavailable: {type(exc).__name__}"

    news = check_news_filter()
    news_analysis = news.get("news_analysis") or {}
    macro_events = (news_analysis.get("todays_events") or []) + (news_analysis.get("upcoming_events") or [])

    bull_count = sum(1 for a in articles if a["sentiment"] == "BULLISH")
    bear_count = sum(1 for a in articles if a["sentiment"] == "BEARISH")
    neutral_count = len(articles) - bull_count - bear_count
    overall_sentiment = (
        "BULLISH" if bull_count > bear_count + 1
        else "BEARISH" if bear_count > bull_count + 1
        else "NEUTRAL"
    )

    return {
        "success": True,
        "symbol": "BTC/USD",
        "source_status": source_status,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total": len(articles),
            "bullish": bull_count,
            "bearish": bear_count,
            "neutral": neutral_count,
            "overall_sentiment": overall_sentiment,
        },
        "articles": articles,
        "macro_filter": {
            "allowed": news.get("allowed", True),
            "reason": news.get("reason", ""),
            "market_news_note": news_analysis.get("market_news_note", ""),
            "events": macro_events[:10],
        },
    }


@app.get("/api/news")
@app.get("/api/news/calendar")
@app.get("/news/calendar")
def news_calendar():
    """Retrieve verified economic news calendar and impact assessment."""
    news = check_news_filter()
    return news


@app.get("/api/news/analysis")
@app.get("/news/analysis")
def news_analysis_endpoint():
    """Retrieve detailed economic news analysis, volatility risk, and key Gold catalysts."""
    try:
        detailed = get_detailed_news_analysis()
        try:
            save_news_analysis_to_db(detailed)
        except Exception:
            pass
        return detailed
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"News analysis generation failed: {exc}",
        )


@app.post("/api/news/refresh")
@app.post("/news/refresh")
@app.post("/api/news/update")
@app.post("/news/update")
def news_refresh():
    """Force an immediate refresh of the economic news calendar from Forex Factory and recompute analysis."""
    try:
        res = refresh_news_calendar()
        detailed = get_detailed_news_analysis()
        try:
            save_news_analysis_to_db(detailed)
        except Exception:
            pass
        return {
            "success": True,
            "message": "Economic news calendar and analysis refreshed successfully",
            "calendar": res,
            "news_analysis": detailed,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"News calendar refresh failed: {exc}",
        )


@app.get("/api/news/comparison")
@app.get("/news/comparison")
def news_comparison_endpoint():
    """Retrieve deep comparative analysis of current news events against previous historical releases."""
    try:
        detailed = get_detailed_news_analysis()
        comparison = detailed.get("previous_news_comparison") or {}
        return {
            "success": True,
            "date": detailed.get("date"),
            "timestamp_utc": detailed.get("timestamp_utc"),
            "comparison": comparison,
        }
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"News comparison failed: {exc}")


@app.get("/api/news/history")
@app.get("/news/history")
@app.get("/api/news/events")
@app.get("/news/events")
def get_news_history_endpoint(
    date: Optional[str] = Query(None, description="Filter by YYYY-MM-DD"),
    currency: Optional[str] = Query(None, description="Filter by currency e.g. USD"),
    impact: Optional[str] = Query(None, description="Filter by impact level e.g. high"),
    limit: int = Query(50, ge=1, le=500),
):
    """Retrieve historical economic news events stored in MongoDB."""
    from app.mongo_db import get_news_events_from_db
    events = get_news_events_from_db(date=date, currency=currency, impact=impact, limit=limit)
    return {
        "success": True,
        "count": len(events),
        "events": events,
    }


@app.get("/api/news/events/{title:path}")
@app.get("/news/events/{title:path}")
def get_event_releases_endpoint(
    title: str,
    currency: str = Query("USD", description="Currency symbol e.g. USD, AUD"),
    limit: int = Query(10, ge=1, le=50),
):
    """Retrieve historical releases and track previous actual vs forecast for a specific event."""
    from app.mongo_db import get_previous_events_for_event
    records = get_previous_events_for_event(title=title, currency=currency, limit=limit)
    return {
        "success": True,
        "title": title,
        "currency": currency,
        "count": len(records),
        "releases": records,
    }


@app.post("/api/news/sync-history")
@app.post("/news/sync-history")
def sync_news_history_endpoint(days_back: int = Query(7, ge=1, le=30)):
    """Sync previous days of economic news into MongoDB for historical analysis."""
    from app.news_fetcher import sync_historical_news_events
    res = sync_historical_news_events(days_back=days_back)
    return {
        "success": True,
        "result": res,
    }


@app.get("/api/analysis/latest")
@app.get("/analysis/latest")
@app.get("/api/signals/latest")
@app.get("/signals/latest")
def latest_scheduled_analysis():
    """Retrieve the most recent scheduled analysis result."""
    data = get_latest_analysis()
    if data is None:
        from app.mongo_db import get_latest_analysis_from_db
        data = get_latest_analysis_from_db()
    if data is None:
        raise HTTPException(status_code=404, detail="No scheduled analysis recorded yet")
    if isinstance(data, dict):
        if "current_price" not in data and "price" in data:
            data["current_price"] = data["price"]
        elif "price" not in data and "current_price" in data:
            data["price"] = data["current_price"]
        if not data.get("reason"):
            data["reason"] = data.get("message") or "Technical analysis evaluated"
    return data


@app.get("/api/trades/history")
@app.get("/trades/history")
def get_trades_history(limit: int = Query(50, ge=1, le=500)):
    """Retrieve completed trade history records."""
    from app.trade_manager import get_trade_history
    records = get_trade_history(limit=limit)
    return {
        "success": True,
        "count": len(records),
        "trades": records,
    }


@app.get("/api/signals/history")
@app.get("/signals/history")
def get_signals_history_endpoint(limit: int = Query(50, ge=1, le=500)):
    """Retrieve confirmed AI signal trade setups."""
    from app.mongo_db import get_signals_history
    records = get_signals_history(limit=limit)
    return {
        "success": True,
        "count": len(records),
        "signals": records,
    }


@app.get("/api/analysis/history")
def get_mongodb_analysis_history(
    limit: int = Query(50, ge=1, le=500),
    symbol: Optional[str] = Query(None, description="Optional symbol filter, e.g. XAU/USD or BTC/USD"),
):
    """Retrieve historical analysis records saved in MongoDB 'analysis' collection."""
    from app.mongo_db import get_analysis_history
    records = get_analysis_history(limit=limit, symbol=symbol)
    return {
        "success": True,
        "count": len(records),
        "history": records,
    }


@app.get("/api/mongodb/status")
def get_mongodb_status():
    """Check MongoDB connection and collection document counts."""
    from app.mongo_db import check_mongodb, db
    status = check_mongodb()
    if status.get("connected") and db is not None:
        try:
            status["collections"] = {
                "analysis": db["analysis"].count_documents({}),
                "signals": db["signals"].count_documents({}),
                "trades": db["trades"].count_documents({}),
                "candles": db["candles"].count_documents({}),
                "news": db["news"].count_documents({}),
                "news_events": db["news_events"].count_documents({}),
                "news_analysis": db["news_analysis"].count_documents({}),
            }
        except Exception as e:
            status["collections_error"] = str(e)
    return status



@app.get("/api/report")
def get_trading_report_endpoint(limit: int = Query(100, ge=1, le=500)):
    """Retrieve comprehensive trading performance, analytics, and active setup report."""
    from app.report import generate_trading_report
    return generate_trading_report(trade_limit=limit)


@app.get("/api/report/summary")
def get_performance_summary_endpoint():
    """Retrieve quick trading KPI performance summary."""
    from app.report import get_performance_summary
    return get_performance_summary()


@app.delete("/api/trades/{trade_id}")
@app.delete("/trades/{trade_id}")
def delete_trade_endpoint(trade_id: str):
    """Delete a specific trade from database and logs."""
    from app.trade_manager import delete_trade_everywhere
    success = delete_trade_everywhere(trade_id)
    return {"success": success, "deleted_id": trade_id}


@app.delete("/api/trades")
@app.delete("/trades/clear")
def clear_all_trades_endpoint():
    """Clear all historical and active trades from database and logs."""
    from app.trade_manager import clear_all_trades_everywhere
    clear_all_trades_everywhere()
    return {"success": True, "message": "All trades cleared from database and files"}


@app.delete("/api/signals/{signal_id}")
@app.delete("/signals/{signal_id}")
def delete_signal_endpoint(signal_id: str):
    """Delete a specific signal setup from database."""
    from app.mongo_db import delete_signal_from_db
    success = delete_signal_from_db(signal_id)
    return {"success": success, "deleted_id": signal_id}


@app.delete("/api/signals")
@app.delete("/signals/clear")
def clear_all_signals_endpoint():
    """Clear all signals from database."""
    from app.mongo_db import clear_all_signals_from_db
    count = clear_all_signals_from_db()
    return {"success": True, "message": f"Cleared {count} signals from database"}