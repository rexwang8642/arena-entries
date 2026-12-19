"""1-minute microstructure feature extractor exploiting Agent Arena's 1m kline feed.

Pure Python + stdlib only (zero private dependencies). Uses trailing 1-minute OHLCV bars
(up to 180 minutes) to extract four strictly causal microstructure signals unavailable to
1-hour-only contestants:
  1. ``volume_climax``: 5-minute rolling quote volume spike ratio vs trailing median.
  2. ``absorption_pressure``: volume-weighted intrabar close-location value (CLV in [-1, +1]),
     measuring whether aggressive buying or selling absorbed the intrabar range.
  3. ``jump_ratio``: realized 1m variance divided by bipower variation (detects sudden
     flash-crash / stop-cascade jumps vs smooth trend drift).
  4. ``flush_exhaustion``: signed exhaustion score in [-1, +1] (+1 = panic flush bottom
     with volume deceleration & lower-wick absorption; -1 = blow-off top exhaustion).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from aa_sdk import Kline


@dataclass(frozen=True)
class Microstructure1m:
    bars_count: int
    absorption_clv: float  # [-1, +1]: +1 buyers closing near highs, -1 sellers at lows
    volume_climax: float  # >= 0: ratio of peak 5m quote_vol to median 5m quote_vol
    jump_ratio: float  # >= 1: > 2.2 signals sudden 1m jump / cascade shock
    realized_1h_vol: float  # 1h realized std from 1m log returns
    flush_exhaustion: float  # [-1, +1]: +1 post-flush absorption, -1 blow-off exhaustion
    vol_decelerating: bool  # True when latest 15m vol < 0.65 * prior 45m peak 15m vol


NEUTRAL_MICRO = Microstructure1m(
    bars_count=0,
    absorption_clv=0.0,
    volume_climax=1.0,
    jump_ratio=1.0,
    realized_1h_vol=0.0,
    flush_exhaustion=0.0,
    vol_decelerating=False,
)


def extract_1m_microstructure(bars_1m: Sequence[Kline]) -> Microstructure1m:
    """Extract strictly causal microstructure features from trailing 1m klines."""
    n = len(bars_1m)
    if n < 30:
        return NEUTRAL_MICRO

    seg = bars_1m[-min(n, 180) :]
    m = len(seg)

    opens = [float(b.open) for b in seg]
    highs = [float(b.high) for b in seg]
    lows = [float(b.low) for b in seg]
    closes = [float(b.close) for b in seg]
    qvols = [max(float(b.quote_volume), 0.0) for b in seg]

    # 1. Log returns & realized vs bipower variation (last 60m)
    win60 = min(m, 60)
    c60 = closes[-win60:]
    rets: list[float] = []
    for i in range(1, len(c60)):
        if c60[i - 1] > 0.0 and c60[i] > 0.0:
            rets.append(math.log(c60[i] / c60[i - 1]))

    rv = sum(r * r for r in rets)
    realized_1h_vol = math.sqrt(max(rv, 0.0))
    if len(rets) >= 5:
        bv_raw = sum(abs(rets[i]) * abs(rets[i - 1]) for i in range(1, len(rets)))
        # (pi / 2) scaling makes bipower variation an unbiased estimator of continuous variance
        bv = (math.pi / 2.0) * bv_raw
        jump_ratio = min(max(rv / max(bv, 1e-12), 1.0), 10.0) if rv > 1e-10 else 1.0
    else:
        jump_ratio = 1.0

    # 2. Volume-weighted intrabar close-location value (CLV) over last 60m
    clv_num = 0.0
    clv_den = 0.0
    for i in range(m - win60, m):
        rng = highs[i] - lows[i]
        if rng > 1e-12 and qvols[i] > 0.0:
            clv_i = ((closes[i] - lows[i]) - (highs[i] - closes[i])) / rng
            # Emphasize more recent minutes mildly
            recency = 0.5 + 0.5 * ((i - (m - win60)) / max(win60 - 1, 1))
            w = qvols[i] * recency
            clv_num += clv_i * w
            clv_den += w
    absorption_clv = max(-1.0, min(1.0, clv_num / clv_den)) if clv_den > 0.0 else 0.0

    # 3. 5-minute bucket volume climax ratio & 15-minute deceleration check
    buckets_5m: list[float] = []
    for start in range(0, m - 4, 5):
        buckets_5m.append(sum(qvols[start : start + 5]))
    if len(buckets_5m) >= 6:
        sorted_b = sorted(buckets_5m)
        med_5m = sorted_b[len(sorted_b) // 2]
        # Peak in the last 60m (12 buckets)
        recent_b = buckets_5m[-min(len(buckets_5m), 12) :]
        peak_5m = max(recent_b)
        volume_climax = min(peak_5m / max(med_5m, 1.0), 25.0)
    else:
        volume_climax = 1.0

    vol_decelerating = False
    if m >= 60:
        last_15 = sum(qvols[-15:])
        prev_45_chunks = [sum(qvols[-60:-45]), sum(qvols[-45:-30]), sum(qvols[-30:-15])]
        peak_prior_15 = max(prev_45_chunks)
        if peak_prior_15 > 0.0 and last_15 < 0.65 * peak_prior_15:
            vol_decelerating = True

    # 4. Flush / blow-off exhaustion detector over trailing 60m window
    flush_exhaustion = 0.0
    if win60 >= 30 and realized_1h_vol > 0.002:
        hi_60 = max(highs[-win60:])
        lo_60 = min(lows[-win60:])
        rng_60 = hi_60 - lo_60
        open_60 = opens[-win60]
        close_now = closes[-1]
        if rng_60 > 0.0 and open_60 > 0.0 and close_now > 0.0:
            # Position of current close inside the 60m range [0=bottom, 1=top]
            pos_in_rng = (close_now - lo_60) / rng_60
            drop_from_open = (lo_60 - open_60) / open_60  # negative on selloff
            rally_from_open = (hi_60 - open_60) / open_60  # positive on spike
            climax_strength = min(max((volume_climax - 2.0) / 3.0, 0.0), 1.0)

            # Downward forced-selling flush: sharp drop + volume climax + rebound off low + decel
            if (
                drop_from_open <= -max(0.012, 1.8 * realized_1h_vol)
                and climax_strength > 0.25
                and pos_in_rng >= 0.38
                and absorption_clv > -0.10
                and vol_decelerating
            ):
                rebound_q = min((pos_in_rng - 0.30) / 0.45, 1.0)
                flush_exhaustion = min(1.0, climax_strength * rebound_q * 1.15)

            # Upward blow-off top exhaustion: sharp spike + volume climax + rejection off high
            elif (
                rally_from_open >= max(0.015, 2.0 * realized_1h_vol)
                and climax_strength > 0.25
                and pos_in_rng <= 0.62
                and absorption_clv < 0.10
                and vol_decelerating
            ):
                reject_q = min((0.70 - pos_in_rng) / 0.45, 1.0)
                flush_exhaustion = -min(1.0, climax_strength * reject_q * 1.15)

    return Microstructure1m(
        bars_count=m,
        absorption_clv=absorption_clv,
        volume_climax=volume_climax,
        jump_ratio=jump_ratio,
        realized_1h_vol=realized_1h_vol,
        flush_exhaustion=flush_exhaustion,
        vol_decelerating=vol_decelerating,
    )
