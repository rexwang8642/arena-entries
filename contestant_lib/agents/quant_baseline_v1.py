"""Agent #1: Pure-Quant Defensive Baseline (quant_baseline_v1).

Combines four low-correlation arena-native pure-Python primitives inside the Survival Shield:
  1. Multi-horizon two-sided trend with Kaufman Efficiency chop suppression.
  2. Dynamic cross-asset relative-strength tilt (zero-sum across any N instruments).
  3. Funding-rate extreme contrarian carry + bleeding-funding firewall.
  4. Graceful macro regime overlay (DVOL panic gate + BTC ETF flow + Fear&Greed).

Zero LLM calls, zero hardcoded symbols, zero private dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass

from aa_sdk import ArenaClient

from contestant_lib.shield import (
    MarketSnapshot,
    ShieldConfig,
    ShieldRunner,
    StrategyIntent,
)
from contestant_lib.signals.cross_asset import cross_asset_relative_scores
from contestant_lib.signals.funding_alpha import (
    apply_funding_firewall,
    compute_funding_metrics,
    funding_contrarian_signal,
)
from contestant_lib.signals.macro_regime import compute_macro_overlay
from contestant_lib.signals.trend_momentum import trend_signal


@dataclass(frozen=True)
class QuantBaselineParams:
    """Clean, low-DOF wide-plateau parameters for Agent #1."""

    w_trend: float = 0.62
    w_funding: float = 0.20
    w_relative: float = 0.18
    base_conviction_scale: float = 0.72
    rebalance_interval_hours: int = 4


class QuantBaselineBrain:
    """Deterministic multi-pillar pure-quant StrategyBrain."""

    def __init__(self, params: QuantBaselineParams | None = None) -> None:
        self.params = params or QuantBaselineParams()
        self._prev_trend: dict[str, float] = {}
        self._last_weights: dict[str, float] = {}

    def decide(self, snapshot: MarketSnapshot) -> StrategyIntent:
        st = snapshot.state
        clock_ms = st.clock_ms
        n_inst = len(snapshot.instruments)
        if n_inst == 0:
            return StrategyIntent(target_weights={}, rationale="无可用标的")

        # Update decision on cadence (default every 3h) or step 0 to curb hourly whipsaw churn;
        # still check funding firewall & urgent exits EVERY hour.
        macro = compute_macro_overlay(snapshot.indicators, clock_ms)
        rel_scores = cross_asset_relative_scores(snapshot.klines_1h, snapshot.daily_vol)

        is_rebal_hour = st.step_index == 0 or (
            st.step_index % self.params.rebalance_interval_hours == 0
        )

        target_weights: dict[str, float] = {}
        urgent: set[str] = set()
        active_notes: list[str] = []

        # Equal-risk budget across active instruments (normalized for N=2..10 baskets)
        leg_scale = self.params.base_conviction_scale * (4.0 / max(n_inst, 2)) ** 0.5

        for inst_id in sorted(snapshot.instruments):
            bars = snapshot.klines_1h.get(inst_id, ())
            f_events = snapshot.funding.get(inst_id, ())
            dvol = snapshot.daily_vol.get(inst_id, 0.03)
            f_metrics = compute_funding_metrics(f_events, clock_ms)

            if is_rebal_hour or inst_id not in self._last_weights:
                t_sig = trend_signal(bars, dvol, prev_signal=self._prev_trend.get(inst_id, 0.0))
                self._prev_trend[inst_id] = t_sig
                f_sig = funding_contrarian_signal(f_events, bars, clock_ms)
                r_sig = rel_scores.get(inst_id, 0.0)

                combined = (
                    self.params.w_trend * t_sig
                    + self.params.w_funding * f_sig
                    + self.params.w_relative * r_sig
                )

                # Apply macro regime tilt gently (only when macro indicators exist)
                if macro.net_tilt != 0.0 and abs(combined) > 0.08:
                    combined += macro.net_tilt * 0.5
                if combined > 0.0:
                    combined *= macro.long_scale
                elif combined < 0.0:
                    combined *= macro.short_scale

                # Deadzone on weak noisy conviction -> stay flat in cash
                if abs(combined) < 0.14:
                    raw_w = 0.0
                else:
                    raw_w = max(-1.0, min(1.0, combined)) * leg_scale
            else:
                raw_w = self._last_weights.get(inst_id, 0.0)

            # Funding firewall runs EVERY hour (urgent exit if bleeding extreme carry)
            safe_w, fw_urgent = apply_funding_firewall(raw_w, f_metrics)
            if fw_urgent:
                urgent.add(inst_id)
                active_notes.append(f"{snapshot.instruments[inst_id].symbol}资费熔断")

            target_weights[inst_id] = safe_w
            self._last_weights[inst_id] = safe_w

        n_long = sum(1 for v in target_weights.values() if v > 0.05)
        n_short = sum(1 for v in target_weights.values() if v < -0.05)
        summary = f"纯量防守(多{n_long}/空{n_short})"
        if macro.note:
            summary = f"{summary}|{macro.note}"
        if active_notes:
            summary = f"{summary}|{' '.join(active_notes[:2])}"

        return StrategyIntent(
            target_weights=target_weights,
            urgent_instruments=urgent,
            rationale=summary,
        )


def build_default_shield_config() -> ShieldConfig:
    return ShieldConfig(
        max_gross_leverage=2.2,
        max_single_asset_leverage=0.80,
        target_leg_daily_vol=0.028,
        dd_throttle_start=0.06,
        dd_throttle_full=0.16,
        dd_min_scale=0.25,
        maker_offset_bps=3.0,
        deadband_equity_frac=0.10,
        min_rebalance_usd=1_250.0,
        enable_catastrophe_stops=True,
        stop_vol_mult=4.5,
        stop_min_pct=0.04,
        stop_max_pct=0.11,
    )


def main() -> None:
    runner = ShieldRunner(
        client=ArenaClient(),
        brain=QuantBaselineBrain(),
        config=build_default_shield_config(),
    )
    runner.run()


if __name__ == "__main__":
    main()
