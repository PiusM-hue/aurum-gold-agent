"""Three deterministic A+ Gold (XAUUSD) strategy engines for ALCHEMIST & MIDAS."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from aurum.alchemist.data import Candle, adx, atr, ema, rsi


@dataclass(frozen=True)
class Signal:
    strategy: str
    direction: str  # "BUY" | "SELL"
    entry: float
    stop_loss: float
    take_profit: float
    confluence_score: float  # 0.0 - 1.0
    reason: str


class Strategy(Protocol):
    name: str

    def generate_signals(self, candles: list[Candle]) -> dict[int, Signal]:
        """Return a mapping of bar_index -> Signal (evaluated strictly at bar close)."""
        ...


def _is_active_gold_session(hour_utc: int) -> bool:
    """Trade high-liquidity London + NY sessions (07:00 - 19:00 UTC)."""
    return 7 <= hour_utc <= 19


class TrendPullbackStrategy:
    """A+ Multi-Confluence Trend Pullback Engine.

    Rules (no mediocre trades):
    - Higher-timeframe trend alignment via EMA20 / EMA50 / EMA200 stack
    - ADX >= 22 confirms genuine directional trend (filters out chop)
    - Price pulls back into EMA20 zone and prints a strong directional rejection bar
    - RSI confirms healthy momentum without extreme exhaustion
    - Hard SL behind swing/ATR buffer; asymmetric TP = 1.8R
    """

    name = "trend_pullback"

    def __init__(
        self,
        rr_ratio: float = 1.8,
        min_adx: float = 22.0,
        sl_atr_mult: float = 1.35,
        enforce_session: bool = True,
        min_atr_pct: float = 0.0002,
    ) -> None:
        self.rr_ratio = rr_ratio
        self.min_adx = min_adx
        self.sl_atr_mult = sl_atr_mult
        self.enforce_session = enforce_session
        self.min_atr_pct = min_atr_pct

    def generate_signals(self, candles: list[Candle]) -> dict[int, Signal]:
        if len(candles) < 210:
            return {}
        closes = [c.close for c in candles]
        ema20 = ema(closes, 20)
        ema50 = ema(closes, 50)
        ema200 = ema(closes, 200)
        atr14 = atr(candles, 14)
        rsi14 = rsi(closes, 14)
        adx14 = adx(candles, 14)

        signals: dict[int, Signal] = {}
        for i in range(205, len(candles)):
            c = candles[i]
            if self.enforce_session and not _is_active_gold_session(c.timestamp.hour):
                continue
            cur_atr = atr14[i]
            if c.close <= 0 or cur_atr <= 0 or (cur_atr / c.close) < self.min_atr_pct or adx14[i] < self.min_adx:
                continue

            bar_range = c.high - c.low
            if bar_range <= 0:
                continue
            body = abs(c.close - c.open)
            body_ratio = body / bar_range

            # Bullish A+ Pullback Rejection
            bull_stack = ema20[i] > ema50[i] > ema200[i] and ema20[i] > ema20[i - 3]
            if bull_stack and c.close > c.open:
                touched_zone = c.low <= ema20[i] + cur_atr * 0.25 and c.low >= ema50[i] - cur_atr * 0.4
                strong_close = c.close > ema20[i] and body_ratio >= 0.45
                rsi_ok = 46.0 <= rsi14[i] <= 68.0
                if touched_zone and strong_close and rsi_ok:
                    swing_low = min(candles[j].low for j in range(i - 4, i + 1))
                    sl = min(swing_low - cur_atr * 0.25, c.close - cur_atr * self.sl_atr_mult)
                    risk = c.close - sl
                    if (cur_atr * 0.5) <= risk <= (cur_atr * 3.0):
                        tp = c.close + risk * self.rr_ratio
                        signals[i] = Signal(
                            strategy=self.name,
                            direction="BUY",
                            entry=c.close,
                            stop_loss=round(sl, 5),
                            take_profit=round(tp, 5),
                            confluence_score=min(1.0, 0.65 + (adx14[i] - self.min_adx) / 60.0),
                            reason=f"Bull EMA stack + pullback bounce (ADX={adx14[i]:.1f}, RSI={rsi14[i]:.1f})",
                        )

            # Bearish A+ Pullback Rejection
            bear_stack = ema20[i] < ema50[i] < ema200[i] and ema20[i] < ema20[i - 3]
            if bear_stack and c.close < c.open:
                touched_zone = c.high >= ema20[i] - cur_atr * 0.25 and c.high <= ema50[i] + cur_atr * 0.4
                strong_close = c.close < ema20[i] and body_ratio >= 0.45
                rsi_ok = 32.0 <= rsi14[i] <= 54.0
                if touched_zone and strong_close and rsi_ok:
                    swing_high = max(candles[j].high for j in range(i - 4, i + 1))
                    sl = max(swing_high + cur_atr * 0.25, c.close + cur_atr * self.sl_atr_mult)
                    risk = sl - c.close
                    if (cur_atr * 0.5) <= risk <= (cur_atr * 3.0):
                        tp = c.close - risk * self.rr_ratio
                        signals[i] = Signal(
                            strategy=self.name,
                            direction="SELL",
                            entry=c.close,
                            stop_loss=round(sl, 5),
                            take_profit=round(tp, 5),
                            confluence_score=min(1.0, 0.65 + (adx14[i] - self.min_adx) / 60.0),
                            reason=f"Bear EMA stack + pullback reject (ADX={adx14[i]:.1f}, RSI={rsi14[i]:.1f})",
                        )

        return signals


class LiquiditySweepStrategy:
    """SMC-Inspired Liquidity Sweep + Reclaim Engine (inspired by Video 2).

    Rules:
    - Identifies recent N-bar structural high/low liquidity pool
    - Current candle sweeps beyond the level (stop hunt) AND closes decisively back inside
    - Higher-timeframe EMA200 bias alignment (only sweeps WITH macro trend)
    - Hard SL just beyond the sweep wick; asymmetric TP = 1.8R
    """

    name = "liquidity_sweep"

    def __init__(self, lookback: int = 20, rr_ratio: float = 1.8) -> None:
        self.lookback = lookback
        self.rr_ratio = rr_ratio

    def generate_signals(self, candles: list[Candle]) -> dict[int, Signal]:
        if len(candles) < 210:
            return {}
        closes = [c.close for c in candles]
        ema50 = ema(closes, 50)
        ema200 = ema(closes, 200)
        atr14 = atr(candles, 14)

        signals: dict[int, Signal] = {}
        for i in range(205, len(candles)):
            c = candles[i]
            if not _is_active_gold_session(c.timestamp.hour):
                continue
            cur_atr = atr14[i]
            bar_range = c.high - c.low
            if cur_atr < 1.2 or bar_range <= 0:
                continue

            prior_low = min(candles[j].low for j in range(i - self.lookback, i))
            prior_high = max(candles[j].high for j in range(i - self.lookback, i))

            # Bullish sweep of sell-side liquidity + reclaim in uptrend
            lower_wick = min(c.open, c.close) - c.low
            if (
                ema50[i] > ema200[i]
                and c.low < prior_low - cur_atr * 0.1
                and c.close > prior_low
                and c.close > c.open
                and lower_wick >= bar_range * 0.35
            ):
                sl = c.low - cur_atr * 0.35
                risk = c.close - sl
                if 1.2 <= risk <= cur_atr * 3.0:
                    signals[i] = Signal(
                        strategy=self.name,
                        direction="BUY",
                        entry=c.close,
                        stop_loss=round(sl, 2),
                        take_profit=round(c.close + risk * self.rr_ratio, 2),
                        confluence_score=0.80,
                        reason=f"Sell-side sweep below {prior_low:.2f} + reclaim",
                    )

            # Bearish sweep of buy-side liquidity + reclaim in downtrend
            upper_wick = c.high - max(c.open, c.close)
            if (
                ema50[i] < ema200[i]
                and c.high > prior_high + cur_atr * 0.1
                and c.close < prior_high
                and c.close < c.open
                and upper_wick >= bar_range * 0.35
            ):
                sl = c.high + cur_atr * 0.35
                risk = sl - c.close
                if 1.2 <= risk <= cur_atr * 3.0:
                    signals[i] = Signal(
                        strategy=self.name,
                        direction="SELL",
                        entry=c.close,
                        stop_loss=round(sl, 2),
                        take_profit=round(c.close - risk * self.rr_ratio, 2),
                        confluence_score=0.80,
                        reason=f"Buy-side sweep above {prior_high:.2f} + reclaim",
                    )

        return signals


class SessionBreakoutStrategy:
    """Asian Range -> London/NY Expansion Breakout Engine.

    Rules:
    - Measures Asian session box (00:00 - 06:45 UTC)
    - Requires a tight, coiled Asian box (between 1.2x and 6.0x ATR)
    - During London/NY (07:00 - 16:00 UTC), enters on a strong momentum close outside the box
      aligned with EMA100 macro trend
    - Hard SL inside the box / ATR buffer; asymmetric TP = 1.7R
    """

    name = "session_breakout"

    def __init__(self, rr_ratio: float = 1.7) -> None:
        self.rr_ratio = rr_ratio

    def generate_signals(self, candles: list[Candle]) -> dict[int, Signal]:
        if len(candles) < 120:
            return {}
        closes = [c.close for c in candles]
        ema100 = ema(closes, 100)
        atr14 = atr(candles, 14)

        # Precompute Asian session high/low per UTC date
        asian_ranges: dict[str, tuple[float, float]] = {}
        for c in candles:
            if 0 <= c.timestamp.hour <= 6:
                day = c.timestamp.strftime("%Y-%m-%d")
                if day not in asian_ranges:
                    asian_ranges[day] = (c.high, c.low)
                else:
                    hi, lo = asian_ranges[day]
                    asian_ranges[day] = (max(hi, c.high), min(lo, c.low))

        signals: dict[int, Signal] = {}
        traded_direction_day: set[tuple[str, str]] = set()

        for i in range(105, len(candles)):
            c = candles[i]
            prev = candles[i - 1]
            if not (7 <= c.timestamp.hour <= 16):
                continue
            day = c.timestamp.strftime("%Y-%m-%d")
            if day not in asian_ranges:
                continue
            box_hi, box_lo = asian_ranges[day]
            box_size = box_hi - box_lo
            cur_atr = atr14[i]
            if cur_atr < 1.0 or not (cur_atr * 1.2 <= box_size <= cur_atr * 6.0):
                continue

            bar_range = c.high - c.low
            if bar_range <= 0:
                continue
            body_ratio = abs(c.close - c.open) / bar_range

            # Bullish breakout out of Asian box
            if (
                (day, "BUY") not in traded_direction_day
                and prev.close <= box_hi
                and c.close > box_hi + cur_atr * 0.15
                and c.close > ema100[i]
                and body_ratio >= 0.55
            ):
                sl = max(box_lo, c.close - cur_atr * 1.6)
                risk = c.close - sl
                if 1.2 <= risk <= cur_atr * 3.0:
                    traded_direction_day.add((day, "BUY"))
                    signals[i] = Signal(
                        strategy=self.name,
                        direction="BUY",
                        entry=c.close,
                        stop_loss=round(sl, 2),
                        take_profit=round(c.close + risk * self.rr_ratio, 2),
                        confluence_score=0.78,
                        reason=f"London/NY breakout above Asian high {box_hi:.2f}",
                    )

            # Bearish breakout out of Asian box
            if (
                (day, "SELL") not in traded_direction_day
                and prev.close >= box_lo
                and c.close < box_lo - cur_atr * 0.15
                and c.close < ema100[i]
                and body_ratio >= 0.55
            ):
                sl = min(box_hi, c.close + cur_atr * 1.6)
                risk = sl - c.close
                if 1.2 <= risk <= cur_atr * 3.0:
                    traded_direction_day.add((day, "SELL"))
                    signals[i] = Signal(
                        strategy=self.name,
                        direction="SELL",
                        entry=c.close,
                        stop_loss=round(sl, 2),
                        take_profit=round(c.close - risk * self.rr_ratio, 2),
                        confluence_score=0.78,
                        reason=f"London/NY breakout below Asian low {box_lo:.2f}",
                    )

        return signals


def get_all_strategies() -> list[Strategy]:
    return [
        TrendPullbackStrategy(),
        LiquiditySweepStrategy(),
        SessionBreakoutStrategy(),
    ]
