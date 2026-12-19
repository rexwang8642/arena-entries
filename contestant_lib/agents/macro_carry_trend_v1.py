"""Agent #3: Slow Macro-Carry & Swing Trend Hunter (macro_carry_trend_v1).

Distinct from both Agent #1 (medium 4h multi-factor defensive) and Agent #2 (short-term
1m microstructure mean reversion):
  1. Slow structural swing horizons (96h / 168h / 336h) with 12h cadence & 14% wide
     deadband -> ultra-low turnover, 70%+ Maker share, holds full multi-week waves.
  2. Stronger weighting on macro regime (BTC ETF flows + DVOL deceleration
     ) and funding carry alignment (avoids crowded carry drains, adds to tailwind).
  3. 1-minute jump-cascade emergency brake: if 1m bipower jump_ratio spikes sharply
     against an active position, trims exposure immediately to dodge flash cascades.
  4. Higher risk envelope (max_gross_leverage=2.7, target_leg_daily_vol=0.036) to
     compete for top ROI on trending seasons while staying 100% protected by Shield.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from aa_sdk import ArenaClient

from contestant_lib.shield import (
    MarketSnapshot,
    ShieldConfig,
    ShieldRunner,
    StrategyIntent,
)
from contestant_lib.signals.funding_alpha import (
    apply_funding_firewall,
    compute_funding_metrics,
)
from contestant_lib.signals.macro_regime import compute_macro_overlay
from contestant_lib.signals.microstructure_1m import extract_1m_microstructure
from contestant_lib.signals.trend_momentum import efficiency_ratio


@dataclass(frozen=True)
class MacroCarryParams:
    rebalance_interval_hours: int = 12
    base_conviction_scale: float = 0.92
    macro_tilt_weight: float = 0.90
    carry_weight: float = 0.25


class MacroCarryTrendBrain:
    """Slow macro + carry swing trend brain with 1m jump-cascade brake."""

    def __init__(self, params: MacroCarryParams | None = None) -> None:
        self.params = params or MacroCarryParams()
        self._last_weights: dict[str, float] = {}
        self._prev_slow: dict[str, float] = {}

    def _slow_swing_score(self, closes: list[float], daily_vol: float, prev: float) -> float:
        n = len(closes)
        if n < 24:
            return 0.0
        cur = closes[-1]
        if cur <= 0.0:
            return 0.0
        vol = max(daily_vol, 0.01)

        # Slow horizons: 96h (4d), 168h (7d), 336h (14d), graceful fallback on 48h warmup
        terms: list[float] = []
        weights: list[float] = []
        for h, w in ((48, 0.15), (96, 0.30), (168, 0.30), (336, 0.25)):
            if n > h and closes[-1 - h] > 0.0:
                z = math.log(cur / closes[-1 - h]) / (vol * math.sqrt(h / 24.0))
                terms.append(math.tanh(z / 1.5))
                weights.append(w)
        if not terms:
            return 0.0
        raw = sum(t * w for t, w in zip(terms, weights, strict=True)) / sum(weights)

        # Slow efficiency filter (72h & 168h)
        er_72 = efficiency_ratio(closes, min(72, n - 1))
        er_168 = efficiency_ratio(closes, min(168, n - 1)) if n >= 80 else er_72
        er = max(er_72, er_168)
        gate = min(max((er - 0.10) / 0.22, 0.20), 1.0)
        score = raw * gate

        # Strong hysteresis to avoid slow-trend whipsaw
        if abs(prev) < 1e-6:
            return score if abs(score) >= 0.24 else 0.0
        same = (score > 0 and prev > 0) or (score < 0 and prev < 0)
        if same and abs(score) < 0.10:
            return 0.0
        if not same and abs(score) < 0.26:
            return prev * 0.5  # Gradual de-risking before full reversal
        return max(-1.0, min(1.0, score))

    def decide(self, snapshot: MarketSnapshot) -> StrategyIntent:
        st = snapshot.state
        clock_ms = st.clock_ms
        n_inst = len(snapshot.instruments)
        if n_inst == 0:
            return StrategyIntent(target_weights={}, rationale="无可用标的")

        macro = compute_macro_overlay(snapshot.indicators, clock_ms)
        is_rebal = st.step_index == 0 or (st.step_index % self.params.rebalance_interval_hours == 0)
        leg_scale = self.params.base_conviction_scale * (4.0 / max(n_inst, 2)) ** 0.5

        target_weights: dict[str, float] = {}
        urgent: set[str] = set()
        brake_notes: list[str] = []

        for iid in sorted(snapshot.instruments):
            bars = snapshot.klines_1h.get(iid, ())
            f_events = snapshot.funding.get(iid, ())
            dvol = snapshot.daily_vol.get(iid, 0.03)
            f_metrics = compute_funding_metrics(f_events, clock_ms)
            micro = extract_1m_microstructure(snapshot.klines_1m.get(iid, ()))

            if is_rebal or iid not in self._last_weights:
                closes = [float(b.close) for b in bars]
                s_slow = self._slow_swing_score(closes, dvol, self._prev_slow.get(iid, 0.0))
                self._prev_slow[iid] = s_slow

                # Carry alignment: reward earning funding, penalize paying heavy funding
                carry_bias = max(-0.35, min(0.35, -f_metrics.ann_72h * 0.45))
                combined = s_slow + self.params.carry_weight * carry_bias

                if macro.net_tilt != 0.0:
                    combined += macro.net_tilt * self.params.macro_tilt_weight
                if combined > 0.0:
                    combined *= macro.long_scale
                elif combined < 0.0:
                    combined *= macro.short_scale

                if abs(combined) < 0.18:
                    raw_w = 0.0
                else:
                    raw_w = max(-1.0, min(1.0, combined)) * leg_scale
            else:
                raw_w = self._last_weights.get(iid, 0.0)

            # Hourly 1m jump-cascade emergency brake (only trims adverse jumps, never chases)
            if micro.jump_ratio >= 2.8 and micro.volume_climax >= 2.5:
                if raw_w > 0.15 and micro.absorption_clv < -0.35:
                    raw_w *= 0.50
                    urgent.add(iid)
                    brake_notes.append(f"{snapshot.instruments[iid].symbol}跳跌刹车")
                elif raw_w < -0.15 and micro.absorption_clv > 0.35:
                    raw_w *= 0.50
                    urgent.add(iid)
                    brake_notes.append(f"{snapshot.instruments[iid].symbol}跳涨刹车")

            safe_w, fw_urgent = apply_funding_firewall(raw_w, f_metrics)
            if fw_urgent:
                urgent.add(iid)
            target_weights[iid] = safe_w
            self._last_weights[iid] = safe_w

        n_l = sum(1 for v in target_weights.values() if v > 0.05)
        n_s = sum(1 for v in target_weights.values() if v < -0.05)
        rat = f"慢波段宏观(多{n_l}/空{n_s})"
        if macro.note:
            rat = f"{rat}|{macro.note}"
        if brake_notes:
            rat = f"{rat}|{' '.join(brake_notes[:2])}"
        return StrategyIntent(
            target_weights=target_weights, urgent_instruments=urgent, rationale=rat
        )


def build_default_shield_config() -> ShieldConfig:
    return ShieldConfig(
        max_gross_leverage=2.7,
        max_single_asset_leverage=1.0,
        target_leg_daily_vol=0.036,
        dd_throttle_start=0.08,
        dd_throttle_full=0.18,
        dd_min_scale=0.25,
        maker_offset_bps=3.0,
        deadband_equity_frac=0.14,
        min_rebalance_usd=1_300.0,
        enable_catastrophe_stops=True,
        stop_vol_mult=4.8,
        stop_min_pct=0.045,
        stop_max_pct=0.12,
    )


def main() -> None:
    ShieldRunner(
        client=ArenaClient(),
        brain=MacroCarryTrendBrain(),
        config=build_default_shield_config(),
        history_1m_limit=180,
    ).run()


if __name__ == "__main__":
    main()
