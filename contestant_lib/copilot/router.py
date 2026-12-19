"""Budget-paced, fault-tolerant LLM Risk Copilot router with strict JSON clamping."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from aa_sdk import ArenaClient, ArenaError

from contestant_lib.copilot.config import CopilotConfig
from contestant_lib.copilot.dossier import build_market_dossier, detect_trigger
from contestant_lib.shield.runtime import MarketSnapshot
from contestant_lib.signals.macro_regime import MacroOverlay
from contestant_lib.signals.microstructure_1m import Microstructure1m

SYSTEM_PROMPT = (
    "You are a disciplined crypto/cross-asset quantitative risk supervisor. "
    "A proven deterministic quant engine already computed target weights (`quant_w`). "
    "Your ONLY role is to evaluate regime risk (trend vs chop vs cascade crisis vs squeeze) "
    "and output a compact JSON risk overlay. Never invent new symbols or chase noise. "
    "Reply with ONLY valid JSON matching:\n"
    '{"regime":"trend"|"chop"|"crisis"|"squeeze",'
    '"risk_scale":0.35..1.15,'
    '"net_bias":-0.20..0.20,'
    '"avoid_instruments":[],'
    '"note":"<=20 Chinese chars"}'
)


@dataclass(frozen=True)
class CopilotDirective:
    regime: str = "neutral"
    risk_scale: float = 1.0
    net_bias: float = 0.0
    avoid_instruments: tuple[str, ...] = field(default_factory=tuple)
    note: str = ""
    source: str = "quant_fallback"  # "llm" | "cached_llm" | "quant_fallback"
    issued_step: int = -1


NEUTRAL_DIRECTIVE = CopilotDirective()


def parse_copilot_json(
    raw_text: str,
    valid_instruments: set[str],
    cfg: CopilotConfig,
    issued_step: int,
) -> CopilotDirective | None:
    """Strictly parse and clamp LLM JSON output; returns None on malformed content."""
    if not raw_text:
        return None
    start = raw_text.find("{")
    end = raw_text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(raw_text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    regime = str(obj.get("regime", "neutral")).strip().lower()
    if regime not in ("trend", "chop", "crisis", "squeeze", "neutral"):
        regime = "neutral"

    try:
        rs = float(obj.get("risk_scale", 1.0))
    except (TypeError, ValueError):
        rs = 1.0
    if not (rs == rs):  # NaN guard
        rs = 1.0
    rs = max(cfg.min_risk_scale, min(cfg.max_risk_scale, rs))

    try:
        nb = float(obj.get("net_bias", 0.0))
    except (TypeError, ValueError):
        nb = 0.0
    if not (nb == nb):
        nb = 0.0
    nb = max(-cfg.max_abs_net_bias, min(cfg.max_abs_net_bias, nb))

    raw_avoid = obj.get("avoid_instruments", [])
    avoid: list[str] = []
    if isinstance(raw_avoid, list):
        for item in raw_avoid:
            s = str(item)
            if s in valid_instruments and s not in avoid:
                avoid.append(s)
    # Never allow avoiding every single instrument if N >= 2
    if len(valid_instruments) >= 2 and len(avoid) >= len(valid_instruments):
        avoid = avoid[:-1]

    note = str(obj.get("note", "")).strip()[:40]
    return CopilotDirective(
        regime=regime,
        risk_scale=rs,
        net_bias=nb,
        avoid_instruments=tuple(avoid),
        note=note,
        source="llm",
        issued_step=issued_step,
    )


class LLMRiskCopilot:
    """Stateful, budget-paced LLM supervisor with bulletproof pure-quant fallback."""

    def __init__(self, client: ArenaClient, config: CopilotConfig | None = None) -> None:
        self.client = client
        self.cfg = config or CopilotConfig()
        self._last_call_step: int = -1
        self._last_directive: CopilotDirective = NEUTRAL_DIRECTIVE
        self._llm_disabled_reason: str | None = None
        self._forbidden_models: set[str] = set()
        self.call_count: int = 0
        self.fallback_count: int = 0

    def _pick_model(self, is_crisis: bool, budget_left: float) -> str | None:
        # Use crisis model only if budget comfortably covers crisis reserve; otherwise routine model
        preferred = (
            self.cfg.crisis_model
            if (is_crisis and budget_left >= self.cfg.crisis_reserve_usd)
            else self.cfg.routine_model
        )
        candidates = [preferred, self.cfg.routine_model, *self.cfg.fallback_models]
        for m in candidates:
            if m not in self._forbidden_models:
                return m
        return None

    def _active_cached_or_neutral(self, step_index: int) -> CopilotDirective:
        d = self._last_directive
        if d.issued_step >= 0 and (step_index - d.issued_step) <= self.cfg.directive_ttl_hours:
            return CopilotDirective(
                regime=d.regime,
                risk_scale=d.risk_scale,
                net_bias=d.net_bias,
                avoid_instruments=d.avoid_instruments,
                note=d.note,
                source="cached_llm" if d.source in ("llm", "cached_llm") else "quant_fallback",
                issued_step=d.issued_step,
            )
        return NEUTRAL_DIRECTIVE

    def advise(
        self,
        snapshot: MarketSnapshot,
        base_weights: Mapping[str, float],
        micros: Mapping[str, Microstructure1m],
        macro: MacroOverlay,
        *,
        step_budget_s: float = 55.0,
    ) -> CopilotDirective:
        """Return an LLM or cached/fallback risk directive without ever raising."""
        st = snapshot.state
        if self._llm_disabled_reason is not None:
            return self._active_cached_or_neutral(st.step_index)

        # Check remaining LLM budget headroom
        budget_cap = float(st.llm_budget_usd) * self.cfg.budget_reserve_ratio
        spent = float(st.llm_spent_usd)
        budget_left = budget_cap - spent
        if budget_cap <= 0.0 or budget_left < self.cfg.min_budget_remaining_usd:
            self._llm_disabled_reason = "budget_cap"
            return self._active_cached_or_neutral(st.step_index)

        # Check remaining wall-clock budget inside this step
        elapsed = time.monotonic() - snapshot.step_started_monotonic
        if (step_budget_s - elapsed) < self.cfg.min_step_time_left_s:
            return self._active_cached_or_neutral(st.step_index)

        trigger, is_crisis = detect_trigger(snapshot, micros, self._last_call_step, self.cfg)
        if trigger is None:
            return self._active_cached_or_neutral(st.step_index)

        model = self._pick_model(is_crisis, budget_left)
        if model is None:
            self._llm_disabled_reason = "no_allowed_model"
            return self._active_cached_or_neutral(st.step_index)

        dossier = build_market_dossier(snapshot, base_weights, micros, macro, trigger)
        self._last_call_step = st.step_index
        self.call_count += 1

        try:
            resp = self.client.chat_completion(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": dossier},
                ],
                temperature=self.cfg.temperature,
                max_tokens=self.cfg.max_tokens,
            )
            choices = resp.get("choices", [])
            content = str(choices[0]["message"]["content"]) if choices else ""
            parsed = parse_copilot_json(
                content,
                set(snapshot.instruments.keys()),
                self.cfg,
                issued_step=st.step_index,
            )
            if parsed is not None:
                self._last_directive = parsed
                return parsed
            self.fallback_count += 1
            return self._active_cached_or_neutral(st.step_index)
        except ArenaError as err:
            self.fallback_count += 1
            if err.status == 402 or err.code == "arena_llm_budget_exceeded":
                self._llm_disabled_reason = "budget_402"
            elif err.status == 503:
                # Local --no-llm mode: disable further LLM HTTP calls cleanly
                self._llm_disabled_reason = "no_llm_503"
            elif err.status == 403 or err.code == "arena_model_forbidden":
                self._forbidden_models.add(model)
            return self._active_cached_or_neutral(st.step_index)
        except Exception:
            self.fallback_count += 1
            return self._active_cached_or_neutral(st.step_index)

    def apply_directive(
        self,
        base_weights: Mapping[str, float],
        directive: CopilotDirective,
    ) -> tuple[dict[str, float], set[str]]:
        """Apply bounded LLM risk scaling, avoid haircuts, and gentle net bias to quant weights."""
        out: dict[str, float] = {}
        urgent: set[str] = set()
        avoid_set = set(directive.avoid_instruments)

        for iid, w in base_weights.items():
            adj = w * directive.risk_scale
            if iid in avoid_set:
                adj *= self.cfg.avoid_haircut_mult
                if abs(w) > 0.15:
                    urgent.add(iid)
            elif abs(adj) > 0.08 and directive.net_bias != 0.0:
                # Only apply net_bias gently to already-active legs (never fabricate random opens)
                adj += directive.net_bias * 0.5
            out[iid] = max(-1.0, min(1.0, adj))

        if directive.regime == "crisis" and directive.risk_scale <= 0.55:
            urgent.update(iid for iid, w in base_weights.items() if abs(w) > 0.20)
        return out, urgent
