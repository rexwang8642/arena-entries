"""Immutable safety boundaries for the Agent Arena Survival Shield kernel.

Pure standard library — zero private dependencies so exported contestants can bundle
this package verbatim inside the offline gVisor sandbox.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ShieldConfig:
    """Hard non-bypassable survival and execution constraints."""

    # Leverage safety walls (official hard liquidation/reject ceiling is 5.0x)
    max_gross_leverage: float = 2.2
    max_single_asset_leverage: float = 0.85

    # Volatility targeting (daily annualized/daily vol basis; 0.025 = 2.5% daily target per leg)
    target_leg_daily_vol: float = 0.028
    min_daily_vol_floor: float = 0.008

    # Running drawdown governor (smoothly throttles gross exposure when underwater)
    dd_throttle_start: float = 0.06
    dd_throttle_full: float = 0.16
    dd_min_scale: float = 0.25

    # Order execution & Maker cost discipline
    maker_offset_bps: float = 3.0
    deadband_equity_frac: float = 0.05
    min_rebalance_usd: float = 1_100.0
    max_1m_volume_frac: float = 0.06
    urgent_turnover_frac: float = 0.45
    urgent_flatten_market: bool = True

    # Native exchange stop_market protection against intra-hour 1m flash-crash liquidations
    enable_catastrophe_stops: bool = True
    stop_vol_mult: float = 4.5
    stop_min_pct: float = 0.035
    stop_max_pct: float = 0.11

    # Watchdog & rank qualification safety net (official rules: >= 5 fills >= $1,000, 90s timeout)
    step_wall_budget_s: float = 55.0
    min_qualifying_trades: int = 5
    min_qualifying_notional_usd: float = 1_000.0
    qualify_probe_notional_usd: float = 1_250.0
    qualify_trigger_progress: float = 0.60

    # LLM subsidy circuit breaker (used by Stage-3 copilot brains)
    llm_budget_reserve_frac: float = 0.90

    def __post_init__(self) -> None:
        if not (0.1 <= self.max_gross_leverage <= 3.5):
            raise ValueError(
                f"max_gross_leverage must stay in [0.1, 3.5] (safe buffer below 5.0x): "
                f"{self.max_gross_leverage}"
            )
        if not (0.05 <= self.max_single_asset_leverage <= self.max_gross_leverage):
            raise ValueError("max_single_asset_leverage must be in [0.05, max_gross_leverage]")
        if not (0.01 <= self.stop_min_pct <= self.stop_max_pct <= 0.25):
            raise ValueError(
                "stop bounds must satisfy 0.01 <= stop_min_pct <= stop_max_pct <= 0.25"
            )
        if not (5.0 <= self.step_wall_budget_s <= 75.0):
            raise ValueError("step_wall_budget_s must stay in [5.0, 75.0]")
