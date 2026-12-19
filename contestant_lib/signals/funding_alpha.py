"""Funding-rate firewall & contrarian carry signals."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from aa_sdk import FundingEvent, Kline

HOUR_MS = 3_600_000


@dataclass(frozen=True)
class FundingMetrics:
    ann_24h: float
    ann_72h: float
    latest_ann: float
    neg_streak: int
    pos_streak: int
    sample_count: int


def compute_funding_metrics(
    events: Sequence[FundingEvent],
    clock_ms: int,
) -> FundingMetrics:
    """Compute strictly causal trailing 24h & 72h annualized funding across any cadence."""
    valid = [e for e in events if e.funding_ts_ms <= clock_ms]
    if not valid:
        return FundingMetrics(0.0, 0.0, 0.0, 0, 0, 0)
    valid.sort(key=lambda e: e.funding_ts_ms)

    cut_24 = clock_ms - 24 * HOUR_MS
    cut_72 = clock_ms - 72 * HOUR_MS

    sum_24 = sum(float(e.rate) for e in valid if e.funding_ts_ms > cut_24)
    sum_72 = sum(float(e.rate) for e in valid if e.funding_ts_ms > cut_72)
    ann_24h = sum_24 * 365.0
    ann_72h = (sum_72 / 3.0) * 365.0

    # Infer cadence of latest event (default 8h)
    if len(valid) >= 2:
        dt_h = max((valid[-1].funding_ts_ms - valid[-2].funding_ts_ms) / HOUR_MS, 1.0)
        dt_h = min(dt_h, 24.0)
    else:
        dt_h = 8.0
    latest_ann = float(valid[-1].rate) * (8760.0 / dt_h)

    neg_streak = 0
    for e in reversed(valid):
        if float(e.rate) < -0.0001:  # < -1 bp per settlement
            neg_streak += 1
        else:
            break

    pos_streak = 0
    for e in reversed(valid):
        if float(e.rate) > 0.0003:  # > +3 bp per settlement
            pos_streak += 1
        else:
            break

    return FundingMetrics(
        ann_24h=ann_24h,
        ann_72h=ann_72h,
        latest_ann=latest_ann,
        neg_streak=neg_streak,
        pos_streak=pos_streak,
        sample_count=len(valid),
    )


def apply_funding_firewall(raw_weight: float, m: FundingMetrics) -> tuple[float, bool]:
    """Block/trim positions bleeding extreme funding.

    Returns ``(filtered_weight, urgent_flag)``.
    """
    if m.sample_count < 2 or abs(raw_weight) < 1e-6:
        return raw_weight, False

    # Short firewall: extreme negative funding means shorts are paying massive carry + squeeze risk
    if raw_weight < 0.0:
        if m.ann_24h <= -0.80 or m.ann_72h <= -0.50:
            return 0.0, True
        if m.ann_24h <= -0.40 or m.ann_72h <= -0.30:
            return raw_weight * 0.35, False

    # Long firewall: extreme positive funding means crowded longs paying high carry
    if raw_weight > 0.0:
        if m.ann_24h >= 1.20 or m.ann_72h >= 0.80:
            return raw_weight * 0.25, False
        if m.ann_24h >= 0.70 or m.ann_72h >= 0.50:
            return raw_weight * 0.60, False

    return raw_weight, False


def funding_contrarian_signal(
    events: Sequence[FundingEvent],
    bars_1h: Sequence[Kline],
    clock_ms: int,
) -> float:
    """Carry + extreme crowding contrarian score in [-1.0, +1.0].

    Only enters contrarian longs after extreme negative funding once short-term freefall
    stabilizes (avoiding catching an active crash mid-cascade).
    """
    m = compute_funding_metrics(events, clock_ms)
    if m.sample_count < 3 or len(bars_1h) < 12:
        return 0.0

    c_now = float(bars_1h[-1].close)
    c_6h = float(bars_1h[-7].close)
    c_24h = float(bars_1h[-min(len(bars_1h), 25)].close)
    ret_6h = math.log(c_now / c_6h) if c_6h > 0 and c_now > 0 else 0.0
    ret_24h = math.log(c_now / c_24h) if c_24h > 0 and c_now > 0 else 0.0

    # Extreme negative funding squeeze setup (like FTX/crash washout bounces)
    if (m.ann_24h <= -0.25 or m.ann_72h <= -0.20) and m.neg_streak >= 2:
        # Require 6h stabilization (not actively waterfalling)
        if ret_6h > -0.015:
            intensity = min(abs(min(m.ann_24h, m.ann_72h)) / 0.60, 1.0)
            return 0.75 * intensity

    # Extreme euphoric funding fade (crowded longs rolling over)
    if (m.ann_24h >= 0.55 or m.ann_72h >= 0.45) and m.pos_streak >= 3:
        if ret_6h < 0.005 and ret_24h < 0.06:
            intensity = min(max(m.ann_24h, m.ann_72h) / 1.00, 1.0)
            return -0.65 * intensity

    # Mild steady carry bias when funding is clearly skewed
    carry_tilt = max(-0.20, min(0.20, -m.ann_72h * 0.35))
    return carry_tilt
