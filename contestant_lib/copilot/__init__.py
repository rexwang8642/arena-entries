"""Low-frequency, budget-paced, bounded-action LLM Risk Copilot for Agent Arena."""

from contestant_lib.copilot.config import CopilotConfig
from contestant_lib.copilot.dossier import build_market_dossier, detect_trigger
from contestant_lib.copilot.router import CopilotDirective, LLMRiskCopilot, parse_copilot_json

__all__ = [
    "CopilotConfig",
    "CopilotDirective",
    "LLMRiskCopilot",
    "build_market_dossier",
    "detect_trigger",
    "parse_copilot_json",
]
