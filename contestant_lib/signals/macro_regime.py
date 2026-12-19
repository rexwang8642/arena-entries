"""Macro regime overlays.

Gracefully degrades to neutral (tilt=0.0, long_scale=1.0, short_scale=1.0) whenever any
or all daily indicators are absent in a season.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from aa_sdk import IndicatorValue


@dataclass(frozen=True)
class MacroOverlay:
    net_tilt: float = 0.0
    long_scale: float = 1.0
    short_scale: float = 1.0
    note: str = ""


def compute_macro_overlay(
    indicators: Mapping[str, Sequence[IndicatorValue]],
    clock_ms: int,
) -> MacroOverlay:
    """Compute causal macro risk/tilt adjustments from available daily indicators."""
    tilt = 0.0
    long_scale = 1.0
    short_scale = 1.0
    notes: list[str] = []

    # 1. Deribit DVOL panic acceleration gate
    dvol_rows = [r for r in indicators.get("deribit_btc_dvol", ()) if r.available_at_ms <= clock_ms]
    if len(dvol_rows) >= 2:
        dvol_rows.sort(key=lambda r: r.available_at_ms)
        d_now = float(dvol_rows[-1].value)
        d_prev = float(dvol_rows[-2].value)
        if d_prev > 0 and d_now > 0:
            chg = math.log(d_now / d_prev)
            if chg > 0.08:
                # Sharp volatility spike: cut new aggressive longs (avoid falling knives)
                long_scale *= 0.65
                notes.append(f"DVOL急升({d_now:.0f})")
            elif d_now >= 65.0 and chg < -0.04:
                # Panic peaking & decelerating: mild contrarian recovery tailwind
                tilt += 0.12
                notes.append(f"DVOL回落({d_now:.0f})")

    # 2. US Spot BTC ETF net flow regime
    etf_rows = [
        r for r in indicators.get("btc_etf_net_flow_usd_m", ()) if r.available_at_ms <= clock_ms
    ]
    if len(etf_rows) >= 3:
        etf_rows.sort(key=lambda r: r.available_at_ms)
        recent_5 = [float(r.value) for r in etf_rows[-5:]]
        cum_5 = sum(recent_5)
        if cum_5 > 250.0:
            tilt += 0.14
            short_scale *= 0.80
            notes.append("ETF净流入")
        elif cum_5 < -250.0:
            tilt -= 0.12
            long_scale *= 0.80
            notes.append("ETF净流出")

    # 3. Fear & Greed extreme sentiment guard
    fg_rows = [r for r in indicators.get("fear_greed", ()) if r.available_at_ms <= clock_ms]
    if fg_rows:
        fg_rows.sort(key=lambda r: r.available_at_ms)
        fg = float(fg_rows[-1].value)
        if fg >= 82.0:
            long_scale *= 0.80
            notes.append(f"极贪({fg:.0f})")
        elif fg <= 18.0:
            short_scale *= 0.75
            notes.append(f"极恐({fg:.0f})")

    return MacroOverlay(
        net_tilt=max(-0.25, min(0.25, tilt)),
        long_scale=max(0.45, min(1.15, long_scale)),
        short_scale=max(0.45, min(1.15, short_scale)),
        note="/".join(notes),
    )
