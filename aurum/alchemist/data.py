"""Market data models, CSV/MT5 loaders, technical indicators, and synthetic XAUUSD generator."""

from __future__ import annotations

import csv
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    spread_points: float = 20.0  # 20 points = 2.0 pips on standard 2-digit XAUUSD


def parse_timestamp(raw: str) -> datetime:
    text = raw.strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y.%m.%d %H:%M:%S",
        "%Y.%m.%d %H:%M",
        "%Y-%m-%d %H:%M",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_candles_csv(path: str | Path) -> list[Candle]:
    """Load OHLCV candles exported from MT5 or standard CSV."""
    candles: list[Candle] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        sample = f.read(1024)
        f.seek(0)
        delimiter = "\t" if "\t" in sample else ","
        reader = csv.DictReader(f, delimiter=delimiter)
        field_map = {name.strip().lower().strip("<>"): name for name in (reader.fieldnames or [])}

        for row in reader:
            if "date" in field_map and "time" in field_map:
                ts = parse_timestamp(f"{row[field_map['date']]} {row[field_map['time']]}")
            else:
                ts_col = field_map.get("timestamp") or field_map.get("datetime") or field_map.get("time")
                if not ts_col:
                    raise ValueError(f"CSV missing timestamp column. Found: {reader.fieldnames}")
                ts = parse_timestamp(row[ts_col])

            vol_col = field_map.get("tickvol") or field_map.get("volume") or field_map.get("vol")
            spr_col = field_map.get("spread")
            candles.append(
                Candle(
                    timestamp=ts,
                    open=float(row[field_map["open"]]),
                    high=float(row[field_map["high"]]),
                    low=float(row[field_map["low"]]),
                    close=float(row[field_map["close"]]),
                    volume=float(row[vol_col]) if vol_col and row.get(vol_col) else 0.0,
                    spread_points=float(row[spr_col]) if spr_col and row.get(spr_col) else 20.0,
                )
            )
    candles.sort(key=lambda c: c.timestamp)
    return candles


def save_candles_csv(candles: list[Candle], path: str | Path) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume", "spread"])
        for c in candles:
            writer.writerow(
                [
                    c.timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    f"{c.open:.2f}",
                    f"{c.high:.2f}",
                    f"{c.low:.2f}",
                    f"{c.close:.2f}",
                    f"{c.volume:.1f}",
                    f"{c.spread_points:.1f}",
                ]
            )


def resample_candles(candles: list[Candle], minutes: int) -> list[Candle]:
    """Aggregate lower-timeframe candles into higher-timeframe candles (e.g., M15 -> H1)."""
    if not candles:
        return []
    buckets: dict[datetime, list[Candle]] = {}
    for c in candles:
        epoch = int(c.timestamp.timestamp())
        bucket_epoch = (epoch // (minutes * 60)) * (minutes * 60)
        bucket_ts = datetime.fromtimestamp(bucket_epoch, tz=timezone.utc)
        buckets.setdefault(bucket_ts, []).append(c)

    result: list[Candle] = []
    for ts in sorted(buckets.keys()):
        group = buckets[ts]
        result.append(
            Candle(
                timestamp=ts,
                open=group[0].open,
                high=max(g.high for g in group),
                low=min(g.low for g in group),
                close=group[-1].close,
                volume=sum(g.volume for g in group),
                spread_points=sum(g.spread_points for g in group) / len(group),
            )
        )
    return result


# ---------------------------------------------------------------------------
# Deterministic Technical Indicators (Zero External Dependencies)
# ---------------------------------------------------------------------------

def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def atr(candles: list[Candle], period: int = 14) -> list[float]:
    if not candles:
        return []
    trs: list[float] = []
    for i, c in enumerate(candles):
        if i == 0:
            trs.append(c.high - c.low)
        else:
            prev_c = candles[i - 1].close
            trs.append(max(c.high - c.low, abs(c.high - prev_c), abs(c.low - prev_c)))
    out = [trs[0]]
    alpha = 1.0 / period
    for tr in trs[1:]:
        out.append(out[-1] * (1.0 - alpha) + tr * alpha)
    return out


def rsi(values: list[float], period: int = 14) -> list[float]:
    if len(values) < 2:
        return [50.0] * len(values)
    gains = [0.0]
    losses = [0.0]
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[1 : period + 1]) / period if len(gains) > period else 0.0
    avg_loss = sum(losses[1 : period + 1]) / period if len(losses) > period else 0.0
    out = [50.0] * len(values)
    for i in range(period, len(values)):
        if i > period:
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0.0:
            out[i] = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def adx(candles: list[Candle], period: int = 14) -> list[float]:
    """Wilder ADX to distinguish clean Gold trends from dead chop."""
    n = len(candles)
    if n < period + 2:
        return [0.0] * n
    tr_list = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n

    for i in range(1, n):
        up = candles[i].high - candles[i - 1].high
        down = candles[i - 1].low - candles[i].low
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0
        tr_list[i] = max(
            candles[i].high - candles[i].low,
            abs(candles[i].high - candles[i - 1].close),
            abs(candles[i].low - candles[i - 1].close),
        )

    smooth_tr = sum(tr_list[1 : period + 1])
    smooth_plus = sum(plus_dm[1 : period + 1])
    smooth_minus = sum(minus_dm[1 : period + 1])
    dx_vals = [0.0] * n

    for i in range(period, n):
        if i > period:
            smooth_tr = smooth_tr - (smooth_tr / period) + tr_list[i]
            smooth_plus = smooth_plus - (smooth_plus / period) + plus_dm[i]
            smooth_minus = smooth_minus - (smooth_minus / period) + minus_dm[i]
        if smooth_tr <= 0:
            continue
        pdi = 100.0 * (smooth_plus / smooth_tr)
        mdi = 100.0 * (smooth_minus / smooth_tr)
        denom = pdi + mdi
        dx_vals[i] = (100.0 * abs(pdi - mdi) / denom) if denom > 0 else 0.0

    adx_vals = [0.0] * n
    start = period * 2
    if start < n:
        adx_vals[start] = sum(dx_vals[period : start + 1]) / period
        for i in range(start + 1, n):
            adx_vals[i] = (adx_vals[i - 1] * (period - 1) + dx_vals[i]) / period
    return adx_vals


def generate_synthetic_xauusd(
    bars: int = 6000,
    timeframe_minutes: int = 15,
    start_price: float = 2650.0,
    seed: int = 42,
) -> list[Candle]:
    """Generate realistic multi-regime XAUUSD candles for offline pipeline verification.

    Includes Asian low-vol consolidation, London/NY expansion trends, mean-reversion
    liquidity sweeps, and occasional macro volatility spikes. Never use synthetic
    results as proof of real alpha — always validate on exported MT5 broker history.
    """
    rng = random.Random(seed)
    ts = datetime(2025, 1, 2, 0, 0, tzinfo=timezone.utc)
    price = start_price
    candles: list[Candle] = []

    regime = "RANGING"
    regime_bars_left = 80
    drift = 0.0

    for _ in range(bars):
        # Skip weekend market closure (Fri 22:00 UTC -> Sun 23:00 UTC)
        while ts.weekday() == 5 or (ts.weekday() == 6 and ts.hour < 23) or (ts.weekday() == 4 and ts.hour >= 22):
            ts += timedelta(minutes=timeframe_minutes)

        regime_bars_left -= 1
        if regime_bars_left <= 0:
            regime = rng.choices(["TREND_UP", "TREND_DOWN", "RANGING"], weights=[0.35, 0.30, 0.35])[0]
            regime_bars_left = rng.randint(40, 140)
            if regime == "TREND_UP":
                drift = rng.uniform(0.18, 0.45)
            elif regime == "TREND_DOWN":
                drift = -rng.uniform(0.18, 0.45)
            else:
                drift = 0.0

        hour = ts.hour
        # Realistic Gold session volatility profile (London 7-11 UTC, NY 12-17 UTC)
        if 12 <= hour <= 16:
            vol = 2.6
            spread_pts = rng.uniform(16.0, 26.0)
        elif 7 <= hour <= 11:
            vol = 2.0
            spread_pts = rng.uniform(15.0, 24.0)
        else:
            vol = 0.95
            spread_pts = rng.uniform(22.0, 34.0)

        # Occasional shock spike (simulates macro release)
        if rng.random() < 0.004:
            vol *= 3.2

        # Slight pullback mean-reversion inside trends
        noise = rng.gauss(0.0, vol)
        open_p = price
        close_p = max(1000.0, open_p + drift + noise)
        wick_up = abs(rng.gauss(0.0, vol * 0.55))
        wick_dn = abs(rng.gauss(0.0, vol * 0.55))
        high_p = max(open_p, close_p) + wick_up
        low_p = min(open_p, close_p) - wick_dn

        candles.append(
            Candle(
                timestamp=ts,
                open=round(open_p, 2),
                high=round(high_p, 2),
                low=round(low_p, 2),
                close=round(close_p, 2),
                volume=round(vol * rng.uniform(400, 1400), 1),
                spread_points=round(spread_pts, 1),
            )
        )
        price = close_p
        ts += timedelta(minutes=timeframe_minutes)

    return candles
