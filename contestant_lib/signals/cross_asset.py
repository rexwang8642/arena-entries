"""Dynamic cross-asset relative strength signal for arbitrary N-instrument baskets."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from aa_sdk import Kline


def cross_asset_relative_scores(
    klines_1h: Mapping[str, Sequence[Kline]],
    daily_vol: Mapping[str, float],
) -> dict[str, float]:
    """Compute zero-sum vol-adjusted relative strength scores in [-1, +1] across basket.

    Works seamlessly for any instrument set (4 crypto majors, 5 alts, renamed novel symbols,
    or mixed crypto + HIP-3 equities/gold).
    """
    raw: dict[str, float] = {}
    for inst_id, bars in klines_1h.items():
        n = len(bars)
        if n < 24:
            continue
        cur = float(bars[-1].close)
        if cur <= 0.0:
            continue
        vol = max(daily_vol.get(inst_id, 0.03), 0.01)
        terms: list[float] = []
        for h in (48, 120):
            if n > h:
                prev = float(bars[-1 - h].close)
                if prev > 0.0:
                    terms.append(math.log(cur / prev) / (vol * math.sqrt(h / 24.0)))
        if terms:
            raw[inst_id] = sum(terms) / len(terms)

    if len(raw) < 2:
        return {k: 0.0 for k in klines_1h}

    mean_val = sum(raw.values()) / len(raw)
    centered = {k: v - mean_val for k, v in raw.items()}
    max_abs = max(abs(v) for v in centered.values())
    if max_abs < 0.25:
        # Basket moving almost identically -> zero cross-sectional spread
        return {k: 0.0 for k in klines_1h}

    denom = max(max_abs, 1.0)
    return {k: max(-1.0, min(1.0, centered.get(k, 0.0) / denom)) for k in klines_1h}
