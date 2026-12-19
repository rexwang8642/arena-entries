"""Multi-horizon two-sided trend momentum with Kaufman efficiency chop filter."""

from __future__ import annotations

import math
from collections.abc import Sequence

from aa_sdk import Kline


def _ema(values: Sequence[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    cur = values[0]
    for v in values[1:]:
        cur = alpha * v + (1.0 - alpha) * cur
    return cur


def efficiency_ratio(closes: Sequence[float], window: int) -> float:
    """Kaufman Efficiency Ratio in [0, 1]: high in clean trends, near 0 in choppy sideways."""
    if len(closes) < window + 1 or window <= 1:
        return 0.5
    seg = closes[-(window + 1) :]
    net = abs(seg[-1] - seg[0])
    path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
    if path <= 1e-12:
        return 0.0
    return min(max(net / path, 0.0), 1.0)


def trend_signal(
    bars_1h: Sequence[Kline],
    daily_vol: float,
    *,
    prev_signal: float = 0.0,
) -> float:
    """Vol-normalized multi-horizon trend signal in [-1.0, +1.0] with chop suppression.

    Combines 3 horizons (24h, 72h, 168h) + EMA slope + channel location, then gates by
    efficiency ratio and applies deadband hysteresis so sideways chop stays near zero.
    """
    n = len(bars_1h)
    if n < 24:
        return 0.0

    closes = [float(b.close) for b in bars_1h]
    cur = closes[-1]
    if cur <= 0.0:
        return 0.0

    vol = max(daily_vol, 0.01)
    scores: list[float] = []
    weights: list[float] = []

    # Multi-horizon vol-normalized log returns (adapts smoothly to 48h short warmup!)
    for h, w in ((24, 0.25), (72, 0.40), (168, 0.35)):
        if n > h and closes[-1 - h] > 0.0:
            log_ret = math.log(cur / closes[-1 - h])
            horizon_vol = vol * math.sqrt(h / 24.0)
            z = log_ret / max(horizon_vol, 1e-4)
            scores.append(math.tanh(z / 1.4))
            weights.append(w)

    if not scores:
        return 0.0
    ret_score = sum(s * w for s, w in zip(scores, weights, strict=True)) / sum(weights)

    # EMA trend alignment (fast 18h vs slow 72h, fallback 12h vs 36h on short warmup)
    if n >= 80:
        ema_fast = _ema(closes[-160:], 18)
        ema_slow = _ema(closes[-240:], 72)
    else:
        ema_fast = _ema(closes, max(6, n // 4))
        ema_slow = _ema(closes, max(12, n // 2))
    ema_diff = math.log(ema_fast / ema_slow) / max(vol, 1e-4) if ema_slow > 0 else 0.0
    ema_score = math.tanh(ema_diff / 0.85)

    # Channel breakout position over last min(96, n) hours in [-1, +1]
    ch_n = min(n, 96)
    hi = max(float(b.high) for b in bars_1h[-ch_n:])
    lo = min(float(b.low) for b in bars_1h[-ch_n:])
    ch_pos = (2.0 * (cur - lo) / (hi - lo) - 1.0) if hi > lo else 0.0

    raw = 0.50 * ret_score + 0.30 * ema_score + 0.20 * ch_pos

    # Chop killer: Kaufman Efficiency Ratio over 48h and 96h
    er_48 = efficiency_ratio(closes, min(48, n - 1))
    er_96 = efficiency_ratio(closes, min(96, n - 1)) if n >= 50 else er_48
    er = max(er_48, er_96)
    # Below ER=0.14 is noisy chop -> heavily dampened; above ER=0.35 -> full trend conviction
    chop_gate = min(max((er - 0.12) / 0.24, 0.15), 1.0)
    gated = raw * chop_gate

    # Hysteresis band: require stronger conviction to enter from flat than to stay in trend
    enter_th = 0.22
    exit_th = 0.10
    if abs(prev_signal) < 1e-6:
        if abs(gated) < enter_th:
            return 0.0
    else:
        # Same sign: hold while above exit_th; opposite sign: flip only above enter_th
        same_sign = (gated > 0 and prev_signal > 0) or (gated < 0 and prev_signal < 0)
        if same_sign and abs(gated) < exit_th:
            return 0.0
        if not same_sign and abs(gated) < enter_th:
            return 0.0

    return max(-1.0, min(1.0, gated))
