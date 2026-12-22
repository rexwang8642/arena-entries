"""Budget-paced, fault-tolerant LLM Risk Copilot router with strict JSON clamping."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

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
    "Reply with ONLY a single valid JSON object (no markdown, no commentary):\n"
    '{"regime":"trend"|"chop"|"crisis"|"squeeze",'
    '"risk_scale":0.35..1.15,'
    '"net_bias":-0.20..0.20,'
    '"avoid_instruments":[],'
    '"note":"<=20 Chinese chars"}'
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_DIRECTIVE_KEYS = frozenset({"regime", "risk_scale", "net_bias", "avoid_instruments", "note"})


def _extract_message_texts(resp: Mapping[str, Any]) -> list[str]:
    """Extract candidate text strings from an OpenAI-compatible chat completion response."""
    choices = resp.get("choices")
    if not isinstance(choices, list) or not choices:
        return []
    first = choices[0]
    if not isinstance(first, Mapping):
        return []
    msg = first.get("message")
    if not isinstance(msg, Mapping):
        return []

    texts: list[str] = []
    raw_content = msg.get("content")
    if isinstance(raw_content, str) and raw_content.strip():
        texts.append(raw_content)
    elif isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        joined = "\n".join(p for p in parts if p.strip())
        if joined:
            texts.append(joined)

    # Secondary fallback for reasoning models that emit JSON inside reasoning_content
    for extra_key in ("reasoning_content", "reasoning"):
        extra = msg.get(extra_key)
        if isinstance(extra, str) and extra.strip():
            texts.append(extra)
    return texts


def _extract_best_json_object(raw_text: str) -> dict[str, Any] | None:
    """Find the best JSON directive object even amid <think> tags, markdown, or extra braces."""
    if not raw_text:
        return None
    cleaned = _THINK_BLOCK_RE.sub(" ", raw_text)
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []

    for text in (cleaned, raw_text):
        pos = 0
        n = len(text)
        while pos < n:
            idx = text.find("{", pos)
            if idx < 0:
                break
            try:
                obj, end_idx = decoder.raw_decode(text, idx)
            except json.JSONDecodeError:
                pos = idx + 1
                continue
            if isinstance(obj, dict):
                candidates.append(obj)
            pos = max(idx + 1, end_idx)
        if candidates:
            break

    if not candidates:
        return None
    # Prefer the last JSON dict that contains at least one expected directive field
    for obj in reversed(candidates):
        if any(k in _DIRECTIVE_KEYS for k in obj):
            return obj
    return candidates[-1]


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
    obj = _extract_best_json_object(raw_text)
    if obj is None:
        return None
    # Require at least one recognized directive field so random JSON snippets are rejected
    if not any(k in _DIRECTIVE_KEYS for k in obj):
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

    def _candidate_models(self, is_crisis: bool, budget_left: float) -> list[str]:
        # Use crisis model only if budget comfortably covers crisis reserve; otherwise routine model
        preferred = (
            self.cfg.crisis_model
            if (is_crisis and budget_left >= self.cfg.crisis_reserve_usd)
            else self.cfg.routine_model
        )
        ordered = [preferred, self.cfg.routine_model, *self.cfg.fallback_models]
        seen: set[str] = set()
        out: list[str] = []
        for m in ordered:
            if m not in seen and m not in self._forbidden_models:
                seen.add(m)
                out.append(m)
        return out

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

        candidates = self._candidate_models(is_crisis, budget_left)
        if not candidates:
            self._llm_disabled_reason = "no_allowed_model"
            return self._active_cached_or_neutral(st.step_index)

        dossier = build_market_dossier(snapshot, base_weights, micros, macro, trigger)
        self._last_call_step = st.step_index
        valid_insts = set(snapshot.instruments.keys())

        # Try primary model; on parse/403/transient error, retry 1 fallback if step budget allows
        for attempt_idx, model in enumerate(candidates[:2]):
            if attempt_idx > 0:
                elapsed_now = time.monotonic() - snapshot.step_started_monotonic
                if (step_budget_s - elapsed_now) < self.cfg.min_step_time_left_s:
                    break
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
                for candidate_text in _extract_message_texts(resp):
                    parsed = parse_copilot_json(
                        candidate_text,
                        valid_insts,
                        self.cfg,
                        issued_step=st.step_index,
                    )
                    if parsed is not None:
                        self._last_directive = parsed
                        return parsed
                self.fallback_count += 1
            except ArenaError as err:
                self.fallback_count += 1
                if err.status == 402 or err.code == "arena_llm_budget_exceeded":
                    self._llm_disabled_reason = "budget_402"
                    break
                if err.status == 503:
                    # Local --no-llm mode: disable further LLM HTTP calls cleanly
                    self._llm_disabled_reason = "no_llm_503"
                    break
                if err.status == 403 or err.code == "arena_model_forbidden":
                    self._forbidden_models.add(model)
                    continue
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
