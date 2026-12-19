"""Zero-GPU causal volatility & liquidity estimators."""

from __future__ import annotations

import math
from collections.abc import Sequence

from aa_sdk import Kline


def estimate_daily_vol(
    bars_1h: Sequence[Kline],
    *,
    short_hours: int = 24,
    long_hours: int = 336,
    floor: float = 0.008,
    cap: float = 0.25,
) -> float:
    """Estimate causal 24h realized volatility using geometric shrinkage sqrt(vol_24h * vol_14d).

    Returns daily return standard deviation (e.g. 0.03 = 3% daily vol). Strictly for risk
    sizing and stop width — never for directional prediction.
    """
    n = len(bars_1h)
    if n < 6:
        return max(floor, 0.03)

    rets: list[float] = []
    for i in range(1, n):
        prev_c = float(bars_1h[i - 1].close)
        cur_c = float(bars_1h[i].close)
        if prev_c > 0.0 and cur_c > 0.0:
            rets.append(math.log(cur_c / prev_c))

    if len(rets) < 4:
        return max(floor, 0.03)

    def _rms_daily(window: Sequence[float]) -> float:
        if not window:
            return floor
        mean_sq = sum(r * r for r in window) / len(window)
        return math.sqrt(max(mean_sq, 0.0) * 24.0)

    short_w = rets[-min(len(rets), short_hours) :]
    long_w = rets[-min(len(rets), long_hours) :]
    v_short = max(_rms_daily(short_w), floor * 0.5)
    v_long = max(_rms_daily(long_w), floor * 0.5)

    # Geometric shrinkage resists sudden crash overshoot while adapting smoothly to regime shifts.
    est = math.sqrt(v_short * v_long)
    return min(max(est, floor), cap)


def estimate_1m_quote_volume_median(
    bars_1m: Sequence[Kline],
    bars_1h: Sequence[Kline],
) -> float:
    """Estimate conservative typical 1-minute quote volume (USD) to stay under 10% bar cap."""
    vols: list[float] = []
    for b in bars_1m[-60:]:
        qv = float(b.quote_volume)
        if qv > 0.0:
            vols.append(qv)
    if len(vols) >= 10:
        vols.sort()
        # Use 25th percentile (conservative lower-quartile minute liquidity)
        return vols[len(vols) // 4]

    # Fallback: estimate 1m volume from recent 1h bars divided by 60 (discounted 50% for safety)
    h_vols = [float(b.quote_volume) for b in bars_1h[-24:] if float(b.quote_volume) > 0.0]
    if h_vols:
        h_vols.sort()
        return (h_vols[len(h_vols) // 4] / 60.0) * 0.5
    return 100_000.0
