import time
from collections import Counter
from typing import Any


class RiskManager:
    def __init__(
        self,
        risk_per_trade_pct: float = 0.01,
        max_daily_drawdown_pct: float = 0.03,
        cooldown_seconds: int = 14400,
    ) -> None:
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_daily_drawdown_pct = max_daily_drawdown_pct
        self.loss_streak_tracker: dict[str, int] = {}
        self.cooldown_expiry: dict[str, float] = {}
        self.cooldown_duration = cooldown_seconds
        self.loss_reasons: list[dict[str, Any]] = []

    def calculate_forex_lot_size(
        self,
        balance: float,
        entry_price: float,
        sl_price: float,
        pip_value_standard_lot: float = 10.0,
    ) -> float:
        """Calculates MT5 lot size based on pip distance."""
        dollar_risk = balance * self.risk_per_trade_pct
        price_distance = abs(entry_price - sl_price)
        pips_at_risk = price_distance / 0.0001
        if pips_at_risk <= 0:
            return 0.01
        lot_size = dollar_risk / (pips_at_risk * pip_value_standard_lot)
        return max(0.01, round(lot_size, 2))

    def calculate_crypto_position_size(
        self,
        balance: float,
        entry_price: float,
        sl_price: float,
    ) -> float:
        """Calculates coin quantity based on stop distance."""
        dollar_risk = balance * self.risk_per_trade_pct
        risk_per_unit = abs(entry_price - sl_price)
        if risk_per_unit <= 0:
            return 0.0
        quantity = dollar_risk / risk_per_unit
        return round(quantity, 4)

    def record_trade_result(
        self,
        symbol: str,
        is_win: bool,
        loss_tag: str = "UNSPECIFIED",
        pnl: float = 0.0,
    ) -> None:
        """Tracks consecutive losses, applies cooldowns, and logs loss-reason tags."""
        now = time.time()
        sym = symbol.upper()
        if is_win:
            self.loss_streak_tracker[sym] = 0
            if sym in self.cooldown_expiry:
                del self.cooldown_expiry[sym]
        else:
            streak = self.loss_streak_tracker.get(sym, 0) + 1
            self.loss_streak_tracker[sym] = streak
            self.loss_reasons.append(
                {"timestamp": now, "symbol": sym, "tag": loss_tag, "pnl": round(pnl, 2)}
            )
            if streak >= 2:
                self.cooldown_expiry[sym] = now + self.cooldown_duration

    def get_top_loss_reasons(self, limit: int = 3) -> list[tuple[str, int]]:
        """Returns the most frequent loss tags for diagnostics."""
        counts = Counter(item["tag"] for item in self.loss_reasons)
        return counts.most_common(limit)

    def is_symbol_on_cooldown(self, symbol: str) -> tuple[bool, str]:
        """Checks if a symbol is currently locked out due to recent losses."""
        sym = symbol.upper()
        if sym in self.cooldown_expiry:
            remaining = self.cooldown_expiry[sym] - time.time()
            if remaining > 0:
                hours_left = remaining / 3600
                return True, f"Symbol on loss cooldown ({hours_left:.1f}h remaining)"
            del self.cooldown_expiry[sym]
            self.loss_streak_tracker[sym] = 0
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
        """
        Stage 1: Moves SL to break-even once price reaches `breakeven_r` of initial risk.
        Stage 2: Trails behind peak/trough by `trail_pct` once past 1.2R.
        Returns new SL price if an update is warranted, else None.
        """
        risk_dist = abs(entry_price - initial_sl)
        if risk_dist <= 0:
            return None

        if is_buy:
            favorable_move = current_price - entry_price
            if favorable_move < (breakeven_r * risk_dist):
                return None

            # Stage 1: Break-even lock
            candidate_sl = entry_price
            # Stage 2: Dynamic trailing after 1.2R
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