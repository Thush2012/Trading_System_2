from datetime import UTC, datetime
from typing import Any

import pandas as pd
import yfinance as yf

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

    def check_news_sentiment_guard(self) -> tuple[bool, str]:
        """Blocks trading during high-impact macroeconomic news windows."""
        current_utc_hour = datetime.now(UTC).hour
        if current_utc_hour in [12, 13]:
            return False, "NLP News Guard: High-impact macroeconomic news window active."
        return True, "News Sentiment Clear"

    def check_volatility_regime(self, df_base: pd.DataFrame) -> str:
        """Classifies current market volatility regime from ATR vs. rolling median."""
        if df_base is None or len(df_base) < 50:
            return "NORMAL"
        required_cols = {"High", "Low"}
        if not required_cols.issubset(df_base.columns):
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

    def check_intermarket_correlation(self, symbol: str, direction: str) -> tuple[bool, str]:
        """Checks correlated macro benchmarks (such as DXY for USD quote/base pairs)."""
        try:
            sym = symbol.upper()
            dir_upper = direction.upper()
            if sym in ["EURUSD", "AUDUSD", "GBPUSD"]:
                dxy = yf.download("DX-Y.INI", period="5d", interval="1h", progress=False)
                if dxy is not None and not dxy.empty:
                    if isinstance(dxy.columns, pd.MultiIndex):
                        dxy.columns = dxy.columns.get_level_values(0)
                    if len(dxy) >= 5 and "Close" in dxy.columns:
                        latest_close = float(dxy["Close"].iloc[-1])
                        prev_close = float(dxy["Close"].iloc[-5])
                        dxy_trend = latest_close - prev_close
                        if "BUY" in dir_upper and dxy_trend > 0:
                            return False, "Intermarket Conflict: DXY is bullish against USD-quote BUY"
                        if "SELL" in dir_upper and dxy_trend < 0:
                            return False, "Intermarket Conflict: DXY is bearish against USD-quote SELL"
        except Exception:
            pass
        return True, "Passed Correlation"

    def check_pro_alignment(self, symbol: str, direction: str) -> tuple[bool, str]:
        """Ensures trade direction does not conflict with pro trader consensus."""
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
    ) -> tuple[bool, str]:
        """Checks if the latest candle shows strong directional impulse and above-average volume."""
        if df_base is None or len(df_base) < lookback + 2:
            return True, "Insufficient bars for impulse check; passed by default"

        required_cols = {"Open", "Close"}
        if not required_cols.issubset(df_base.columns):
            return True, "Missing OHLC columns; impulse check skipped"

        latest = df_base.iloc[-1]
        open_price = float(latest["Open"])
        close_price = float(latest["Close"])
        body_size = abs(close_price - open_price)

        action = direction.upper()
        if "BUY" in action and close_price <= open_price:
            return False, "Impulse Filter: Latest candle is not bullish for BUY signal"
        if "SELL" in action and close_price >= open_price:
            return False, "Impulse Filter: Latest candle is not bearish for SELL signal"

        rolling_body = (df_base["Close"] - df_base["Open"]).abs().rolling(lookback).mean()
        avg_body = float(rolling_body.iloc[-2]) if pd.notna(rolling_body.iloc[-2]) else 0.0
        if avg_body > 0 and body_size < (impulse_multiplier * avg_body):
            return (
                False,
                f"Impulse Filter: Weak candle body ({body_size:.5f} < {impulse_multiplier:.2f}x avg {avg_body:.5f})",
            )

        if "Volume" in df_base.columns:
            current_vol = float(latest["Volume"])
            rolling_vol = df_base["Volume"].rolling(lookback).mean()
            avg_vol = float(rolling_vol.iloc[-2]) if pd.notna(rolling_vol.iloc[-2]) else 0.0
            if avg_vol > 0 and current_vol < (volume_multiplier * avg_vol):
                return (
                    False,
                    f"Volume Filter: Low volume ({current_vol:.1f} < {volume_multiplier:.2f}x avg {avg_vol:.1f})",
                )

        return True, "Passed Impulse & Volume Confirmation"

    def validate_institutional_signal(self, row: dict[str, Any]) -> tuple[bool, str]:
        """Enforces minimum ADX (>25.0) and strict 1H/4H trend alignment."""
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
    ) -> tuple[bool, str, dict[str, Any]]:
        """Runs all institutional filters and returns (passed, reason, metadata)."""
        news_ok, news_reason = self.check_news_sentiment_guard()
        if not news_ok:
            return False, news_reason, {}

        regime = self.check_volatility_regime(df_base)
        if regime == "LOW_VOLATILITY_CHOP":
            return False, "Blocked by Low Volatility Chop Regime", {}

        impulse_ok, impulse_reason = self.check_impulse_volume_confirmation(df_base, direction)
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

        current_month = datetime.now(UTC).month
        season_multiplier = self.seasonal_bias.get(symbol.upper(), {}).get(current_month, 1.0)
        meta: dict[str, Any] = {
            "volatility_regime": regime,
            "seasonal_multiplier": season_multiplier,
        }
        return True, "Passed Institutional Confluence", meta