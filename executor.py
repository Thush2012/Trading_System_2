import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse
from urllib import request as urllib_request

import ccxt
import MetaTrader5 as mt5
import pytz
from dotenv import load_dotenv
from supabase import Client, create_client

from core.ai_intelligence import AILossDiagnostics, AISetupScorer, generate_ai_weekly_digest
from core.risk_manager import RiskManager

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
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
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "3"))
DAILY_PROFIT_TARGET_USD = float(os.getenv("DAILY_PROFIT_TARGET_USD", "10.00"))
DAILY_MAX_LOSS_CAP_USD = float(os.getenv("DAILY_MAX_LOSS_CAP_USD", "-10.00"))
WEEKLY_PROFIT_TARGET_USD = float(os.getenv("WEEKLY_PROFIT_TARGET_USD", "25.00"))
MAX_SPREAD_TO_SL_RATIO = float(os.getenv("MAX_SPREAD_TO_SL_RATIO", "0.60"))
SIGNAL_MAX_AGE_SEC = int(os.getenv("SIGNAL_MAX_AGE_SEC", "1800"))

LOCAL_TZ = pytz.timezone("Asia/Colombo")
TELEMETRY_PATH = Path("data/execution_telemetry.jsonl")

risk_mgr = RiskManager()
ai_scorer = AISetupScorer()
highest_prices_tracker: dict[str, float] = {}
initial_sl_tracker: dict[str, float] = {}
recent_execution_errors: list[str] = []
seen_deal_tickets: set[int] = set()
expired_signal_counter = 0
trading_paused = False
telegram_offset: int | None = None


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
        record = {"timestamp_utc": datetime.now(UTC).isoformat(), **event}
        with TELEMETRY_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as e:
        log.warning(f"Telemetry write error: {e}")


def is_execution_window_active(asset_type: str = "FOREX") -> tuple[bool, str]:
    if trading_paused:
        return False, "PAUSED_BY_TELEGRAM_KILL_SWITCH"
    now = datetime.now(LOCAL_TZ)
    if asset_type.upper() == "CRYPTO":
        return True, "24/7 Crypto Window Active"
    if now.weekday() >= 5:
        return False, "Weekend Standby (Saturday/Sunday)."
    return True, "24/5 Forex Window Active"


def check_daily_pnl_limits() -> tuple[bool, str, float]:
    if not mt5.terminal_info() or not mt5.terminal_info().connected:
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


def reconcile_closed_mt5_deals() -> None:
    try:
        if not mt5.terminal_info() or not mt5.terminal_info().connected:
            return
        deals = mt5.history_deals_get(datetime.now() - timedelta(days=2), datetime.now())
        if not deals:
            return
        for deal in deals:
            if deal.entry != mt5.DEAL_ENTRY_OUT:
                continue
            ticket = int(deal.ticket)
            if ticket in seen_deal_tickets:
                continue
            seen_deal_tickets.add(ticket)

            net_pnl = float(deal.profit + deal.swap + deal.commission)
            is_win = net_pnl > 0.0
            loss_tag = AILossDiagnostics.classify_loss({"max_favorable_r": 0.0}) if not is_win else "NONE"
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


def build_real_weekly_performance_report(
    supabase: Client,
    exchanges_dict: dict[str, Any],
    weekly_target_usd: float = WEEKLY_PROFIT_TARGET_USD,
) -> str:
    now_utc = datetime.now(UTC)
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
    try:
        if mt5.terminal_info() and mt5.terminal_info().connected:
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


def poll_telegram_commands(supabase: Client, exchanges_dict: dict[str, Any]) -> None:
    global telegram_offset, trading_paused
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        params: dict[str, Any] = {"timeout": 0, "allowed_updates": ["message"]}
        if telegram_offset is not None:
            params["offset"] = telegram_offset
        qs = urllib_parse.urlencode(params)
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?{qs}"
        with urllib_request.urlopen(url, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for upd in data.get("result", []):
            update_id = int(upd["update_id"])
            telegram_offset = update_id + 1
            msg = upd.get("message", {})
            chat_id = str(msg.get("chat", {}).get("id", ""))
            text = str(msg.get("text", "")).strip()
            if TELEGRAM_CHAT_ID and chat_id != TELEGRAM_CHAT_ID:
                continue
            if text.startswith("/pause"):
                trading_paused = True
                send_telegram_message("⏸️ Trading PAUSED via kill-switch.")
            elif text.startswith("/resume"):
                trading_paused = False
                send_telegram_message("▶️ Trading RESUMED.")
            elif text.startswith("/clear"):
                parts = text.split(maxsplit=1)
                if len(parts) == 2:
                    sym = parts[1].strip().upper()
                    risk_mgr.clear_symbol_cooldown(sym)
                    send_telegram_message(f"🔓 Cleared cooldown for {sym}.")
            elif text.startswith("/weekly"):
                report = build_real_weekly_performance_report(supabase, exchanges_dict)
                send_telegram_message(report)
            elif text.startswith("/status"):
                mt5_pos = mt5.positions_get() if mt5.terminal_info() else None
                pos_count = len(mt5_pos) if mt5_pos else 0
                _, _, daily_pnl = check_daily_pnl_limits()
                send_telegram_message(
                    f"📡 Status | Paused: {trading_paused} | MT5 Open: {pos_count} | "
                    f"Today PnL: ${daily_pnl:.2f} | AI Samples: {ai_scorer.samples_seen}"
                )
    except Exception:
        pass


def check_latency_watchdog(mt5_active: bool) -> bool:
    if not mt5_active:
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
            if success and mt5.terminal_info().connected:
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
                    "options": {"defaultType": "future"},
                }
            )
            ex.enable_demo_trading(True)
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
                    "options": {"defaultType": "swap"},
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
    if not mt5.terminal_info().trade_allowed:
        log.error("Algo Trading is DISABLED in MT5.")
        return False
    log.info(f"MT5 Connected | Account: {mt5.account_info().login} | Balance: ${mt5.account_info().balance:.2f}")
    return True


def manage_active_mt5_positions_with_trailing_stop() -> None:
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
            peak = max(peak, current_price) if is_buy else (min(peak, current_price) if peak != entry else current_price)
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


def manage_active_crypto_positions_with_trailing_stop(exchanges_dict: dict[str, Any]) -> None:
    for ex_name, exchange in exchanges_dict.items():
        try:
            positions = exchange.fetch_positions()
            for pos in positions:
                if float(pos.get("contracts", 0)) == 0:
                    continue
                symbol = pos["symbol"]
                entry_price = float(pos["entryPrice"])
                side = str(pos["side"]).lower()
                is_buy = side == "long"
                mark_price = float(pos.get("markPrice", entry_price))

                open_orders = exchange.fetch_open_orders(symbol)
                stop_orders = [o for o in open_orders if o["type"] in ["stop_market", "stop"]]
                if not stop_orders:
                    continue

                current_sl = float(stop_orders[0].get("triggerPrice", stop_orders[0].get("stopPrice", 0)))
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
                        exchange.cancel_order(so["id"], symbol)
                    exchange.create_order(
                        symbol,
                        "stop_market",
                        close_side,
                        pos["contracts"],
                        params={"stopPrice": new_sl, "triggerPrice": new_sl, "reduceOnly": True},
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
        if "/" in symbol_raw:
            symbol_ccxt = symbol_raw
        elif symbol_raw.endswith("USDT"):
            base = symbol_raw[:-4]
            symbol_ccxt = f"{base}/USDT:USDT" if target_exchange == "BINANCE" else f"{base}/USDT"
        else:
            symbol_ccxt = f"{symbol_raw}/USDT"

        if symbol_ccxt not in exchange.markets:
            alt_symbol = f"{symbol_raw[:-4]}/USDT" if symbol_raw.endswith("USDT") else f"{symbol_raw}/USDT"
            if alt_symbol in exchange.markets:
                symbol_ccxt = alt_symbol
            else:
                return False, f"SYMBOL_NOT_FOUND_CCXT_{symbol_ccxt}"

        on_cd, cd_msg = risk_mgr.is_symbol_on_cooldown(symbol_raw)
        if on_cd:
            return False, f"COOLDOWN_ACTIVE: {cd_msg}"

        open_pos = [p for p in exchange.fetch_positions([symbol_ccxt]) if float(p.get("contracts", 0)) > 0]
        if open_pos:
            return False, f"DUPLICATE_CRYPTO_POSITION_{symbol_ccxt}"

        ticker = exchange.fetch_ticker(symbol_ccxt)
        bid = float(ticker.get("bid") or 0.0)
        ask = float(ticker.get("ask") or 0.0)
        spread = abs(ask - bid) if (ask > 0 and bid > 0) else 0.0

        action = str(sig["action"]).upper()
        side = "buy" if "BUY" in action else "sell"
        close_side = "sell" if side == "buy" else "buy"
        expected_px = ask if side == "buy" else bid

        market_info = exchange.markets.get(symbol_ccxt, {})
        min_amt = float(market_info.get("limits", {}).get("amount", {}).get("min") or CRYPTO_QTY)
        qty = float(exchange.amount_to_precision(symbol_ccxt, max(CRYPTO_QTY, min_amt)))

        sl_raw = sig.get("sl")
        tp_raw = sig.get("tp")
        sl = float(sl_raw) if sl_raw is not None else (
            expected_px * (0.985 if side == "buy" else 1.015)
        )
        tp = float(tp_raw) if tp_raw is not None else (
            expected_px * (1.025 if side == "buy" else 0.975)
        )
        sl_px = float(exchange.price_to_precision(symbol_ccxt, sl))
        tp_px = float(exchange.price_to_precision(symbol_ccxt, tp))

        try:
            exchange.set_margin_mode("isolated", symbol_ccxt)
        except Exception:
            pass
        try:
            exchange.set_leverage(1, symbol_ccxt)
        except Exception:
            pass

        order = exchange.create_order(symbol=symbol_ccxt, type="market", side=side, amount=qty)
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

        stop_params = {"stopPrice": sl_px, "triggerPrice": sl_px, "reduceOnly": True, "workingType": "MARK_PRICE"}
        tp_params = {"stopPrice": tp_px, "triggerPrice": tp_px, "reduceOnly": True, "workingType": "MARK_PRICE"}
        exchange.create_order(symbol=symbol_ccxt, type="stop_market", side=close_side, amount=qty, params=stop_params)
        exchange.create_order(symbol=symbol_ccxt, type="take_profit_market", side=close_side, amount=qty, params=tp_params)
        return True, order_id
    except Exception as e:
        log.error(f"[{target_exchange}] Crypto order error for {sig.get('symbol')}: {e}")
        return False, str(e)


def execute_forex_order(sig: dict[str, Any]) -> tuple[bool, str]:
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
    sl_val = float(sl_raw) if sl_raw is not None and float(sl_raw) > 0 else (
        entry_est - default_sl_dist if is_buy else entry_est + default_sl_dist
    )
    tp_val = float(tp_raw) if tp_raw is not None and float(tp_raw) > 0 else (
        entry_est + (1.6 * abs(entry_est - sl_val)) if is_buy else entry_est - (1.6 * abs(entry_est - sl_val))
    )

    sl_dist = abs(entry_est - sl_val)
    live_spread = abs(tick.ask - tick.bid)
    if sl_dist > 0 and (live_spread / sl_dist) > MAX_SPREAD_TO_SL_RATIO:
        return False, f"WIDE_SPREAD: Spread ({live_spread:.5f}) > {MAX_SPREAD_TO_SL_RATIO:.0%} of SL distance"

    filling_modes = [mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN]
    account_info = mt5.account_info()
    balance = account_info.balance if account_info else 100.0
    dynamic_lot = risk_mgr.calculate_forex_lot_size(balance, entry_est, sl_val)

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
                        "expected_price": expected_px,
                        "fill_price": fill_px,
                        "slippage": slippage,
                        "spread": round(spread_now, digits),
                        "ticket": int(result.order),
                    }
                )
                log.info(
                    f"MT5 FILLED: #{result.order} {broker_symbol} {action} @ {fill_px} "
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
    log.info("Advanced Multi-Exchange Institutional Executor Online...")
    send_telegram_message("🟢 Multi-Exchange Executor Online.")

    while True:
        try:
            poll_telegram_commands(supabase, exchanges_dict)
            if not check_latency_watchdog(mt5_active):
                time.sleep(10)
                continue

            if mt5_active:
                reconcile_closed_mt5_deals()
                manage_active_mt5_positions_with_trailing_stop()
            manage_active_crypto_positions_with_trailing_stop(exchanges_dict)

            res = (
                supabase.table("trade_signals")
                .select("*")
                .eq("status", "PENDING")
                .order("created_at")
                .limit(1)
                .execute()
            )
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
                    if (datetime.now(UTC) - created_at).total_seconds() > SIGNAL_MAX_AGE_SEC:
                        supabase.table("trade_signals").update(
                            {"status": "EXPIRED", "error_message": f"STALE_SIGNAL (>{SIGNAL_MAX_AGE_SEC}s)"}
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
                    success, outcome = False, "MT5_NOT_CONNECTED"

                if not success:
                    log.warning(f"Signal #{sig_id} not executed: {outcome}")
                    recent_execution_errors.append(outcome)
                    if len(recent_execution_errors) > 5:
                        recent_execution_errors.pop(0)
                    for alert in AILossDiagnostics.detect_anomalies(
                        recent_execution_errors, expired_signal_counter
                    ):
                        log.warning(f"[AI ANOMALY] {alert}")
                        send_telegram_message(f"⚠️ {alert}")
                else:
                    recent_execution_errors.clear()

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
            if mt5_active:
                mt5.shutdown()
            break
        except Exception as err:
            log.error(f"Executor loop exception: {err}")
            time.sleep(5)


if __name__ == "__main__":
    run_dual_executor()