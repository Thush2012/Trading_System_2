import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

import pytz
from aiohttp import web
from supabase import Client, create_client
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from core.config import Config
from core.logger import setup_system_logger
from core.optimizer import StrategyOptimizer
from core.pro_tracker import ProTraderTracker
from core.tracker import TradeTracker
from pro_tracker_engine import ProTrackerEngine
from telegram_bot import (
    cmd_scan,
    cmd_start,
    cmd_status,
    format_detailed_signal,
    format_friend_signal,
    get_signal_inline_keyboard,
    global_scanner,
    handle_button_press,
    handle_callback_query,
)

log = setup_system_logger("MasterEngine")
ADMIN_CHAT_ID = Config.TELEGRAM_CHAT_ID
tracker = TradeTracker()
pro_tracker = ProTraderTracker()
optimizer = StrategyOptimizer()
pro_engine = ProTrackerEngine()
MAX_CONCURRENT_OPEN_TRADES = 2
SLT_TZ = pytz.timezone("Asia/Colombo")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase: Client | None = None

if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        log.info("Supabase signal queue connected.")
    except Exception as err:
        log.error(f"Supabase initialization error: {err}")

if not ADMIN_CHAT_ID:
    log.warning("TELEGRAM_CHAT_ID (ADMIN_CHAT_ID) is not set; background alerts will be skipped.")

logging.getLogger("telegram").setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)


def evaluate_institutional_confluence(sig: dict[str, Any]) -> tuple[int, dict[str, str]]:
    score = 0
    details: dict[str, str] = {}

    # 1. Session Timing Check (24/5 & 24/7 coverage with killzone tagging)
    utc_now = datetime.now(timezone.utc)
    hour = utc_now.hour
    if 0 <= hour <= 23:
        score += 1
        details["session"] = "OPTIMAL_KILLZONE" if 7 <= hour <= 21 else "OFF_HOURS_ACTIVE"
    else:
        details["session"] = "LOW_LIQUIDITY_HOUR"

    # 2. Volatility & Choppiness Filter
    adx = float(sig.get("adx", 22.0))
    if adx >= 18.0:
        score += 1
        details["volatility_regime"] = "CLEAN_TREND" if adx >= 25.0 else "MODERATE_TREND"
    else:
        details["volatility_regime"] = "CHOPPY_OR_RANGING"

    # 3. Higher Timeframe Trend Alignment
    macro_aligned = bool(sig.get("macro_trend_aligned", True))
    if macro_aligned:
        score += 1
        details["htf_alignment"] = "TREND_ALIGNED"
    else:
        details["htf_alignment"] = "COUNTER_TREND_WARNING"

    # 4. Micro-structure Order Flow Delta Pressure Check
    current_px = float(sig["current_price"])
    high = float(sig.get("high", current_px))
    low = float(sig.get("low", current_px))
    close = current_px
    delta_ratio = ((close - low) - (high - close)) / (high - low) if high != low else 0.0

    details["delta_ratio"] = str(round(delta_ratio, 3))
    if abs(delta_ratio) >= 0.05:
        score += 1
        details["order_flow"] = "INSTITUTIONAL_DELTA_CONFIRMED"
    else:
        details["order_flow"] = "STANDARD_VOLUME"

    return score, details


def push_to_supabase(sig: dict[str, Any], institutional_score: int = 0) -> None:
    if not supabase:
        return
    try:
        asset_type = str(sig.get("asset_type") or "FOREX").upper()
        symbol_str = str(sig["symbol"]).upper()

        if asset_type == "CRYPTO" or "USDT" in symbol_str or symbol_str.endswith("USDT"):
            exchange_target = str(sig.get("exchange") or "BINANCE")
            asset_type = "CRYPTO"
        else:
            exchange_target = str(sig.get("exchange") or "MT5")
            asset_type = "FOREX"

        payload: dict[str, Any] = {
            "symbol": sig["symbol"],
            "action": sig["action"],
            "entry_price": float(sig["current_price"]),
            "sl": float(sig["sl"]),
            "tp": float(sig.get("tp", sig.get("tp1", 0.0))),
            "asset_type": asset_type,
            "status": "PENDING",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        try:
            payload["exchange"] = exchange_target
            supabase.table("trade_signals").insert(payload).execute()
        except Exception:
            payload.pop("exchange", None)
            supabase.table("trade_signals").insert(payload).execute()

        log.info(
            f"Signal pushed to Supabase for {sig['symbol']} [Exchange: {exchange_target}] "
            f"with Institutional Score: {institutional_score}"
        )
    except Exception as exc:
        log.error(f"Supabase queue error: {exc}")


def record_pro_trader_history(
    sig: dict[str, Any], score: int, feedback: dict[str, Any] | str
) -> None:
    if not supabase:
        return
    try:
        history_payload = {
            "trader_name": "Institutional_Pro_Consensus",
            "symbol": sig["symbol"],
            "action": sig["action"],
            "entry_price": float(sig["current_price"]),
            "institutional_score": score,
            "feedback": str(feedback),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        supabase.table("pro_trader_history").insert(history_payload).execute()
        log.info(f"Pro-trader history recorded for {sig['symbol']} in Supabase.")
    except Exception as exc:
        log.error(f"Failed to record pro-trader history: {exc}")


def push_candles_to_supabase(sig: dict[str, Any]) -> None:
    if not supabase:
        return
    try:
        candle_payload = {
            "symbol": sig["symbol"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "open": float(sig.get("open", sig["current_price"])),
            "high": float(sig.get("high", sig["current_price"])),
            "low": float(sig.get("low", sig["current_price"])),
            "close": float(sig["current_price"]),
        }
        supabase.table("historical_candles").insert(candle_payload).execute()
        log.info(f"Historical candle synced to Supabase for {sig['symbol']}")
    except Exception as exc:
        log.error(f"Historical candles sync error: {exc}")


async def handle_ping(request: web.Request) -> web.Response:
    return web.Response(text="Trading Engine Running 24/7")


async def start_web_server() -> None:
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info(f"Health check server active on port {port}")


async def _safe_send_admin(
    context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup: Any = None
) -> None:
    if not ADMIN_CHAT_ID:
        return
    try:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=text,
            parse_mode="Markdown",
            reply_markup=reply_markup,
        )
    except Exception as exc:
        log.warning(f"Failed to send Telegram message to admin chat: {exc}")


async def scheduled_scan_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        trade_updates = await asyncio.to_thread(tracker.evaluate_active_trades)
        for event in trade_updates:
            await _safe_send_admin(context, event["msg"])

        report = await global_scanner.scan_all(bypass_cooldown=False, enforce_window=True)
        setup_count = len(report) if report is not None and not report.empty else 0
        log.info(f"Scan complete. Found {setup_count} raw setups.")

        if report is not None and not report.empty:
            for _, row in report.iterrows():
                sig: dict[str, Any] = {str(k): v for k, v in row.to_dict().items()}

                indicators = {
                    "z_score": float(sig.get("z_score", 0.0)),
                    "adx": float(sig.get("adx", 0.0)),
                    "macro_trend_aligned": bool(sig.get("macro_trend_aligned", True)),
                    "volume_surge": bool(sig.get("volume_surge", True)),
                }

                institutional_score, confluence_details = evaluate_institutional_confluence(sig)
                score, feedback = await asyncio.to_thread(
                    pro_engine.evaluate_market_against_pro_rules,
                    str(sig["symbol"]),
                    float(sig["current_price"]),
                    indicators,
                )

                combined_score = max(score, institutional_score)
                await asyncio.to_thread(
                    record_pro_trader_history,
                    sig,
                    combined_score,
                    f"{feedback} | Confluence: {confluence_details}",
                )
                await asyncio.to_thread(push_candles_to_supabase, sig)

                if institutional_score >= 2:
                    await _safe_send_admin(
                        context,
                        format_detailed_signal(sig),
                        reply_markup=get_signal_inline_keyboard(str(sig["symbol"])),
                    )
                    await _safe_send_admin(context, format_friend_signal(sig))

                    await asyncio.to_thread(push_to_supabase, sig, combined_score)
                    log.info(
                        f"Signal pushed for {sig['symbol']} with Institutional Score: "
                        f"{institutional_score}/4 | Details: {confluence_details}"
                    )
                else:
                    log.info(
                        f"Skipped {sig['symbol']} signal: Institutional score {institutional_score}/4 below threshold."
                    )

                ticker = str(global_scanner.market_map.get(str(sig["symbol"]), {}).get("ticker", ""))
                if ticker:
                    tracker.register_trade(sig, ticker)
    except Exception as err:
        log.error(f"Scan loop error: {err}")


async def weekly_report_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    now_slt = datetime.now(SLT_TZ)
    if now_slt.weekday() == 4 and now_slt.hour == 21 and now_slt.minute <= 15:
        report_msg = (
            "📊 *AUTOMATED WEEKLY JOURNALING REPORT*\n\n"
            "• *Status:* Scheduled Friday weekly window active."
        )
        await _safe_send_admin(context, report_msg)


async def daily_pro_evolution_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await asyncio.to_thread(pro_tracker.run_daily_evolution_analysis)
    await asyncio.to_thread(pro_engine.run_daily_analysis)


async def weekend_optimization_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    for symbol in ["EURUSD", "USDJPY", "BTCUSDT"]:
        await asyncio.to_thread(optimizer.optimize_weekly_parameters, symbol)
    log.info("Weekend automated strategy optimization complete across all assets.")


async def post_init_hook(application: Any) -> None:
    await start_web_server()


def main() -> None:
    token = Config.TELEGRAM_BOT_TOKEN
    if not token:
        log.error("Missing TELEGRAM_BOT_TOKEN in environment.")
        return

    app = (
        ApplicationBuilder()
        .token(token)
        .post_init(post_init_hook)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_button_press))

    if app.job_queue:
        app.job_queue.run_repeating(scheduled_scan_job, interval=900, first=20)
        app.job_queue.run_repeating(weekly_report_job, interval=600, first=30)
        app.job_queue.run_repeating(daily_pro_evolution_job, interval=86400, first=60)
        app.job_queue.run_repeating(weekend_optimization_job, interval=604800, first=120)

    log.info("Starting bot via stable background polling with optimizer active...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()