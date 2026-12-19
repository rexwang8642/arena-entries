"""Agent #4: Quant Skeleton + Low-Frequency LLM Risk Copilot (llm_copilot_v1).

Combines a self-sufficient deterministic quant skeleton (trend + relative + funding +
1m microstructure jump/absorption + macro overlay) with a budget-paced, bounded-action
LLM Risk Copilot:
  - Under --no-llm or 402 budget exhaustion: seamlessly runs 100% pure-quant with zero
    errors and full survival guarantees.
  - With live NxtPath LLM subsidy: wakes every 12h or on crisis triggers (drawdown alert,
    1m jump shock, extreme funding) using tiered allowlisted models to modulate risk_scale,
    flag dangerous instruments, and adapt between trend/chop/crisis regimes.
"""

from __future__ import annotations

import os

from aa_sdk import ArenaClient

from contestant_lib.agents.quant_baseline_v1 import QuantBaselineBrain, QuantBaselineParams
from contestant_lib.copilot import CopilotConfig, LLMRiskCopilot
from contestant_lib.shield import (
    MarketSnapshot,
    ShieldConfig,
    ShieldRunner,
    StrategyIntent,
)
from contestant_lib.signals.macro_regime import compute_macro_overlay
from contestant_lib.signals.microstructure_1m import extract_1m_microstructure


class LLMCopilotBrain:
    """Hybrid brain: proven deterministic quant skeleton supervised by bounded LLM copilot."""

    def __init__(
        self,
        client: ArenaClient,
        *,
        quant_params: QuantBaselineParams | None = None,
        copilot_cfg: CopilotConfig | None = None,
        enable_llm: bool = True,
    ) -> None:
        self.quant = QuantBaselineBrain(
            quant_params
            or QuantBaselineParams(
                w_trend=0.58,
                w_funding=0.22,
                w_relative=0.20,
                base_conviction_scale=0.78,
                rebalance_interval_hours=4,
            )
        )
        self.enable_llm = enable_llm and (os.environ.get("AA_DISABLE_COPILOT", "0") != "1")
        self.copilot = LLMRiskCopilot(client, copilot_cfg or CopilotConfig())

    def decide(self, snapshot: MarketSnapshot) -> StrategyIntent:
        base_intent = self.quant.decide(snapshot)
        if not self.enable_llm:
            return StrategyIntent(
                target_weights=base_intent.target_weights,
                urgent_instruments=base_intent.urgent_instruments,
                rationale=f"副驾关闭|{base_intent.rationale}",
            )

        micros = {
            iid: extract_1m_microstructure(snapshot.klines_1m.get(iid, ()))
            for iid in snapshot.instruments
        }
        macro = compute_macro_overlay(snapshot.indicators, snapshot.state.clock_ms)
        directive = self.copilot.advise(snapshot, base_intent.target_weights, micros, macro)
        adj_weights, copilot_urgent = self.copilot.apply_directive(
            base_intent.target_weights, directive
        )
        urgent = set(base_intent.urgent_instruments) | copilot_urgent

        tag = (
            f"AI副驾({directive.regime}/{directive.risk_scale:.2f})"
            if directive.source in ("llm", "cached_llm")
            else "AI待命(纯量兜底)"
        )
        note_extra = f"|{directive.note}" if directive.note else ""
        return StrategyIntent(
            target_weights=adj_weights,
            urgent_instruments=urgent,
            rationale=f"{tag}{note_extra}|{base_intent.rationale}",
        )


def build_default_shield_config() -> ShieldConfig:
    return ShieldConfig(
        max_gross_leverage=2.4,
        max_single_asset_leverage=0.85,
        target_leg_daily_vol=0.030,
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
    client = ArenaClient()
    ShieldRunner(
        client=client,
        brain=LLMCopilotBrain(client),
        config=build_default_shield_config(),
        history_1m_limit=180,
    ).run()


if __name__ == "__main__":
    main()
