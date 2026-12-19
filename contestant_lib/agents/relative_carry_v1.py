"""Agent #2 (Upgraded): Low-Beta Relative-Momentum + Carry + 1m Absorption Specialist.

Design for genuine low correlation with directional trend Agents #1 and #3:
  1. Dollar-neutral (near-zero net market beta) cross-asset relative momentum across
     48h / 120h / 240h vol-normalized returns: long strongest leaders, short weakest laggards.
  2. Funding-carry differential overlay: tilts toward assets earning positive carry and
     against crowded high-funding longs / squeezed shorts (with firewall).
  3. 1-minute microstructure execution filter: uses 1m absorption CLV & flush exhaustion
     to avoid chasing vertical 1m blow-offs and to confirm leader/laggard entry quality.
  4. Calm 8h cadence + passive Maker execution -> low turnover, tiny drawdowns, low beta.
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
from contestant_lib.signals.microstructure_1m import (
    Microstructure1m,
    extract_1m_microstructure,
)


@dataclass(frozen=True)
class RelativeCarryParams:
    rebalance_interval_hours: int = 12
    base_gross_budget: float = 1.60
    w_rel_mom: float = 0.72
    w_carry_diff: float = 0.18
    w_micro_clv: float = 0.10


class RelativeCarryBrain:
    """Near dollar-neutral relative-momentum + funding-carry + 1m microstructure brain."""

    def __init__(self, params: RelativeCarryParams | None = None) -> None:
        self.params = params or RelativeCarryParams()
        self._last_weights: dict[str, float] = {}

    def _compute_scores(
        self,
        snapshot: MarketSnapshot,
        micros: dict[str, Microstructure1m],
    ) -> dict[str, float]:
        clock_ms = snapshot.state.clock_ms
        rel_mom: dict[str, float] = {}
        carry_raw: dict[str, float] = {}
        clv_raw: dict[str, float] = {}

        for iid, bars in snapshot.klines_1h.items():
            n = len(bars)
            if n < 24:
                continue
            closes = [float(b.close) for b in bars]
            cur = closes[-1]
            if cur <= 0.0:
                continue
            vol = max(snapshot.daily_vol.get(iid, 0.03), 0.01)

            terms: list[float] = []
            weights: list[float] = []
            for h, w in ((36, 0.20), (96, 0.40), (192, 0.40)):
                if n > h and closes[-1 - h] > 0.0:
                    z = math.log(cur / closes[-1 - h]) / (vol * math.sqrt(h / 24.0))
                    terms.append(math.tanh(z / 1.6))
                    weights.append(w)
            if not terms:
                continue
            rel_mom[iid] = sum(t * w for t, w in zip(terms, weights, strict=True)) / sum(weights)

            fm = compute_funding_metrics(snapshot.funding.get(iid, ()), clock_ms)
            # Negative funding = longs get paid -> positive carry score for longs
            carry_raw[iid] = max(-1.0, min(1.0, -fm.ann_72h / 0.50))
            m = micros[iid]
            # Mild 1m absorption + anti-blowoff filter (negative flush_exhaustion = blow-off top)
            clv_raw[iid] = max(-1.0, min(1.0, 0.6 * m.absorption_clv + 0.4 * m.flush_exhaustion))

        if len(rel_mom) < 2:
            return {k: 0.0 for k in snapshot.instruments}

        def _center(d: dict[str, float]) -> dict[str, float]:
            avg = sum(d.values()) / len(d)
            return {k: v - avg for k, v in d.items()}

        c_mom = _center(rel_mom)
        c_car = _center(carry_raw)
        c_clv = _center(clv_raw)

        # Combine and strictly re-center to maintain near-zero market directional beta!
        raw: dict[str, float] = {}
        for iid in rel_mom:
            s = (
                self.params.w_rel_mom * c_mom[iid]
                + self.params.w_carry_diff * c_car[iid]
                + self.params.w_micro_clv * c_clv[iid]
            )
            # Suppress chasing an extreme 1m blow-off spike against our side
            m = micros[iid]
            if s > 0.0 and m.flush_exhaustion < -0.45:
                s *= 0.40
            elif s < 0.0 and m.flush_exhaustion > 0.45:
                s *= 0.40
            raw[iid] = s

        # Re-center so sum of signed weights is strictly 0 (market-neutral!)
        mean_s = sum(raw.values()) / len(raw)
        neutral = {k: v - mean_s for k, v in raw.items()}
        abs_sum = sum(abs(v) for v in neutral.values())
        if abs_sum < 0.25:
            return {k: 0.0 for k in snapshot.instruments}

        # Normalize gross allocation smoothly by dispersion strength
        disp_scale = min(abs_sum / 0.85, 1.0)
        gross = self.params.base_gross_budget * disp_scale
        return {iid: (neutral.get(iid, 0.0) / abs_sum) * gross for iid in snapshot.instruments}

    def decide(self, snapshot: MarketSnapshot) -> StrategyIntent:
        st = snapshot.state
        clock_ms = st.clock_ms
        if len(snapshot.instruments) < 2:
            return StrategyIntent(target_weights={}, rationale="标的不足2个，跳过相对强弱")

        micros = {
            iid: extract_1m_microstructure(snapshot.klines_1m.get(iid, ()))
            for iid in snapshot.instruments
        }
        is_rebal = st.step_index == 0 or (st.step_index % self.params.rebalance_interval_hours == 0)

        if is_rebal or not self._last_weights:
            raw_weights = self._compute_scores(snapshot, micros)
        else:
            raw_weights = dict(self._last_weights)

        target_weights: dict[str, float] = {}
        urgent: set[str] = set()
        for iid in sorted(snapshot.instruments):
            fm = compute_funding_metrics(snapshot.funding.get(iid, ()), clock_ms)
            safe_w, fw_urgent = apply_funding_firewall(raw_weights.get(iid, 0.0), fm)
            if fw_urgent:
                urgent.add(iid)
            target_weights[iid] = safe_w
            self._last_weights[iid] = safe_w

        n_l = sum(1 for v in target_weights.values() if v > 0.05)
        n_s = sum(1 for v in target_weights.values() if v < -0.05)
        return StrategyIntent(
            target_weights=target_weights,
            urgent_instruments=urgent,
            rationale=f"中性相对强弱套息(多{n_l}/空{n_s})",
        )


def build_default_shield_config() -> ShieldConfig:
    return ShieldConfig(
        max_gross_leverage=2.0,
        max_single_asset_leverage=0.75,
        target_leg_daily_vol=0.026,
        dd_throttle_start=0.05,
        dd_throttle_full=0.14,
        dd_min_scale=0.25,
        maker_offset_bps=3.5,
        deadband_equity_frac=0.12,
        min_rebalance_usd=1_300.0,
        enable_catastrophe_stops=True,
        stop_vol_mult=4.2,
        stop_min_pct=0.04,
        stop_max_pct=0.10,
    )


def main() -> None:
    ShieldRunner(
        client=ArenaClient(),
        brain=RelativeCarryBrain(),
        config=build_default_shield_config(),
        history_1m_limit=180,
    ).run()


if __name__ == "__main__":
    main()
