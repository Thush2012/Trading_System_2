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
    ) -> None:
        self.risk_per_trade_pct = risk_per_trade_pct
        self.max_daily_drawdown_pct = max_daily_drawdown_pct
        self.cooldown_duration = cooldown_seconds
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

    def calculate_forex_lot_size(
        self,
        balance: float,
        entry_price: float,
        sl_price: float,
        pip_value_standard_lot: float = 10.0,
    ) -> float:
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