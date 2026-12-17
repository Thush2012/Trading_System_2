import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import request as urllib_request

from core.logger import setup_system_logger

log = setup_system_logger("AIIntelligence")


class AISetupScorer:
    """
    Lightweight online probabilistic setup scorer.
    Learns feature weights incrementally from closed trade outcomes (win=1, loss=0)
    and persists learned weights to disk across restarts.
    """

    def __init__(
        self,
        learning_rate: float = 0.08,
        min_score_threshold: float = 0.52,
        state_file: str = "data/ai_scorer_state.json",
    ) -> None:
        self.learning_rate = learning_rate
        self.min_score_threshold = min_score_threshold
        self.state_path = Path(state_file)
        self.weights: dict[str, float] = {
            "bias": 0.10,
            "adx_norm": 0.65,
            "impulse_ratio": 0.45,
            "volume_ratio": 0.35,
            "ema_ext_penalty": -0.70,
            "spread_penalty": -0.80,
            "trend_aligned": 0.55,
        }
        self.samples_seen = 0
        self.load_state()

    def load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                saved_weights = raw.get("weights", {})
                if isinstance(saved_weights, dict):
                    for key in self.weights:
                        if key in saved_weights:
                            self.weights[key] = float(saved_weights[key])
                self.samples_seen = int(raw.get("samples_seen", self.samples_seen))
        except Exception as e:
            log.warning(f"Failed to load AI scorer state: {e}")

    def save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "weights": self.weights,
                "samples_seen": self.samples_seen,
            }
            tmp_path = self.state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.state_path)
        except Exception as e:
            log.warning(f"Failed to save AI scorer state: {e}")

    @staticmethod
    def extract_features(metrics: dict[str, Any]) -> dict[str, float]:
        adx = float(metrics.get("adx", 26.0))
        impulse_ratio = float(metrics.get("impulse_ratio", 1.2))
        volume_ratio = float(metrics.get("volume_ratio", 1.1))
        ema_ext_atr = float(metrics.get("ema_extension_atr", 0.5))
        spread_atr_ratio = float(metrics.get("spread_atr_ratio", 0.05))
        trend_aligned = 1.0 if bool(metrics.get("trend_aligned", True)) else 0.0

        return {
            "bias": 1.0,
            "adx_norm": min(max((adx - 20.0) / 30.0, 0.0), 1.5),
            "impulse_ratio": min(max(impulse_ratio - 1.0, -0.5), 1.5),
            "volume_ratio": min(max(volume_ratio - 1.0, -0.5), 1.5),
            "ema_ext_penalty": max(ema_ext_atr - 0.8, 0.0),
            "spread_penalty": max(spread_atr_ratio - 0.10, 0.0) * 4.0,
            "trend_aligned": trend_aligned,
        }

    def predict_win_probability(self, metrics: dict[str, Any]) -> float:
        feats = self.extract_features(metrics)
        logit = sum(self.weights[k] * feats[k] for k in self.weights)
        prob = 1.0 / (1.0 + math.exp(-max(min(logit, 12.0), -12.0)))
        return round(prob, 4)

    def evaluate_setup(self, metrics: dict[str, Any]) -> tuple[bool, float, str]:
        score = self.predict_win_probability(metrics)
        if score < self.min_score_threshold:
            return (
                False,
                score,
                f"AI_SETUP_REJECTED (WinProb {score:.1%} < {self.min_score_threshold:.1%})",
            )
        return True, score, f"AI_SETUP_APPROVED (WinProb {score:.1%})"

    def update_from_outcome(self, metrics: dict[str, Any], is_win: bool) -> None:
        """Online gradient step to adapt weights to live market feedback and persist state."""
        feats = self.extract_features(metrics)
        pred = self.predict_win_probability(metrics)
        target = 1.0 if is_win else 0.0
        error = target - pred

        for k in self.weights:
            self.weights[k] += self.learning_rate * error * feats[k]
        self.samples_seen += 1
        self.save_state()


class AILossDiagnostics:
    """Classifies losing trades into structured root causes and detects execution anomalies."""

    @staticmethod
    def classify_loss(trade_context: dict[str, Any]) -> str:
        ema_ext = float(trade_context.get("ema_extension_atr", 0.0))
        spread_ratio = float(trade_context.get("spread_atr_ratio", 0.0))
        regime = str(trade_context.get("volatility_regime", "NORMAL")).upper()
        max_favorable_r = float(trade_context.get("max_favorable_r", 0.0))
        duration_sec = float(trade_context.get("duration_sec", 9999.0))

        if spread_ratio > 0.22:
            return "WIDE_SPREAD"
        if ema_ext > 1.35:
            return "LATE_EXTENSION"
        if regime == "LOW_VOLATILITY_CHOP":
            return "COUNTER_CHOP"
        if duration_sec < 180 and regime == "EXPLOSIVE_BREAKOUT":
            return "NEWS_SPIKE"
        if max_favorable_r >= 0.55:
            return "WICK_STOPOUT"
        return "MOMENTUM_FAILURE"

    @staticmethod
    def detect_anomalies(recent_errors: list[str], expired_count: int) -> list[str]:
        alerts: list[str] = []
        if expired_count >= 3:
            alerts.append(f"Queue latency anomaly: {expired_count} stale signals expired recently.")
        if len(recent_errors) >= 3:
            alerts.append(f"Execution anomaly: {len(recent_errors)} consecutive order failures detected.")
        return alerts


class AINewsSentimentGuard:
    """
    Cached AI macro sentiment guard.
    Uses Gemini structured JSON output if GEMINI_API_KEY is configured, with a 10-minute
    cache and deterministic fallback so live execution loops never block.
    """

    def __init__(self, cache_ttl_sec: int = 600) -> None:
        self.cache_ttl_sec = cache_ttl_sec
        self._cache: dict[str, tuple[float, bool, str]] = {}
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "")
        self.openai_api_key = os.getenv("OPENAI_API_KEY", "")

    def check_macro_risk(self, symbol: str) -> tuple[bool, str]:
        sym = symbol.upper()
        now = time.time()
        cached = self._cache.get(sym)
        if cached and (now - cached[0]) < self.cache_ttl_sec:
            return cached[1], cached[2]

        utc_hour = datetime.now(timezone.utc).hour
        if utc_hour in [12, 13] and any(ccy in sym for ccy in ["USD", "EUR", "GBP", "XAU"]):
            res = (False, "Macro Guard: Peak US data release window active (12:00-13:59 timezone.utc)")
            self._cache[sym] = (now, res[0], res[1])
            return res

        if self.gemini_api_key:
            try:
                allowed, reason = self._query_gemini_sentiment(sym)
                self._cache[sym] = (now, allowed, reason)
                return allowed, reason
            except Exception as e:
                log.warning(f"AI sentiment fallback triggered for {sym}: {e}")

        res = (True, "AI Macro Sentiment Clear")
        self._cache[sym] = (now, res[0], res[1])
        return res

    def _query_gemini_sentiment(self, symbol: str) -> tuple[bool, str]:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:generateContent?key={self.gemini_api_key}"
        )
        prompt = (
            f"Assess immediate scheduled high-impact macroeconomic risk for trading {symbol} right now "
            f"(timezone.utc {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}). "
            'Respond strictly in JSON: {"safe_to_trade": true/false, "reason": "short summary"}.'
        )
        body = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
            }
        ).encode("utf-8")

        req = urllib_request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib_request.urlopen(req, timeout=4.0) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
            text = raw["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            safe = bool(parsed.get("safe_to_trade", True))
            reason = str(parsed.get("reason", "AI Sentiment Checked"))
            return safe, f"AI Macro Guard: {reason}"


def generate_ai_weekly_digest(
    deterministic_report: str,
    top_loss_reasons: list[tuple[str, int]],
    ai_samples_trained: int,
) -> str:
    """
    Appends an AI coaching insight block to the deterministic weekly report
    without modifying any verified numeric figures.
    """
    if not top_loss_reasons:
        coaching_note = (
            "• AI Coach Insight: No tagged losses logged this week. Maintain strict ADX (>25), "
            "EMA extension (<1.5x ATR), and two-stage break-even protection."
        )
    else:
        primary_tag, count = top_loss_reasons[0]
        advice_map = {
            "LATE_EXTENSION": "Tighten max EMA extension from 1.5x to 1.2x ATR to avoid buying/selling stretched spikes.",
            "COUNTER_CHOP": "Raise minimum ADX cutoff from 25.0 to 28.0 during low-volume sessions.",
            "WIDE_SPREAD": "Lower max spread-to-ATR threshold from 0.25 to 0.18 on volatile pairs.",
            "WICK_STOPOUT": "Move break-even trigger from 0.8R to 0.7R or widen initial SL by 0.2x ATR.",
            "NEWS_SPIKE": "Expand pre-news blackout buffer by 30 minutes around high-impact releases.",
            "MOMENTUM_FAILURE": "Require stronger impulse candle body (>1.45x rolling average).",
        }
        action_tip = advice_map.get(primary_tag, "Review top losing symbol cooldowns and session timing.")
        coaching_note = (
            f"• Top Loss Driver: {primary_tag} ({count} trades)\n"
            f"• AI Coach Action: {action_tip}\n"
            f"• Adaptive Model Updates: {ai_samples_trained} closed trades learned"
        )

    return f"{deterministic_report}\n\n🧠 AI PERFORMANCE DIAGNOSTICS\n{coaching_note}"