from datetime import datetime, timezone
from typing import Any

import pandas as pd
import yfinance as yf

from core.ai_intelligence import AINewsSentimentGuard, AISetupScorer
from core.logger import setup_system_logger
from core.pro_tracker import ProTraderTracker

log = setup_system_logger("InstitutionalFilter")
pro_tracker = ProTraderTracker()


class InstitutionalFilterEngine:
    def __init__(self) -> None:
        self.seasonal_bias: dict[str, dict[int, float]] = {
            "USDJPY": {10: 1.05, 11: 1.0, 12: 0.95},
            "EURUSD": {10: 0.95, 11: 1.0, 12: 1.05},
            "BTCUSDT": {10: 1.20, 11: 1.15, 12: 1.0},
            "ETHUSDT": {10: 1.15, 11: 1.10, 12: 1.0},
        }
        self.ai_scorer = AISetupScorer(min_score_threshold=0.52)
        self.ai_news_guard = AINewsSentimentGuard(cache_ttl_sec=600)

    def check_news_sentiment_guard(self, symbol: str = "USD") -> tuple[bool, str]:
        """Uses cached AI macro sentiment check with deterministic news window fallback."""
        return self.ai_news_guard.check_macro_risk(symbol)

    def check_volatility_regime(self, df_base: pd.DataFrame) -> str:
        """Classifies current market volatility regime from ATR vs. rolling median."""
        if df_base is None or len(df_base) < 50:
            return "NORMAL"
        if not {"High", "Low"}.issubset(df_base.columns):
            return "NORMAL"

        atr_series = (df_base["High"] - df_base["Low"]).rolling(14).mean()
        current_atr = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else 0.0
        atr_median = float(atr_series.median()) if pd.notna(atr_series.median()) else 0.0

        if atr_median <= 0:
            return "NORMAL"
        if current_atr < (0.7 * atr_median):
            return "LOW_VOLATILITY_CHOP"
        if current_atr > (1.6 * atr_median):
            return "EXPLOSIVE_BREAKOUT"
        return "NORMAL"

    def compute_ema_extension_atr(self, df_base: pd.DataFrame, direction: str, ema_period: int = 20) -> float:
        if df_base is None or len(df_base) < ema_period + 5:
            return 0.0
        if not {"High", "Low", "Close"}.issubset(df_base.columns):
            return 0.0

        ema_series = df_base["Close"].ewm(span=ema_period, adjust=False).mean()
        atr_series = (df_base["High"] - df_base["Low"]).rolling(14).mean()
        close_price = float(df_base["Close"].iloc[-1])
        ema_val = float(ema_series.iloc[-1])
        atr_val = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else 0.0
        if atr_val <= 0:
            return 0.0

        if "BUY" in direction.upper():
            return max((close_price - ema_val) / atr_val, 0.0)
        return max((ema_val - close_price) / atr_val, 0.0)

    def check_ema_extension_guard(
        self,
        df_base: pd.DataFrame,
        direction: str,
        ema_period: int = 20,
        max_atr_extension: float = 1.5,
    ) -> tuple[bool, str]:
        """Prevents chasing overextended spikes far from the 20 EMA."""
        extension = self.compute_ema_extension_atr(df_base, direction, ema_period)
        if extension > max_atr_extension:
            return (
                False,
                f"LATE_EXTENSION: Price {extension:.2f}x ATR beyond EMA{ema_period} (max {max_atr_extension}x)",
            )
        return True, "Passed EMA Extension Guard"

    def check_structure_clearance(
        self,
        df_base: pd.DataFrame,
        direction: str,
        swing_lookback: int = 20,
        min_clearance_atr: float = 0.6,
    ) -> tuple[bool, str]:
        """Blocks entries directly into nearby opposing swing highs/lows."""
        if df_base is None or len(df_base) < swing_lookback + 2:
            return True, "Insufficient bars for structure clearance check"
        if not {"High", "Low", "Close"}.issubset(df_base.columns):
            return True, "Missing OHLC columns; structure check skipped"

        recent_window = df_base.iloc[-(swing_lookback + 1) : -1]
        swing_high = float(recent_window["High"].max())
        swing_low = float(recent_window["Low"].min())
        close_price = float(df_base["Close"].iloc[-1])

        atr_series = (df_base["High"] - df_base["Low"]).rolling(14).mean()
        atr_val = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else 0.0
        if atr_val <= 0:
            return True, "Zero ATR; structure check skipped"

        action = direction.upper()
        if "BUY" in action:
            room_to_resistance = (swing_high - close_price) / atr_val
            if 0 <= room_to_resistance < min_clearance_atr:
                return (
                    False,
                    f"STRUCTURE_BLOCK: Only {room_to_resistance:.2f}x ATR below swing high {swing_high:.5f}",
                )
        elif "SELL" in action:
            room_to_support = (close_price - swing_low) / atr_val
            if 0 <= room_to_support < min_clearance_atr:
                return (
                    False,
                    f"STRUCTURE_BLOCK: Only {room_to_support:.2f}x ATR above swing low {swing_low:.5f}",
                )

        return True, "Passed Structure Clearance"

    def check_spread_quality(
        self,
        df_base: pd.DataFrame,
        spread_price: float | None,
        max_spread_atr_ratio: float = 0.25,
    ) -> tuple[bool, str, float]:
        """Rejects entries when live spread consumes too much of current ATR."""
        if spread_price is None or spread_price <= 0:
            return True, "No spread data provided; passed", 0.0
        if df_base is None or len(df_base) < 15 or not {"High", "Low"}.issubset(df_base.columns):
            return True, "Insufficient bars for spread-ATR ratio", 0.0

        atr_series = (df_base["High"] - df_base["Low"]).rolling(14).mean()
        atr_val = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else 0.0
        if atr_val <= 0:
            return True, "Zero ATR; spread check skipped", 0.0

        ratio = spread_price / atr_val
        if ratio > max_spread_atr_ratio:
            return (
                False,
                f"WIDE_SPREAD: Spread/ATR ratio {ratio:.2f} exceeds {max_spread_atr_ratio:.2f}",
                ratio,
            )
        return True, "Passed Spread Quality Gate", ratio

    def check_intermarket_correlation(self, symbol: str, direction: str) -> tuple[bool, str]:
        try:
            sym = symbol.upper()
            dir_upper = direction.upper()
            if sym in ["EURUSD", "AUDUSD", "GBPUSD"]:
                dxy = yf.download("DX-Y.INI", period="5d", interval="1h", progress=False)
                if dxy is not None and not dxy.empty:
                    if isinstance(dxy.columns, pd.MultiIndex):
                        dxy.columns = dxy.columns.get_level_values(0)
                    if len(dxy) >= 5 and "Close" in dxy.columns:
                        dxy_trend = float(dxy["Close"].iloc[-1]) - float(dxy["Close"].iloc[-5])
                        if "BUY" in dir_upper and dxy_trend > 0:
                            return False, "Intermarket Conflict: DXY is bullish against USD-quote BUY"
                        if "SELL" in dir_upper and dxy_trend < 0:
                            return False, "Intermarket Conflict: DXY is bearish against USD-quote SELL"
        except Exception:
            pass
        return True, "Passed Correlation"

    def check_pro_alignment(self, symbol: str, direction: str) -> tuple[bool, str]:
        consensus = str(pro_tracker.get_pro_consensus(symbol)).upper()
        dir_upper = direction.upper()
        if consensus == "BULLISH" and "SELL" in dir_upper:
            return False, "Pro Filter: Conflict with professional trader long consensus."
        if consensus == "BEARISH" and "BUY" in dir_upper:
            return False, "Pro Filter: Conflict with professional trader short consensus."
        return True, "Passed Pro Alignment"

    def check_impulse_volume_confirmation(
        self,
        df_base: pd.DataFrame,
        direction: str,
        impulse_multiplier: float = 1.35,
        volume_multiplier: float = 1.20,
        lookback: int = 14,
    ) -> tuple[bool, str, float, float]:
        """Returns (passed, reason, impulse_ratio, volume_ratio)."""
        if df_base is None or len(df_base) < lookback + 2 or not {"Open", "Close"}.issubset(df_base.columns):
            return True, "Insufficient bars for impulse check; passed by default", 1.2, 1.1

        latest = df_base.iloc[-1]
        open_price = float(latest["Open"])
        close_price = float(latest["Close"])
        body_size = abs(close_price - open_price)

        action = direction.upper()
        if "BUY" in action and close_price <= open_price:
            return False, "Impulse Filter: Latest candle is not bullish for BUY signal", 0.0, 0.0
        if "SELL" in action and close_price >= open_price:
            return False, "Impulse Filter: Latest candle is not bearish for SELL signal", 0.0, 0.0

        rolling_body = (df_base["Close"] - df_base["Open"]).abs().rolling(lookback).mean()
        avg_body = float(rolling_body.iloc[-2]) if pd.notna(rolling_body.iloc[-2]) else 0.0
        impulse_ratio = (body_size / avg_body) if avg_body > 0 else 1.2

        if avg_body > 0 and body_size < (impulse_multiplier * avg_body):
            return (
                False,
                f"Impulse Filter: Weak candle body ({body_size:.5f} < {impulse_multiplier:.2f}x avg {avg_body:.5f})",
                impulse_ratio,
                1.0,
            )

        volume_ratio = 1.1
        if "Volume" in df_base.columns:
            current_vol = float(latest["Volume"])
            rolling_vol = df_base["Volume"].rolling(lookback).mean()
            avg_vol = float(rolling_vol.iloc[-2]) if pd.notna(rolling_vol.iloc[-2]) else 0.0
            volume_ratio = (current_vol / avg_vol) if avg_vol > 0 else 1.1
            if avg_vol > 0 and current_vol < (volume_multiplier * avg_vol):
                return (
                    False,
                    f"Volume Filter: Low volume ({current_vol:.1f} < {volume_multiplier:.2f}x avg {avg_vol:.1f})",
                    impulse_ratio,
                    volume_ratio,
                )

        return True, "Passed Impulse & Volume Confirmation", impulse_ratio, volume_ratio

    def validate_institutional_signal(self, row: dict[str, Any]) -> tuple[bool, str]:
        adx = float(row.get("adx", 26.0))
        if adx < 25.0:
            return False, f"REJECTED_LOW_ADX ({adx:.1f} < 25.0)"

        trend_1h = str(row.get("trend_1h", "BULLISH")).upper()
        trend_4h = str(row.get("trend_4h", "BULLISH")).upper()
        action = str(row.get("action", "")).upper()

        if "BUY" in action:
            if trend_1h != "BULLISH" or trend_4h != "BULLISH":
                return False, f"REJECTED_TREND_MISMATCH (1H: {trend_1h}, 4H: {trend_4h} for BUY)"
        elif "SELL" in action:
            if trend_1h != "BEARISH" or trend_4h != "BEARISH":
                return False, f"REJECTED_TREND_MISMATCH (1H: {trend_1h}, 4H: {trend_4h} for SELL)"

        return True, "PASSED_INSTITUTIONAL_FILTERS"

    def evaluate_institutional_confluence(
        self,
        symbol: str,
        direction: str,
        df_base: pd.DataFrame,
        row_data: dict[str, Any] | None = None,
        spread_price: float | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Runs deterministic institutional rules + AI setup probability scoring."""
        news_ok, news_reason = self.check_news_sentiment_guard(symbol)
        if not news_ok:
            return False, news_reason, {}

        regime = self.check_volatility_regime(df_base)
        if regime == "LOW_VOLATILITY_CHOP":
            return False, "COUNTER_CHOP: Blocked by Low Volatility Chop Regime", {}

        spread_ok, spread_reason, spread_ratio = self.check_spread_quality(df_base, spread_price)
        if not spread_ok:
            return False, spread_reason, {}

        ext_ok, ext_reason = self.check_ema_extension_guard(df_base, direction)
        if not ext_ok:
            return False, ext_reason, {}

        struct_ok, struct_reason = self.check_structure_clearance(df_base, direction)
        if not struct_ok:
            return False, struct_reason, {}

        impulse_ok, impulse_reason, impulse_ratio, volume_ratio = self.check_impulse_volume_confirmation(
            df_base, direction
        )
        if not impulse_ok:
            return False, impulse_reason, {}

        corr_passed, corr_reason = self.check_intermarket_correlation(symbol, direction)
        if not corr_passed:
            return False, corr_reason, {}

        pro_ok, pro_reason = self.check_pro_alignment(symbol, direction)
        if not pro_ok:
            return False, pro_reason, {}

        if row_data is not None:
            sig_ok, sig_reason = self.validate_institutional_signal(row_data)
            if not sig_ok:
                return False, sig_reason, {}

        ai_features: dict[str, Any] = {
            "adx": float(row_data.get("adx", 26.0)) if row_data else 26.0,
            "impulse_ratio": impulse_ratio,
            "volume_ratio": volume_ratio,
            "ema_extension_atr": self.compute_ema_extension_atr(df_base, direction),
            "spread_atr_ratio": spread_ratio,
            "trend_aligned": True,
        }
        ai_ok, ai_score, ai_reason = self.ai_scorer.evaluate_setup(ai_features)
        if not ai_ok:
            return False, ai_reason, {"ai_win_probability": ai_score}

        current_month = datetime.now(timezone.utc).month
        season_multiplier = self.seasonal_bias.get(symbol.upper(), {}).get(current_month, 1.0)
        meta: dict[str, Any] = {
            "volatility_regime": regime,
            "seasonal_multiplier": season_multiplier,
            "ai_win_probability": ai_score,
            "ai_features": ai_features,
        }
        return True, f"Passed Institutional Confluence ({ai_reason})", meta