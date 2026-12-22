"""Configuration and strict safety bounds for the LLM Risk Copilot."""

from __future__ import annotations

from dataclasses import dataclass

# Strictly restricted to official AGENT_GUIDE.md §6 allowlist (zero forbidden models).
WHITELISTED_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4-flash",
    "claude-code-api/claude-haiku-5-5",
    "claude-code-api/claude-sonnet-5-5",
    "gemini/gemini-4-neon",
    "gemini/gemini-4-carbon",
    "codex/gpt-6.1-sol",
    "deepseek/deepseek-v4-pro",
)


@dataclass(frozen=True)
class CopilotConfig:
    """Budget-safe, bounded-action configuration for low-frequency LLM risk supervision."""

    routine_model: str = "claude-code-api/claude-haiku-5-5"
    crisis_model: str = "claude-code-api/claude-sonnet-5-5"
    fallback_models: tuple[str, ...] = (
        "deepseek/deepseek-v4-flash",
        "claude-code-api/claude-sonnet-5-5",
        "gemini/gemini-4-neon",
    )

    # Call cadence & pacing (protects $20 blind budget across 30-90 day seasons)
    routine_interval_hours: int = 12
    min_cooldown_hours: int = 4
    directive_ttl_hours: int = 18
    budget_reserve_ratio: float = 0.88
    min_budget_remaining_usd: float = 0.15
    crisis_reserve_usd: float = 2.00

    # Strict action bounds (LLM can de-risk or gently tilt, NEVER YOLO past Shield limits)
    min_risk_scale: float = 0.35
    max_risk_scale: float = 1.15
    max_abs_net_bias: float = 0.20
    avoid_haircut_mult: float = 0.50

    # Inference limits (generous headroom for thinking/reasoning models)
    max_tokens: int = 1200
    temperature: float = 0.0
    min_step_time_left_s: float = 15.0

    # Event trigger thresholds (wake crisis model only on meaningful stress)
    dd_alert_threshold: float = 0.045
    jump_alert_threshold: float = 2.8
    funding_alert_ann: float = 0.65

    def __post_init__(self) -> None:
        if self.routine_model not in WHITELISTED_MODELS:
            raise ValueError(f"routine_model not in official allowlist: {self.routine_model}")
        if self.crisis_model not in WHITELISTED_MODELS:
            raise ValueError(f"crisis_model not in official allowlist: {self.crisis_model}")
        if not (0.10 <= self.min_risk_scale <= 1.0 <= self.max_risk_scale <= 1.30):
            raise ValueError("Invalid risk_scale bounds")
        if not (0.0 <= self.max_abs_net_bias <= 0.35):
            raise ValueError("Invalid max_abs_net_bias")
