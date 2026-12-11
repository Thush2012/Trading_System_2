import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any


class RiskManager:
    def __init__(
        self,
        risk_per_trade_pct: float = 0.01,
        max_daily_drawdown_pct: float = 0.03,
        cooldown_seconds: int = 14400,
        state_file: str = "data/risk_state.json",
        max_forex_lot_size: float = 0.50,
        min_forex_sl_pips: float = 15.0,
        max_crypto_notional_pct: float = 0.25,
    ) -> None:
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_daily_drawdown_pct = max_daily_drawdown_pct
        self.cooldown_duration = cooldown_seconds
        self.max_forex_lot_size = max_forex_lot_size
        self.min_forex_sl_pips = min_forex_sl_pips
        self.max_crypto_notional_pct = max_crypto_notional_pct
        self.state_path = Path(state_file)
        self.loss_streak_tracker: dict[str, int] = {}
        self.cooldown_expiry: dict[str, float] = {}
        self.loss_reasons: list[dict[str, Any]] = []
        self.load_state()

    def load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.loss_streak_tracker = {
                    str(k).upper(): int(v)
                    for k, v in raw.get("loss_streak_tracker", {}).items()
                }
                self.cooldown_expiry = {
                    str(k).upper(): float(v)
                    for k, v in raw.get("cooldown_expiry", {}).items()
                }
                reasons = raw.get("loss_reasons", [])
                if isinstance(reasons, list):
                    self.loss_reasons = [item for item in reasons if isinstance(item, dict)]
        except Exception:
            pass

    def save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "loss_streak_tracker": self.loss_streak_tracker,
                "cooldown_expiry": self.cooldown_expiry,
                "loss_reasons": self.loss_reasons[-200:],
            }
            tmp_path = self.state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.state_path)
        except Exception:
            pass

    @staticmethod
    def _pip_unit_for_symbol(symbol: str = "") -> float:
        return 0.01 if "JPY" in symbol.upper() else 0.0001

    @staticmethod
    def _clamp_ai_multiplier(ai_multiplier: float) -> float:
        return max(0.5, min(1.25, float(ai_multiplier)))

    def calculate_forex_lot_size(
        self,
        balance: float,
        entry_price: float,
        sl_price: float,
        pip_value_standard_lot: float = 10.0,
        symbol: str = "",
        ai_multiplier: float = 1.0,
        min_lot_size: float = 0.01,
        max_lot_size: float | None = None,
        min_sl_pips: float | None = None,
    ) -> float:
        if balance <= 0 or entry_price <= 0 or pip_value_standard_lot <= 0:
            return min_lot_size

        pip_size = self._pip_unit_for_symbol(symbol)
        floor_pips = self.min_forex_sl_pips if min_sl_pips is None else max(1.0, float(min_sl_pips))
        ceiling_lot = (
            self.max_forex_lot_size if max_lot_size is None else max(min_lot_size, float(max_lot_size))
        )
        effective_mult = self._clamp_ai_multiplier(ai_multiplier)

        raw_pips = abs(entry_price - sl_price) / pip_size
        pips_at_risk = max(raw_pips, floor_pips)
        if pips_at_risk <= 0:
            return min_lot_size

        dollar_risk = balance * self.risk_per_trade_pct * effective_mult
        raw_lot = dollar_risk / (pips_at_risk * pip_value_standard_lot)
        bounded_lot = max(min_lot_size, min(raw_lot, ceiling_lot))
        return round(bounded_lot, 2)

    def calculate_crypto_position_size(
        self,
        balance: float,
        entry_price: float,
        sl_price: float,
        ai_multiplier: float = 1.0,
        min_qty: float = 0.001,
        max_notional_pct: float | None = None,
    ) -> float:
        if balance <= 0 or entry_price <= 0:
            return 0.0
        risk_per_unit = abs(entry_price - sl_price)
        if risk_per_unit <= 0:
            return 0.0

        effective_mult = self._clamp_ai_multiplier(ai_multiplier)
        dollar_risk = balance * self.risk_per_trade_pct * effective_mult
        raw_qty = dollar_risk / risk_per_unit

        notional_cap_pct = (
            self.max_crypto_notional_pct if max_notional_pct is None else max(0.01, float(max_notional_pct))
        )
        max_notional_usd = balance * notional_cap_pct
        max_qty_by_notional = max_notional_usd / entry_price

        bounded_qty = min(raw_qty, max_qty_by_notional)
        if bounded_qty < min_qty:
            return 0.0
        return round(bounded_qty, 4)

    def record_trade_result(
        self,
        symbol: str,
        is_win: bool,
        loss_tag: str = "UNSPECIFIED",
        pnl: float = 0.0,
    ) -> None:
        now = time.time()
        sym = symbol.upper()
        if is_win:
            self.loss_streak_tracker[sym] = 0
            self.cooldown_expiry.pop(sym, None)
        else:
            streak = self.loss_streak_tracker.get(sym, 0) + 1
            self.loss_streak_tracker[sym] = streak
            self.loss_reasons.append(
                {"timestamp": now, "symbol": sym, "tag": loss_tag, "pnl": round(pnl, 2)}
            )
            if streak >= 2:
                self.cooldown_expiry[sym] = now + self.cooldown_duration
        self.save_state()

    def clear_symbol_cooldown(self, symbol: str) -> None:
        sym = symbol.upper()
        self.cooldown_expiry.pop(sym, None)
        self.loss_streak_tracker[sym] = 0
        self.save_state()

    def get_top_loss_reasons(self, limit: int = 3) -> list[tuple[str, int]]:
        counts = Counter(str(item.get("tag", "UNSPECIFIED")) for item in self.loss_reasons)
        return counts.most_common(limit)

    def is_symbol_on_cooldown(self, symbol: str) -> tuple[bool, str]:
        sym = symbol.upper()
        if sym in self.cooldown_expiry:
            remaining = self.cooldown_expiry[sym] - time.time()
            if remaining > 0:
                hours_left = remaining / 3600
                return True, f"Symbol on loss cooldown ({hours_left:.1f}h remaining)"
            self.cooldown_expiry.pop(sym, None)
            self.loss_streak_tracker[sym] = 0
            self.save_state()
        return False, "OK"

    @staticmethod
    def compute_two_stage_sl(
        is_buy: bool,
        entry_price: float,
        current_price: float,
        current_sl: float,
        peak_price: float,
        initial_sl: float,
        breakeven_r: float = 0.8,
        trail_pct: float = 0.004,
        digits: int = 5,
    ) -> float | None:
        risk_dist = abs(entry_price - initial_sl)
        if risk_dist <= 0:
            return None

        if is_buy:
            favorable_move = current_price - entry_price
            if favorable_move < (breakeven_r * risk_dist):
                return None
            candidate_sl = entry_price
            if favorable_move >= (1.2 * risk_dist):
                candidate_sl = max(entry_price, peak_price * (1.0 - trail_pct))
            candidate_sl = round(candidate_sl, digits)
            if candidate_sl > current_sl and candidate_sl < current_price:
                return candidate_sl
        else:
            favorable_move = entry_price - current_price
            if favorable_move < (breakeven_r * risk_dist):
                return None
            candidate_sl = entry_price
            if favorable_move >= (1.2 * risk_dist):
                candidate_sl = min(entry_price, peak_price * (1.0 + trail_pct))
            candidate_sl = round(candidate_sl, digits)
            if (candidate_sl < current_sl or current_sl == 0.0) and candidate_sl > current_price:
                return candidate_sl

        return None