"""Compact structured market dossier builder (<400 tokens) for LLM Risk Copilot."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping

from contestant_lib.copilot.config import CopilotConfig
from contestant_lib.shield.runtime import MarketSnapshot
from contestant_lib.signals.funding_alpha import compute_funding_metrics
from contestant_lib.signals.macro_regime import MacroOverlay
from contestant_lib.signals.microstructure_1m import Microstructure1m


def detect_trigger(
    snapshot: MarketSnapshot,
    micros: Mapping[str, Microstructure1m],
    last_call_step: int,
    cfg: CopilotConfig,
) -> tuple[str | None, bool]:
    """Decide whether to wake the LLM this step.

    Returns ``(trigger_reason, is_crisis)``. Returns ``(None, False)`` when no call is needed.
    """
    step = snapshot.state.step_index
    since_last = step - last_call_step if last_call_step >= 0 else 9999
    if since_last < cfg.min_cooldown_hours and step > 0:
        return None, False

    # 1. Crisis triggers (can wake early after min_cooldown_hours)
    if snapshot.current_drawdown >= cfg.dd_alert_threshold:
        return f"drawdown_{snapshot.current_drawdown * 100:.1f}pct", True

    for iid, m in micros.items():
        if m.jump_ratio >= cfg.jump_alert_threshold and m.volume_climax >= 2.5:
            sym = snapshot.instruments[iid].symbol
            return f"1m_jump_shock_{sym}", True

    clock_ms = snapshot.state.clock_ms
    for iid in snapshot.instruments:
        fm = compute_funding_metrics(snapshot.funding.get(iid, ()), clock_ms)
        if abs(fm.ann_24h) >= cfg.funding_alert_ann:
            sym = snapshot.instruments[iid].symbol
            return f"extreme_funding_{sym}", True

    # 2. Routine low-frequency cadence (step 0 or every routine_interval_hours)
    if step == 0 or since_last >= cfg.routine_interval_hours:
        return "scheduled_regime_review", False

    return None, False


def build_market_dossier(
    snapshot: MarketSnapshot,
    base_weights: Mapping[str, float],
    micros: Mapping[str, Microstructure1m],
    macro: MacroOverlay,
    trigger: str,
) -> str:
    """Compress full market state into a compact, deterministic JSON briefing string."""
    st = snapshot.state
    acct = snapshot.account
    eq = float(acct.equity) if acct.equity > 0 else 1.0
    pos_map = {p.instrument_id: p for p in acct.positions}

    assets: list[dict[str, object]] = []
    for iid in sorted(snapshot.instruments):
        bars = snapshot.klines_1h.get(iid, ())
        r24 = 0.0
        r72 = 0.0
        if len(bars) >= 25 and float(bars[-25].close) > 0:
            r24 = math.log(float(bars[-1].close) / float(bars[-25].close)) * 100.0
        if len(bars) >= 73 and float(bars[-73].close) > 0:
            r72 = math.log(float(bars[-1].close) / float(bars[-73].close)) * 100.0

        fm = compute_funding_metrics(snapshot.funding.get(iid, ()), st.clock_ms)
        mc = micros.get(iid)
        pos = pos_map.get(iid)
        cur_w = float(pos.qty * pos.mark_px) / eq if pos else 0.0

        assets.append(
            {
                "id": iid,
                "r24h": round(r24, 2),
                "r72h": round(r72, 2),
                "dvol_pct": round(snapshot.daily_vol.get(iid, 0.03) * 100.0, 2),
                "fund24_ann": round(fm.ann_24h * 100.0, 1),
                "clv1m": round(mc.absorption_clv, 2) if mc else 0.0,
                "jump1m": round(mc.jump_ratio, 2) if mc else 1.0,
                "flush1m": round(mc.flush_exhaustion, 2) if mc else 0.0,
                "cur_w": round(cur_w, 2),
                "quant_w": round(base_weights.get(iid, 0.0), 2),
            }
        )

    ind_summary: dict[str, float] = {}
    for name in ("deribit_btc_dvol", "btc_etf_net_flow_usd_m", "fear_greed"):
        rows = [r for r in snapshot.indicators.get(name, ()) if r.available_at_ms <= st.clock_ms]
        if rows:
            rows.sort(key=lambda r: r.available_at_ms)
            ind_summary[name] = round(float(rows[-1].value), 2)

    payload = {
        "step": st.step_index,
        "total_steps": st.total_steps,
        "trigger": trigger,
        "dd_pct": round(snapshot.current_drawdown * 100.0, 2),
        "lev": round(float(acct.leverage), 2),
        "macro_note": macro.note or "none",
        "indicators": ind_summary,
        "assets": assets,
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
