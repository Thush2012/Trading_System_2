import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from urllib import request as urllib_request

import ccxt
import pytz
from dotenv import load_dotenv
from supabase import Client, create_client

from core.ai_intelligence import AILossDiagnostics, AISetupScorer, generate_ai_weekly_digest
from core.risk_manager import RiskManager

try:
    import MetaTrader5 as mt5

    MT5_AVAILABLE = True
except ImportError:
    mt5 = None  # type: ignore[assignment]
    MT5_AVAILABLE = False

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("InstitutionalAdvancedExecutor")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
MT5_ACCOUNT = int(os.getenv("MT5_ACCOUNT", "0"))
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")
SYMBOL_SUFFIX = os.getenv("MT5_SYMBOL_SUFFIX", "")
MT5_PATH = os.getenv("MT5_PATH", "")

BINANCE_API_KEY = os.getenv("BINANCE_DEMO_API_KEY", "")
BINANCE_SECRET = os.getenv("BINANCE_DEMO_SECRET", "")
BITGET_API_KEY = os.getenv("BITGET_DEMO_API_KEY", "")
BITGET_SECRET = os.getenv("BITGET_DEMO_SECRET", "")
BITGET_PASSWORD = os.getenv("BITGET_DEMO_PASSWORD", "")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

CRYPTO_QTY = float(os.getenv("CRYPTO_QTY", "0.01"))
CRYPTO_BASE_RISK_PCT = float(os.getenv("CRYPTO_BASE_RISK_PCT", "0.005"))
CRYPTO_MAX_NOTIONAL_PCT = float(os.getenv("CRYPTO_MAX_NOTIONAL_PCT", "0.25"))
FOREX_BASE_RISK_PCT = float(os.getenv("FOREX_BASE_RISK_PCT", "0.005"))
FOREX_MAX_LOT_CAP = float(os.getenv("FOREX_MAX_LOT_CAP", "0.50"))
FOREX_MIN_SL_PIPS = float(os.getenv("FOREX_MIN_SL_PIPS", "15.0"))

MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
DAILY_PROFIT_TARGET_USD = float(os.getenv("DAILY_PROFIT_TARGET_USD", "10.00"))
DAILY_MAX_LOSS_CAP_USD = float(os.getenv("DAILY_MAX_LOSS_CAP_USD", "-10.00"))
WEEKLY_PROFIT_TARGET_USD = float(os.getenv("WEEKLY_PROFIT_TARGET_USD", "25.00"))
MAX_SPREAD_TO_SL_RATIO = float(os.getenv("MAX_SPREAD_TO_SL_RATIO", "0.60"))
SIGNAL_MAX_AGE_SEC = int(os.getenv("SIGNAL_MAX_AGE_SEC", "1800"))
BALANCE_SYNC_INTERVAL_SEC = int(os.getenv("BALANCE_SYNC_INTERVAL_SEC", "60"))

LOCAL_TZ = pytz.timezone("Asia/Colombo")
TELEMETRY_PATH = Path("data/execution_telemetry.jsonl")

TRANSIENT_NET_TOKENS = (
    "11001",
    "getaddrinfo failed",
    "10054",
    "forcibly closed",
    "handshake operation timed out",
    "server disconnected",
    "timed out",
    "requesttimeout",
    "networkerror",
    "-1021",
)

risk_mgr = RiskManager()
ai_scorer = AISetupScorer()
highest_prices_tracker: dict[str, float] = {}
initial_sl_tracker: dict[str, float] = {}
recent_execution_errors: list[str] = []
seen_deal_tickets: set[int] = set()
expired_signal_counter = 0
last_balance_sync_ts = 0.0
latest_venue_capital: dict[str, dict[str, float]] = {}


def _is_transient_net_err(err: BaseException) -> bool:
    msg = f"{type(err).__name__}: {err}".lower()
    return any(tok in msg for tok in TRANSIENT_NET_TOKENS)


def send_telegram_message(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = json.dumps({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode("utf-8")
        req = urllib_request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib_request.urlopen(req, timeout=4.0):
            pass
    except Exception as e:
        log.warning(f"Telegram send error: {e}")


def record_telemetry(event: dict[str, Any]) -> None:
    try:
        TELEMETRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), **event}
        with TELEMETRY_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as e:
        log.warning(f"Telemetry write error: {e}")


def _compute_ai_size_multiplier(sig: dict[str, Any]) -> float:
    """Scale order size gently (0.5x to 1.25x) using AI setup score and confluence."""
    score = int(sig.get("score") or sig.get("confluence_score") or 2)
    features = {
        "adx": float(sig.get("adx") or 26.0),
        "impulse_ratio": float(sig.get("impulse_ratio") or 1.2),
        "volume_ratio": float(sig.get("volume_ratio") or 1.1),
        "ema_extension_atr": float(sig.get("ema_extension_atr") or 0.7),
        "spread_atr_ratio": float(sig.get("spread_atr_ratio") or 0.05),
        "trend_aligned": bool(sig.get("trend_aligned", True)),
    }
    try:
        prob = float(ai_scorer.score_setup(features))
    except Exception:
        prob = 0.55

    prob_factor = max(0.60, min(1.25, prob / 0.55))
    score_bonus = 1.10 if score >= 4 else (1.0 if score >= 3 else 0.85)
    return round(max(0.50, min(1.25, prob_factor * score_bonus)), 3)


def _step_decimals(step: float) -> int:
    if step <= 0:
        return 2
    formatted = f"{step:.8f}".rstrip("0").rstrip(".")
    return len(formatted.split(".")[1]) if "." in formatted else 0


def compute_suitable_forex_lot(
    sym_info: Any,
    equity: float,
    entry_price: float,
    sl_price: float,
    sig: dict[str, Any],
) -> float:
    vol_min = float(getattr(sym_info, "volume_min", 0.01) or 0.01)
    vol_max = float(getattr(sym_info, "volume_max", 100.0) or 100.0)
    vol_step = float(getattr(sym_info, "volume_step", 0.01) or 0.01)
    tick_size = float(getattr(sym_info, "trade_tick_size", 0.0) or 0.0)
    tick_value = float(
        getattr(sym_info, "trade_tick_value_loss", 0.0)
        or getattr(sym_info, "trade_tick_value", 0.0)
        or 0.0
    )
    digits = int(getattr(sym_info, "digits", 5) or 5)
    point = float(getattr(sym_info, "point", 10 ** -digits) or (10 ** -digits))

    safe_equity = max(float(equity or 0.0), 100.0)
    pip_size = (10.0 * point) if digits in (3, 5) else point
    raw_sl_dist = abs(entry_price - sl_price)
    effective_sl_dist = max(raw_sl_dist, FOREX_MIN_SL_PIPS * pip_size, 10.0 * point)

    ai_mult = _compute_ai_size_multiplier(sig)
    risk_usd = safe_equity * FOREX_BASE_RISK_PCT * ai_mult

    if tick_size > 0 and tick_value > 0:
        ticks_at_risk = max(1.0, effective_sl_dist / tick_size)
        loss_per_lot = ticks_at_risk * tick_value
        raw_lot = risk_usd / loss_per_lot if loss_per_lot > 0 else vol_min
    else:
        try:
            raw_lot = float(risk_mgr.calculate_forex_lot_size(safe_equity, entry_price, sl_price))
        except Exception:
            raw_lot = vol_min

    effective_cap = min(vol_max, FOREX_MAX_LOT_CAP)
    clamped = max(vol_min, min(raw_lot, effective_cap))
    stepped = math.floor(clamped / vol_step) * vol_step if vol_step > 0 else clamped
    return round(max(vol_min, stepped), _step_decimals(vol_step))


def compute_suitable_crypto_qty(
    exchange: Any,
    symbol_ccxt: str,
    available_usdt: float,
    entry_px: float,
    sl_px: float,
    sig: dict[str, Any],
) -> float:
    market_info = exchange.markets.get(symbol_ccxt, {})
    limits = market_info.get("limits") or {}
    min_amt = float((limits.get("amount") or {}).get("min") or CRYPTO_QTY)
    max_amt = float((limits.get("amount") or {}).get("max") or 1_000_000.0)
    min_cost = float((limits.get("cost") or {}).get("min") or 5.0)

    if entry_px <= 0:
        return float(exchange.amount_to_precision(symbol_ccxt, max(CRYPTO_QTY, min_amt)))

    if available_usdt > 0:
        ai_mult = _compute_ai_size_multiplier(sig)
        risk_usd = available_usdt * CRYPTO_BASE_RISK_PCT * ai_mult
        sl_dist = max(abs(entry_px - sl_px), entry_px * 0.005)
        risk_based_qty = risk_usd / sl_dist

        max_notional_usd = available_usdt * CRYPTO_MAX_NOTIONAL_PCT
        max_qty_by_capital = max_notional_usd / entry_px
        target_qty = min(risk_based_qty, max_qty_by_capital, max_amt)
    else:
        target_qty = CRYPTO_QTY

    min_notional_qty = (min_cost * 1.05) / entry_px if min_cost > 0 else 0.0
    target_qty = max(CRYPTO_QTY, min_amt, min_notional_qty, target_qty)
    target_qty = min(target_qty, max_amt)
    return float(exchange.amount_to_precision(symbol_ccxt, target_qty))


def _resolve_crypto_symbol(exchange: Any, ex_name: str, symbol_raw: str) -> str | None:
    raw = symbol_raw.upper().strip()
    if "/" in raw:
        candidates = [raw]
    elif raw.endswith("USDT"):
        base = raw[:-4]
        candidates = (
            [f"{base}/USDT:USDT", f"{base}/USDT"]
            if ex_name == "BINANCE"
            else [f"{base}/USDT", f"{base}/USDT:USDT"]
        )
    else:
        candidates = [f"{raw}/USDT", f"{raw}/USDT:USDT"]

    for cand in candidates:
        if cand in exchange.markets:
            return cand
    return None


def _extract_usdt_balance(bal: Any) -> tuple[float, float]:
    if not isinstance(bal, dict):
        return 0.0, 0.0
    usdt_info = bal.get("USDT") if isinstance(bal.get("USDT"), dict) else {}
    total_dict = bal.get("total") if isinstance(bal.get("total"), dict) else {}
    free_dict = bal.get("free") if isinstance(bal.get("free"), dict) else {}

    total_val = float(usdt_info.get("total") or total_dict.get("USDT") or 0.0)
    free_val = float(usdt_info.get("free") or free_dict.get("USDT") or total_val)
    return total_val, free_val


def sync_and_report_capital(
    supabase: Client,
    mt5_active: bool,
    exchanges_dict: dict[str, Any],
    send_report: bool = False,
) -> dict[str, dict[str, float]]:
    global latest_venue_capital, last_balance_sync_ts
    now_utc_iso = datetime.now(timezone.utc).isoformat()
    snapshots: dict[str, dict[str, float]] = {}

    if mt5_active and MT5_AVAILABLE and mt5 is not None:
        try:
            acc = mt5.account_info()
            if acc:
                snapshots["MT5"] = {
                    "balance": round(float(acc.balance), 2),
                    "equity": round(float(acc.equity), 2),
                    "free_margin": round(float(acc.margin_free), 2),
                }
                supabase.table("venue_balances").upsert(
                    {
                        "venue": "MT5",
                        "asset_type": "FOREX",
                        "currency": str(acc.currency or "USD"),
                        **snapshots["MT5"],
                        "updated_at": now_utc_iso,
                    }
                ).execute()
        except Exception as e:
            log.warning(f"MT5 balance sync error: {e}")

    for ex_name, exchange in exchanges_dict.items():
        try:
            bal = exchange.fetch_balance()
            total_val, free_val = _extract_usdt_balance(bal)
            snapshots[ex_name] = {
                "balance": round(total_val, 2),
                "equity": round(total_val, 2),
                "free_margin": round(free_val, 2),
            }
            supabase.table("venue_balances").upsert(
                {
                    "venue": ex_name,
                    "asset_type": "CRYPTO",
                    "currency": "USDT",
                    **snapshots[ex_name],
                    "updated_at": now_utc_iso,
                }
            ).execute()
        except Exception as e:
            log.warning(f"{ex_name} balance sync error: {e}")

    if snapshots:
        latest_venue_capital.update(snapshots)
    last_balance_sync_ts = time.monotonic()

    if send_report:
        try:
            rows = supabase.table("venue_balances").select("*").execute().data or []
        except Exception:
            rows = []
        by_venue = {str(r.get("venue", "")).upper(): r for r in rows if isinstance(r, dict)}
        lines = ["💼 Multi-Exchange Executor Online — Capital Snapshot:"]
        for venue in ("MT5", "BINANCE", "BITGET"):
            if venue in by_venue:
                row = by_venue[venue]
                lines.append(
                    f"• {venue}: ${float(row.get('equity') or 0.0):,.2f} {row.get('currency') or 'USD'} "
                    f"(Free: ${float(row.get('free_margin') or 0.0):,.2f})"
                )
            elif venue in snapshots:
                snap = snapshots[venue]
                lines.append(
                    f"• {venue}: ${snap['equity']:,.2f} (Free: ${snap['free_margin']:,.2f})"
                )
            else:
                lines.append(f"• {venue}: Not active on this host")
        send_telegram_message("\n".join(lines))

    return snapshots


def is_execution_window_active(asset_type: str = "FOREX") -> tuple[bool, str]:
    now = datetime.now(LOCAL_TZ)
    if asset_type.upper() == "CRYPTO":
        return True, "24/7 Crypto Window Active"
    if now.weekday() >= 5:
        return False, "Weekend Standby (Saturday/Sunday)."
    return True, "24/5 Forex Window Active"


def check_daily_pnl_limits() -> tuple[bool, str, float]:
    if not MT5_AVAILABLE or mt5 is None:
        return True, "OK", 0.0
    term_info = mt5.terminal_info()
    if not term_info or not term_info.connected:
        return True, "OK", 0.0
    now = datetime.now()
    start_of_day = datetime.combine(now.date(), dt_time.min)
    deals = mt5.history_deals_get(start_of_day, now)
    if deals is None:
        return True, "OK", 0.0
    daily_net = sum(
        deal.profit + deal.swap + deal.commission
        for deal in deals
        if deal.entry == mt5.DEAL_ENTRY_OUT
    )
    daily_net = round(daily_net, 2)
    if daily_net >= DAILY_PROFIT_TARGET_USD:
        return False, f"DAILY_TARGET_LOCKED (+${daily_net:.2f})", daily_net
    if daily_net <= DAILY_MAX_LOSS_CAP_USD:
        return False, f"DAILY_LOSS_LIMIT_HIT (${daily_net:.2f})", daily_net
    return True, "OK", daily_net


def reconcile_closed_mt5_deals() -> bool:
    if not MT5_AVAILABLE or mt5 is None:
        return False
    reconciled_any = False
    try:
        term_info = mt5.terminal_info()
        if not term_info or not term_info.connected:
            return False
        deals = mt5.history_deals_get(datetime.now() - timedelta(days=2), datetime.now())
        if not deals:
            return False
        for deal in deals:
            if deal.entry != mt5.DEAL_ENTRY_OUT:
                continue
            ticket = int(deal.ticket)
            if ticket in seen_deal_tickets:
                continue
            seen_deal_tickets.add(ticket)
            reconciled_any = True

            net_pnl = float(deal.profit + deal.swap + deal.commission)
            is_win = net_pnl > 0.0
            loss_tag = (
                AILossDiagnostics.classify_loss({"max_favorable_r": 0.0})
                if not is_win
                else "NONE"
            )
            risk_mgr.record_trade_result(
                symbol=str(deal.symbol),
                is_win=is_win,
                loss_tag=loss_tag,
                pnl=net_pnl,
            )
            ai_scorer.update_from_outcome(
                {
                    "adx": 26.0,
                    "impulse_ratio": 1.2,
                    "volume_ratio": 1.1,
                    "ema_extension_atr": 0.6 if is_win else 1.4,
                    "spread_atr_ratio": 0.05,
                    "trend_aligned": True,
                },
                is_win=is_win,
            )
    except Exception as e:
        log.error(f"Closed deal reconciliation error: {e}")
    return reconciled_any


def build_real_weekly_performance_report(
    supabase: Client,
    exchanges_dict: dict[str, Any],
    weekly_target_usd: float = WEEKLY_PROFIT_TARGET_USD,
) -> str:
    now_utc = datetime.now(timezone.utc)
    week_start_utc = now_utc - timedelta(days=7)
    week_start_iso = week_start_utc.isoformat()

    setups_scanned = 0
    try:
        scan_res = (
            supabase.table("trade_signals")
            .select("id")
            .gte("created_at", week_start_iso)
            .execute()
        )
        if scan_res.data:
            setups_scanned = len(scan_res.data)
    except Exception as e:
        log.error(f"Weekly report Supabase scan count error: {e}")

    closed_pnls: list[float] = []
    if MT5_AVAILABLE and mt5 is not None:
        try:
            term_info = mt5.terminal_info()
            if term_info and term_info.connected:
                deals = mt5.history_deals_get(datetime.now() - timedelta(days=7), datetime.now())
                if deals:
                    for d in deals:
                        if d.entry == mt5.DEAL_ENTRY_OUT:
                            closed_pnls.append(float(d.profit + d.swap + d.commission))
        except Exception as e:
            log.error(f"Weekly report MT5 deals error: {e}")

    since_ms = int(week_start_utc.timestamp() * 1000)
    for ex_name, exchange in exchanges_dict.items():
        try:
            trades = exchange.fetch_my_trades(since=since_ms)
            for t in trades:
                realized = float(t.get("info", {}).get("realizedPnl", 0.0))
                if realized != 0.0:
                    closed_pnls.append(realized)
        except Exception as e:
            log.error(f"Weekly report {ex_name} trades error: {e}")

    total_closed = len(closed_pnls)
    wins = sum(1 for pnl in closed_pnls if pnl > 0)
    win_rate = (wins / total_closed * 100.0) if total_closed > 0 else 0.0
    net_profit = round(sum(closed_pnls), 2)

    sign = "+" if net_profit >= 0 else "-"
    formatted_pnl = f"{sign}${abs(net_profit):.2f}"

    if total_closed == 0:
        status = "No closed trades recorded in the last 7 days."
    elif net_profit >= weekly_target_usd:
        status = f"Target met (+${weekly_target_usd:.2f}) for the week."
    else:
        status = f"In progress toward weekly target (+${weekly_target_usd:.2f})."

    base_report = (
        "📊 AUTOMATED WEEKLY JOURNALING REPORT\n"
        f"• Period: {week_start_utc.strftime('%Y-%m-%d')} to {now_utc.strftime('%Y-%m-%d')} (UTC)\n"
        f"• Total Setups Scanned: {setups_scanned}\n"
        f"• Closed Trades: {total_closed} (Wins: {wins})\n"
        f"• Win Rate Achieved: {win_rate:.1f}%\n"
        f"• Net Profit: {formatted_pnl}\n"
        f"• Status: {status}"
    )

    return generate_ai_weekly_digest(
        deterministic_report=base_report,
        top_loss_reasons=risk_mgr.get_top_loss_reasons(limit=3),
        ai_samples_trained=ai_scorer.samples_seen,
    )


def check_latency_watchdog(mt5_active: bool) -> bool:
    if not mt5_active or not MT5_AVAILABLE or mt5 is None:
        return True
    terminal_info = mt5.terminal_info()
    if not terminal_info or not terminal_info.connected:
        log.warning("Watchdog Alert: MT5 connection lost. Attempting automatic reconnection...")
        try:
            mt5.shutdown()
            time.sleep(1)
            if MT5_PATH:
                success = mt5.initialize(
                    path=MT5_PATH,
                    login=MT5_ACCOUNT or None,
                    password=MT5_PASSWORD or None,
                    server=MT5_SERVER or None,
                )
            else:
                success = mt5.initialize()
                if success and MT5_ACCOUNT and MT5_PASSWORD and MT5_SERVER:
                    mt5.login(login=MT5_ACCOUNT, password=MT5_PASSWORD, server=MT5_SERVER)
            reconnected_info = mt5.terminal_info()
            if success and reconnected_info and reconnected_info.connected:
                log.info("MT5 Successfully Reconnected!")
                return True
        except Exception as e:
            log.error(f"MT5 auto-reconnection failed: {e}")
        return False
    return True


def initialize_crypto_exchanges() -> dict[str, Any]:
    exchanges: dict[str, Any] = {}
    if BINANCE_API_KEY and BINANCE_SECRET:
        try:
            ex = ccxt.binance(
                {
                    "apiKey": BINANCE_API_KEY,
                    "secret": BINANCE_SECRET,
                    "enableRateLimit": True,
                    "timeout": 20000,
                    "options": {
                        "defaultType": "future",
                        "adjustForTimeDifference": True,
                        "recvWindow": 15000,
                    },
                }
            )
            if hasattr(ex, "enable_demo_trading"):
                ex.enable_demo_trading(True)
            else:
                ex.set_sandbox_mode(True)
            if hasattr(ex, "load_time_difference"):
                try:
                    ex.load_time_difference()
                except Exception:
                    pass
            ex.load_markets()
            exchanges["BINANCE"] = ex
            log.info("Connected to Binance Futures Demo successfully.")
        except Exception as e:
            log.error(f"Binance initialization failed: {e}")
    if BITGET_API_KEY and BITGET_SECRET:
        try:
            ex = ccxt.bitget(
                {
                    "apiKey": BITGET_API_KEY,
                    "secret": BITGET_SECRET,
                    "password": BITGET_PASSWORD,
                    "enableRateLimit": True,
                    "timeout": 20000,
                    "options": {"defaultType": "swap", "defaultSubType": "linear"},
                }
            )
            ex.set_sandbox_mode(True)
            ex.load_markets()
            exchanges["BITGET"] = ex
            log.info("Connected to Bitget Demo successfully.")
        except Exception as e:
            log.error(f"Bitget initialization failed: {e}")
    return exchanges


def initialize_mt5() -> bool:
    if not MT5_AVAILABLE or mt5 is None:
        log.info("MetaTrader5 library not available on this OS; skipping MT5 initialization.")
        return False
    if datetime.now(LOCAL_TZ).weekday() >= 5:
        log.info("Weekend guard active. MT5 initialization skipped.")
        return False
    if MT5_PATH:
        success = mt5.initialize(
            path=MT5_PATH,
            login=MT5_ACCOUNT or None,
            password=MT5_PASSWORD or None,
            server=MT5_SERVER or None,
        )
    else:
        success = mt5.initialize()
        if success and MT5_ACCOUNT and MT5_PASSWORD and MT5_SERVER:
            mt5.login(login=MT5_ACCOUNT, password=MT5_PASSWORD, server=MT5_SERVER)
    if not success:
        log.error(f"MT5 initialization failed: {mt5.last_error()}")
        return False
    term_info = mt5.terminal_info()
    if not term_info or not term_info.trade_allowed:
        log.error("Algo Trading is DISABLED in MT5.")
        return False
    acc_info = mt5.account_info()
    login_id = acc_info.login if acc_info else "unknown"
    balance = acc_info.balance if acc_info else 0.0
    log.info(f"MT5 Connected | Account: {login_id} | Balance: ${balance:.2f}")
    return True


def manage_active_mt5_positions_with_trailing_stop() -> None:
    if not MT5_AVAILABLE or mt5 is None:
        return
    try:
        positions = mt5.positions_get()
        if not positions:
            return
        for pos in positions:
            symbol = pos.symbol
            ticket = pos.ticket
            entry = pos.price_open
            sl = pos.sl
            tp = pos.tp
            is_buy = pos.type == mt5.POSITION_TYPE_BUY
            tick = mt5.symbol_info_tick(symbol)
            if not tick:
                continue

            current_price = tick.bid if is_buy else tick.ask
            sym_info = mt5.symbol_info(symbol)
            digits = sym_info.digits if sym_info else 5

            track_key = f"MT5_{ticket}"
            if track_key not in initial_sl_tracker and sl > 0:
                initial_sl_tracker[track_key] = sl

            peak = highest_prices_tracker.get(track_key, entry)
            peak = (
                max(peak, current_price)
                if is_buy
                else (min(peak, current_price) if peak != entry else current_price)
            )
            highest_prices_tracker[track_key] = peak

            new_sl = risk_mgr.compute_two_stage_sl(
                is_buy=is_buy,
                entry_price=entry,
                current_price=current_price,
                current_sl=sl,
                peak_price=peak,
                initial_sl=initial_sl_tracker.get(track_key, sl),
                digits=digits,
            )
            if new_sl is not None:
                request = {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "symbol": symbol,
                    "position": ticket,
                    "sl": new_sl,
                    "tp": round(tp, digits),
                }
                result = mt5.order_send(request)
                if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                    log.info(f"[MT5 Two-Stage Trail] #{ticket} ({symbol}) SL moved to: {new_sl}")
    except Exception as e:
        log.error(f"Error in MT5 trailing stop manager: {e}")


def _fetch_open_crypto_positions(ex_name: str, exchange: Any) -> list[dict[str, Any]]:
    try:
        if ex_name == "BITGET":
            raw_positions = exchange.fetch_positions(
                params={"productType": "USDT-FUTURES", "marginCoin": "USDT"}
            )
        elif ex_name == "BINANCE" and hasattr(exchange, "fapiPrivateV2GetPositionRisk"):
            raw_risk = exchange.fapiPrivateV2GetPositionRisk()
            raw_positions = []
            for p in raw_risk or []:
                amt = float(p.get("positionAmt") or 0.0)
                if abs(amt) <= 0:
                    continue
                raw_positions.append(
                    {
                        "symbol": exchange.safe_symbol(p.get("symbol"), marketType="swap"),
                        "contracts": abs(amt),
                        "side": "long" if amt > 0 else "short",
                        "entryPrice": float(p.get("entryPrice") or 0.0),
                        "markPrice": float(p.get("markPrice") or p.get("entryPrice") or 0.0),
                    }
                )
        else:
            raw_positions = exchange.fetch_positions()

        return [
            p for p in (raw_positions or []) if abs(float(p.get("contracts") or 0.0)) > 0
        ]
    except Exception as e:
        log.warning(f"[{ex_name}] Trailing position fetch skipped ({type(e).__name__}): {e}")
        return []


def _place_crypto_protective_sl_tp(
    exchange: Any,
    target_exchange: str,
    symbol_ccxt: str,
    close_side: str,
    qty: float,
    sl_px: float,
    tp_px: float,
) -> list[str]:
    """Place protective SL and TP orders with exchange-native conditional parameters."""
    warnings: list[str] = []

    if target_exchange == "BINANCE":
        try:
            exchange.cancel_all_orders(symbol_ccxt, params={"stop": True})
        except Exception:
            pass

        sl_placed = False
        last_sl_err: Exception | None = None
        for sl_params in (
            {"stopPrice": sl_px, "closePosition": True, "workingType": "MARK_PRICE"},
            {"stopPrice": sl_px, "reduceOnly": True, "workingType": "MARK_PRICE"},
        ):
            try:
                exchange.create_order(
                    symbol=symbol_ccxt,
                    type="STOP_MARKET",
                    side=close_side,
                    amount=qty,
                    params=sl_params,
                )
                sl_placed = True
                break
            except Exception as e:
                last_sl_err = e
        if not sl_placed:
            warnings.append(f"SL_FAILED: {last_sl_err}")

        tp_placed = False
        last_tp_err: Exception | None = None
        for tp_params in (
            {"stopPrice": tp_px, "closePosition": True, "workingType": "MARK_PRICE"},
            {"stopPrice": tp_px, "reduceOnly": True, "workingType": "MARK_PRICE"},
        ):
            try:
                exchange.create_order(
                    symbol=symbol_ccxt,
                    type="TAKE_PROFIT_MARKET",
                    side=close_side,
                    amount=qty,
                    params=tp_params,
                )
                tp_placed = True
                break
            except Exception as e:
                last_tp_err = e
        if not tp_placed:
            warnings.append(f"TP_FAILED: {last_tp_err}")

    elif target_exchange == "BITGET":
        base_params = {
            "marginCoin": "USDT",
            "productType": "USDT-FUTURES",
            "reduceOnly": True,
        }
        try:
            exchange.create_order(
                symbol=symbol_ccxt,
                type="stop_market",
                side=close_side,
                amount=qty,
                params={**base_params, "stopPrice": sl_px, "triggerPrice": sl_px},
            )
        except Exception as e:
            warnings.append(f"SL_FAILED: {e}")

        try:
            exchange.create_order(
                symbol=symbol_ccxt,
                type="take_profit_market",
                side=close_side,
                amount=qty,
                params={**base_params, "stopPrice": tp_px, "triggerPrice": tp_px},
            )
        except Exception as e:
            warnings.append(f"TP_FAILED: {e}")

    return warnings


def manage_active_crypto_positions_with_trailing_stop(exchanges_dict: dict[str, Any]) -> None:
    for ex_name, exchange in exchanges_dict.items():
        try:
            positions = _fetch_open_crypto_positions(ex_name, exchange)
            for pos in positions:
                symbol = str(pos["symbol"])
                contracts = float(pos.get("contracts") or 0.0)
                entry_price = float(pos.get("entryPrice") or 0.0)
                if contracts <= 0 or entry_price <= 0:
                    continue

                side = str(pos.get("side") or "").lower()
                is_buy = side == "long"
                mark_price = float(pos.get("markPrice") or entry_price)

                order_params = (
                    {"productType": "USDT-FUTURES", "marginCoin": "USDT"}
                    if ex_name == "BITGET"
                    else {"stop": True}
                )
                try:
                    open_orders = exchange.fetch_open_orders(symbol, params=order_params)
                except TypeError:
                    open_orders = exchange.fetch_open_orders(symbol)

                stop_orders = [
                    o
                    for o in (open_orders or [])
                    if str(o.get("type") or "").lower() in ["stop_market", "stop"]
                ]
                if not stop_orders:
                    continue

                current_sl = float(
                    stop_orders[0].get("triggerPrice") or stop_orders[0].get("stopPrice") or 0.0
                )
                track_key = f"{ex_name}_{symbol}"
                if track_key not in initial_sl_tracker and current_sl > 0:
                    initial_sl_tracker[track_key] = current_sl

                peak = highest_prices_tracker.get(track_key, entry_price)
                peak = max(peak, mark_price) if is_buy else min(peak, mark_price)
                highest_prices_tracker[track_key] = peak

                new_sl = risk_mgr.compute_two_stage_sl(
                    is_buy=is_buy,
                    entry_price=entry_price,
                    current_price=mark_price,
                    current_sl=current_sl,
                    peak_price=peak,
                    initial_sl=initial_sl_tracker.get(track_key, current_sl),
                    digits=4,
                )
                if new_sl is not None:
                    close_side = "sell" if is_buy else "buy"
                    for so in stop_orders:
                        try:
                            exchange.cancel_order(so["id"], symbol, params=order_params)
                        except TypeError:
                            exchange.cancel_order(so["id"], symbol)
                    if ex_name == "BINANCE":
                        sl_params = {
                            "stopPrice": new_sl,
                            "closePosition": True,
                            "workingType": "MARK_PRICE",
                        }
                    else:
                        sl_params = {
                            "stopPrice": new_sl,
                            "triggerPrice": new_sl,
                            "reduceOnly": True,
                            "marginCoin": "USDT",
                            "productType": "USDT-FUTURES",
                        }
                    exchange.create_order(
                        symbol,
                        "STOP_MARKET" if ex_name == "BINANCE" else "stop_market",
                        close_side,
                        contracts,
                        params=sl_params,
                    )
                    log.info(f"[{ex_name} Two-Stage Trail] {symbol} SL moved to: {new_sl}")
        except Exception as e:
            log.error(f"Error in {ex_name} crypto trailing manager: {e}")


def execute_crypto_order(exchanges_dict: dict[str, Any], sig: dict[str, Any]) -> tuple[bool, str]:
    allowed, window_msg = is_execution_window_active(asset_type="CRYPTO")
    if not allowed:
        return False, f"WINDOW_LOCK: {window_msg}"

    target_exchange = str(sig.get("exchange") or "BINANCE").upper()
    exchange = exchanges_dict.get(target_exchange)
    if not exchange:
        return False, f"EXCHANGE_{target_exchange}_NOT_CONNECTED"

    try:
        symbol_raw = str(sig["symbol"]).upper()
        symbol_ccxt = _resolve_crypto_symbol(exchange, target_exchange, symbol_raw)
        if not symbol_ccxt:
            return False, f"SYMBOL_NOT_FOUND_CCXT_{symbol_raw}"

        on_cd, cd_msg = risk_mgr.is_symbol_on_cooldown(symbol_raw)
        if on_cd:
            return False, f"COOLDOWN_ACTIVE: {cd_msg}"

        try:
            pos_params = (
                {"productType": "USDT-FUTURES", "marginCoin": "USDT"}
                if target_exchange == "BITGET"
                else {}
            )
            open_pos = [
                p
                for p in exchange.fetch_positions([symbol_ccxt], params=pos_params)
                if abs(float(p.get("contracts") or 0.0)) > 0
            ]
        except Exception:
            open_pos = [
                p
                for p in exchange.fetch_positions([symbol_ccxt])
                if abs(float(p.get("contracts") or 0.0)) > 0
            ]
        if open_pos:
            return False, f"DUPLICATE_CRYPTO_POSITION_{symbol_ccxt}"

        ticker = exchange.fetch_ticker(symbol_ccxt)
        bid = float(ticker.get("bid") or 0.0)
        ask = float(ticker.get("ask") or 0.0)
        last_px = float(ticker.get("last") or 0.0)
        spread = abs(ask - bid) if (ask > 0 and bid > 0) else 0.0

        action = str(sig["action"]).upper()
        side = "buy" if "BUY" in action else "sell"
        close_side = "sell" if side == "buy" else "buy"
        expected_px = ask if (side == "buy" and ask > 0) else (bid if bid > 0 else last_px)

        sl_raw = sig.get("sl")
        tp_raw = sig.get("tp")
        sl = (
            float(sl_raw)
            if sl_raw is not None and float(sl_raw) > 0
            else (expected_px * (0.985 if side == "buy" else 1.015))
        )
        tp = (
            float(tp_raw)
            if tp_raw is not None and float(tp_raw) > 0
            else (expected_px * (1.025 if side == "buy" else 0.975))
        )
        sl_px = float(exchange.price_to_precision(symbol_ccxt, sl))
        tp_px = float(exchange.price_to_precision(symbol_ccxt, tp))

        free_usdt = latest_venue_capital.get(target_exchange, {}).get("free_margin", 0.0)
        if free_usdt <= 0:
            try:
                bal = exchange.fetch_balance()
                _, free_usdt = _extract_usdt_balance(bal)
            except Exception:
                free_usdt = 0.0

        qty = compute_suitable_crypto_qty(
            exchange=exchange,
            symbol_ccxt=symbol_ccxt,
            available_usdt=free_usdt,
            entry_px=expected_px,
            sl_px=sl_px,
            sig=sig,
        )

        try:
            exchange.set_margin_mode("isolated", symbol_ccxt)
        except Exception:
            pass
        try:
            exchange.set_leverage(1, symbol_ccxt)
        except Exception:
            pass

        entry_params: dict[str, Any] = {}
        if target_exchange == "BITGET":
            entry_params.update({"marginCoin": "USDT", "productType": "USDT-FUTURES"})

        order = exchange.create_order(
            symbol=symbol_ccxt,
            type="market",
            side=side,
            amount=qty,
            params=entry_params,
        )
        order_id = str(order["id"])
        fill_px = float(order.get("average") or order.get("price") or expected_px or 0.0)
        slippage = round(abs(fill_px - expected_px), 6) if (fill_px > 0 and expected_px > 0) else 0.0

        record_telemetry(
            {
                "venue": target_exchange,
                "symbol": symbol_ccxt,
                "side": side,
                "qty": qty,
                "expected_price": expected_px,
                "fill_price": fill_px,
                "slippage": slippage,
                "spread": round(spread, 6),
                "order_id": order_id,
            }
        )
        log.info(
            f"[{target_exchange}] FILLED: {order_id} {symbol_ccxt} {side} qty={qty} @ {fill_px} "
            f"(slippage: {slippage}, spread: {spread:.6f})"
        )

        sltp_warnings = _place_crypto_protective_sl_tp(
            exchange=exchange,
            target_exchange=target_exchange,
            symbol_ccxt=symbol_ccxt,
            close_side=close_side,
            qty=qty,
            sl_px=sl_px,
            tp_px=tp_px,
        )
        if sltp_warnings:
            warn_msg = "; ".join(sltp_warnings)
            log.error(f"[{target_exchange}] Protective SL/TP issue for {symbol_ccxt}: {warn_msg}")
            send_telegram_message(
                f"⚠️ [{target_exchange}] {symbol_ccxt} opened WITHOUT full SL/TP: {warn_msg}"
            )
        else:
            log.info(f"[{target_exchange}] Protective SL={sl_px} & TP={tp_px} attached for {symbol_ccxt}")

        return True, order_id
    except Exception as e:
        log.error(f"[{target_exchange}] Crypto order error for {sig.get('symbol')}: {e}")
        return False, str(e)


def execute_forex_order(sig: dict[str, Any]) -> tuple[bool, str]:
    if not MT5_AVAILABLE or mt5 is None:
        return False, "MT5_NOT_AVAILABLE_ON_PLATFORM"

    allowed, window_msg = is_execution_window_active(asset_type="FOREX")
    if not allowed:
        return False, f"WINDOW_LOCK: {window_msg}"

    pnl_allowed, pnl_reason, _ = check_daily_pnl_limits()
    if not pnl_allowed:
        return False, pnl_reason

    symbol_raw = str(sig["symbol"]).upper()
    on_cd, cd_msg = risk_mgr.is_symbol_on_cooldown(symbol_raw)
    if on_cd:
        return False, f"COOLDOWN_ACTIVE: {cd_msg}"

    broker_symbols = [f"{symbol_raw}{SYMBOL_SUFFIX}", symbol_raw]
    broker_symbol = None
    for sym in broker_symbols:
        if mt5.symbol_select(sym, True):
            broker_symbol = sym
            break

    if not broker_symbol:
        return False, f"SYMBOL_NOT_FOUND_{symbol_raw}"

    pair_positions = mt5.positions_get(symbol=broker_symbol)
    if pair_positions and len(pair_positions) > 0:
        return False, f"DUPLICATE_POSITION_{broker_symbol}"

    total_positions = mt5.positions_get()
    if total_positions and len(total_positions) >= MAX_OPEN_POSITIONS:
        return False, f"MAX_POSITIONS_REACHED ({len(total_positions)}/{MAX_OPEN_POSITIONS})"

    tick = mt5.symbol_info_tick(broker_symbol)
    if not tick:
        return False, "LIVE_TICK_UNAVAILABLE"

    sym_info = mt5.symbol_info(broker_symbol)
    digits = sym_info.digits if sym_info else 5
    point = sym_info.point if sym_info else 0.00001

    action = str(sig["action"]).upper()
    is_buy = "BUY" in action
    entry_est = tick.ask if is_buy else tick.bid

    sl_raw = sig.get("sl")
    tp_raw = sig.get("tp")
    default_sl_dist = max(25 * point, entry_est * 0.002)
    sl_val = (
        float(sl_raw)
        if sl_raw is not None and float(sl_raw) > 0
        else (entry_est - default_sl_dist if is_buy else entry_est + default_sl_dist)
    )
    tp_val = (
        float(tp_raw)
        if tp_raw is not None and float(tp_raw) > 0
        else (
            entry_est + (1.6 * abs(entry_est - sl_val))
            if is_buy
            else entry_est - (1.6 * abs(entry_est - sl_val))
        )
    )

    sl_dist = abs(entry_est - sl_val)
    live_spread = abs(tick.ask - tick.bid)
    if sl_dist > 0 and (live_spread / sl_dist) > MAX_SPREAD_TO_SL_RATIO:
        return (
            False,
            f"WIDE_SPREAD: Spread ({live_spread:.5f}) > {MAX_SPREAD_TO_SL_RATIO:.0%} of SL distance",
        )

    filling_modes = [mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN]
    account_info = mt5.account_info()
    equity = float(
        account_info.equity
        if account_info
        else (account_info.balance if account_info else 100.0)
    )
    dynamic_lot = compute_suitable_forex_lot(sym_info, equity, entry_est, sl_val, sig)

    for _ in range(3):
        current_tick = mt5.symbol_info_tick(broker_symbol)
        if not current_tick:
            continue
        expected_px = round(current_tick.ask if is_buy else current_tick.bid, digits)
        spread_now = abs(current_tick.ask - current_tick.bid)
        for filling in filling_modes:
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": broker_symbol,
                "volume": dynamic_lot,
                "type": mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
                "price": expected_px,
                "sl": round(sl_val, digits),
                "tp": round(tp_val, digits),
                "deviation": 50,
                "magic": 992026,
                "comment": f"Institutional_{action}",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": filling,
            }
            result = mt5.order_send(request)
            if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                fill_px = float(result.price or expected_px)
                slippage = round(abs(fill_px - expected_px), digits)
                record_telemetry(
                    {
                        "venue": "MT5",
                        "symbol": broker_symbol,
                        "side": action,
                        "lot": dynamic_lot,
                        "expected_price": expected_px,
                        "fill_price": fill_px,
                        "slippage": slippage,
                        "spread": round(spread_now, digits),
                        "ticket": int(result.order),
                    }
                )
                log.info(
                    f"MT5 FILLED: #{result.order} {broker_symbol} {action} lot={dynamic_lot} @ {fill_px} "
                    f"(slippage: {slippage}, spread: {spread_now:.{digits}f})"
                )
                return True, str(result.order)
            if result and result.retcode == 10030:
                continue
            retcode = result.retcode if result else "UNKNOWN"
            comment = result.comment if result else "No response"
            log.warning(f"MT5 order attempt failed: Retcode {retcode} ({comment})")
            break
        time.sleep(1)
    return False, "MAX_RETRIES_EXCEEDED"


def run_dual_executor() -> None:
    global expired_signal_counter
    if not SUPABASE_URL or not SUPABASE_KEY:
        log.error("Missing Supabase config.")
        return

    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    mt5_active = initialize_mt5()
    exchanges_dict = initialize_crypto_exchanges()
    sync_and_report_capital(supabase, mt5_active, exchanges_dict, send_report=True)
    log.info("Advanced Multi-Exchange Institutional Executor Online...")

    while True:
        try:
            if not check_latency_watchdog(mt5_active):
                time.sleep(10)
                continue

            closed_any = False
            if mt5_active:
                closed_any = reconcile_closed_mt5_deals()
                manage_active_mt5_positions_with_trailing_stop()
            manage_active_crypto_positions_with_trailing_stop(exchanges_dict)

            if closed_any or (time.monotonic() - last_balance_sync_ts) >= BALANCE_SYNC_INTERVAL_SEC:
                sync_and_report_capital(supabase, mt5_active, exchanges_dict, send_report=False)

            query = supabase.table("trade_signals").select("*").eq("status", "PENDING")
            if not mt5_active and exchanges_dict:
                query = query.eq("asset_type", "CRYPTO")
            res = query.order("created_at").limit(1).execute()
            signals = res.data or []
            for raw_sig in signals:
                if not isinstance(raw_sig, dict):
                    continue
                sig: dict[str, Any] = dict(raw_sig)
                sig_id = sig["id"]
                lock_res = (
                    supabase.table("trade_signals")
                    .update({"status": "LOCKED"})
                    .eq("id", sig_id)
                    .eq("status", "PENDING")
                    .execute()
                )
                if not lock_res.data:
                    continue

                try:
                    created_at = datetime.fromisoformat(str(sig["created_at"]).replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - created_at).total_seconds() > SIGNAL_MAX_AGE_SEC:
                        supabase.table("trade_signals").update(
                            {
                                "status": "EXPIRED",
                                "error_message": f"STALE_SIGNAL (>{SIGNAL_MAX_AGE_SEC}s)",
                            }
                        ).eq("id", sig_id).execute()
                        expired_signal_counter += 1
                        log.warning(f"Expired stale signal {sig_id} from queue.")
                        continue
                except Exception:
                    pass

                log.info(f"Processing locked signal #{sig_id}: {sig.get('symbol')} {sig.get('action')}")
                asset_type = str(sig.get("asset_type") or "FOREX").upper()
                if asset_type == "CRYPTO":
                    success, outcome = execute_crypto_order(exchanges_dict, sig)
                elif mt5_active:
                    success, outcome = execute_forex_order(sig)
                else:
                    supabase.table("trade_signals").update({"status": "PENDING"}).eq(
                        "id", sig_id
                    ).execute()
                    log.info(f"Released FOREX signal #{sig_id} back to PENDING (MT5 inactive here).")
                    continue

                if success:
                    sync_and_report_capital(supabase, mt5_active, exchanges_dict, send_report=False)
                else:
                    log.warning(f"Signal #{sig_id} not executed: {outcome}")
                    recent_execution_errors.append(outcome)
                    if len(recent_execution_errors) > 5:
                        recent_execution_errors.pop(0)
                    for alert in AILossDiagnostics.detect_anomalies(
                        recent_execution_errors, expired_signal_counter
                    ):
                        log.warning(f"[AI ANOMALY] {alert}")
                        send_telegram_message(f"⚠️ {alert}")

                payload: dict[str, Any] = {
                    "status": "EXECUTED" if success else "FAILED",
                    "error_message": outcome if not success else None,
                }
                if success and asset_type == "FOREX":
                    try:
                        payload["mt5_ticket"] = int(outcome)
                    except ValueError:
                        payload["mt5_ticket"] = outcome
                supabase.table("trade_signals").update(payload).eq("id", sig_id).execute()

            time.sleep(3)
        except KeyboardInterrupt:
            log.info("Stopping executor...")
            send_telegram_message("🛑 Executor stopped.")
            if mt5_active and MT5_AVAILABLE and mt5 is not None:
                mt5.shutdown()
            break
        except Exception as err:
            if _is_transient_net_err(err):
                log.warning(f"Transient network/API blip in executor loop: {err}")
                time.sleep(8)
            else:
                log.error(f"Executor loop exception: {err}")
                time.sleep(5)


if __name__ == "__main__":
    run_dual_executor()