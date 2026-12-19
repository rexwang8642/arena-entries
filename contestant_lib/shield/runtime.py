"""Non-bypassable Survival Shield execution runtime for Agent Arena contestants.

Every contestant runs inside ``ShieldRunner``. Strategy brains only output desired
signed weights (``StrategyIntent``); the Shield owns:
  1. Incremental market snapshot caching (1h/1m klines, funding, indicators).
  2. Volatility-targeted single-asset & gross leverage hard ceilings (far below 5.0x).
  3. Running peak-to-trough drawdown exposure throttling.
  4. Maker-first limit execution (2 bps, 0 slippage) with urgent market fallback.
  5. 1-minute liquidity capping (stays well under the 10% single-minute bar cap).
  6. Native ``stop_market`` ``reduce_only=True`` catastrophe stops on every open position.
  7. Per-step wall-clock watchdog, exception isolation, and 5-trade rank-qualification guard.
"""

from __future__ import annotations

import sys
import time
import traceback
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Protocol

from aa_sdk import (
    AccountState,
    ArenaClient,
    ArenaError,
    ArenaState,
    Fill,
    FundingEvent,
    IndicatorValue,
    Instrument,
    Kline,
)

from contestant_lib.shield.config import ShieldConfig
from contestant_lib.shield.vol import estimate_1m_quote_volume_median, estimate_daily_vol


@dataclass
class MarketSnapshot:
    """Strictly causal market and account snapshot passed to a StrategyBrain each hour."""

    state: ArenaState
    account: AccountState
    instruments: dict[str, Instrument]
    klines_1h: dict[str, list[Kline]]
    klines_1m: dict[str, list[Kline]]
    funding: dict[str, list[FundingEvent]]
    indicators: dict[str, list[IndicatorValue]]
    daily_vol: dict[str, float]
    fills: list[Fill]
    qualifying_trade_count: int
    peak_equity: Decimal
    current_drawdown: float
    step_started_monotonic: float


@dataclass
class StrategyIntent:
    """Pure directional & conviction output from a StrategyBrain (no raw lots or orders)."""

    target_weights: dict[str, float] = field(default_factory=dict)
    urgent_instruments: set[str] = field(default_factory=set)
    rationale: str = ""


class StrategyBrain(Protocol):
    """Pluggable strategy interface executed strictly inside the Survival Shield."""

    def decide(self, snapshot: MarketSnapshot) -> StrategyIntent: ...


def quantize_step(value: Decimal, step: Decimal, *, rounding: str = ROUND_DOWN) -> Decimal:
    if step <= 0:
        return value
    units = (value / step).to_integral_value(rounding=rounding)
    res = units * step
    return res.normalize() if res != 0 else Decimal("0")


def _clean_decimal(val: Decimal, max_dp: int = 8) -> Decimal:
    q = Decimal(10) ** (-max_dp)
    res = val.quantize(q, rounding=ROUND_DOWN)
    return res if res != 0 else Decimal("0")


class ShieldRunner:
    """Deterministic survival-hardened execution loop wrapping any StrategyBrain."""

    def __init__(
        self,
        client: ArenaClient,
        brain: StrategyBrain,
        config: ShieldConfig | None = None,
        *,
        history_1h_limit: int = 400,
        history_1m_limit: int = 120,
        funding_limit: int = 50,
    ) -> None:
        self.client = client
        self.brain = brain
        self.cfg = config or ShieldConfig()
        self.history_1h_limit = history_1h_limit
        self.history_1m_limit = history_1m_limit
        self.funding_limit = funding_limit

        self._instruments: dict[str, Instrument] = {}
        self._indicator_names: list[str] = []
        self._klines_1h_cache: dict[str, list[Kline]] = {}
        self._funding_cache: dict[str, list[FundingEvent]] = {}
        self._peak_equity: Decimal = Decimal("0")
        self._order_seq: int = 0
        self._qualify_probe_side: int = 1
        self._seen_stop_fill_ids: set[str] = set()
        # inst_id -> (blocked_direction_sign, unlock_step_index)
        self._stop_cooldown: dict[str, tuple[int, int]] = {}
        # inst_id -> direction_sign of resting Maker limit that missed fill last step
        self._pending_maker_dir: dict[str, int] = {}

    def _next_cid(self, step_index: int, tag: str, symbol: str) -> str:
        self._order_seq += 1
        clean_sym = "".join(ch for ch in symbol if ch.isalnum())[:12]
        return f"sh-{step_index}-{tag}-{clean_sym}-{self._order_seq}"

    def _init_static_metadata(self) -> None:
        if not self._instruments:
            self._instruments = {inst.id: inst for inst in self.client.instruments()}
        if not self._indicator_names:
            try:
                self._indicator_names = list(self.client.indicator_series())
            except ArenaError:
                self._indicator_names = []

    def _refresh_klines_1h(self, inst_id: str) -> list[Kline]:
        cached = self._klines_1h_cache.get(inst_id)
        if not cached:
            bars = self.client.klines(inst_id, interval="1h", limit=self.history_1h_limit)
            self._klines_1h_cache[inst_id] = list(bars)
            return self._klines_1h_cache[inst_id]
        # Incremental fetch: pull last 4 bars and merge by open_ms
        recent = self.client.klines(inst_id, interval="1h", limit=4)
        last_ms = cached[-1].open_ms
        for b in recent:
            if b.open_ms > last_ms:
                cached.append(b)
                last_ms = b.open_ms
        max_keep = max(self.history_1h_limit, 600)
        if len(cached) > max_keep:
            del cached[:-max_keep]
        return cached

    def _refresh_funding(self, inst_id: str) -> list[FundingEvent]:
        cached = self._funding_cache.get(inst_id)
        if not cached:
            ev = self.client.funding(inst_id, limit=self.funding_limit)
            self._funding_cache[inst_id] = list(ev)
            return self._funding_cache[inst_id]
        recent = self.client.funding(inst_id, limit=6)
        last_ts = cached[-1].funding_ts_ms
        for item in recent:
            if item.funding_ts_ms > last_ts:
                cached.append(item)
                last_ts = item.funding_ts_ms
        if len(cached) > 200:
            del cached[:-200]
        return cached

    def _build_snapshot(self, st: ArenaState, t0: float) -> MarketSnapshot:
        acct = self.client.account()
        if acct.equity > self._peak_equity:
            self._peak_equity = acct.equity
        dd = 0.0
        if self._peak_equity > 0:
            dd = max(0.0, float((self._peak_equity - acct.equity) / self._peak_equity))

        klines_1h: dict[str, list[Kline]] = {}
        klines_1m: dict[str, list[Kline]] = {}
        funding: dict[str, list[FundingEvent]] = {}
        daily_vol: dict[str, float] = {}

        for inst_id in sorted(self._instruments):
            b1h = self._refresh_klines_1h(inst_id)
            klines_1h[inst_id] = b1h
            # Only fetch recent 1m bars if we have comfortable time budget left
            if (time.monotonic() - t0) < self.cfg.step_wall_budget_s * 0.45:
                try:
                    klines_1m[inst_id] = list(
                        self.client.klines(inst_id, interval="1m", limit=self.history_1m_limit)
                    )
                except ArenaError:
                    klines_1m[inst_id] = []
            else:
                klines_1m[inst_id] = []
            try:
                funding[inst_id] = self._refresh_funding(inst_id)
            except ArenaError:
                funding[inst_id] = []
            daily_vol[inst_id] = estimate_daily_vol(b1h, floor=self.cfg.min_daily_vol_floor)

        indicators: dict[str, list[IndicatorValue]] = {}
        if (time.monotonic() - t0) < self.cfg.step_wall_budget_s * 0.60:
            for name in self._indicator_names:
                try:
                    indicators[name] = list(self.client.indicator_values(name, limit=60))
                except ArenaError:
                    indicators[name] = []

        try:
            fills = list(self.client.fills())
        except ArenaError:
            fills = []

        min_q = Decimal(str(self.cfg.min_qualifying_notional_usd))
        qualifying = sum(1 for f in fills if f.notional >= min_q)

        # Detect any newly triggered catastrophe stop_market fill -> 6h same-side re-entry cooldown
        for f in fills:
            if f.fill_id not in self._seen_stop_fill_ids and "-stp-" in f.client_order_id:
                self._seen_stop_fill_ids.add(f.fill_id)
                # A sell stop closed a long (+1); a buy stop closed a short (-1)
                stopped_dir = 1 if f.side == "sell" else -1
                self._stop_cooldown[f.instrument_id] = (stopped_dir, st.step_index + 6)

        return MarketSnapshot(
            state=st,
            account=acct,
            instruments=self._instruments,
            klines_1h=klines_1h,
            klines_1m=klines_1m,
            funding=funding,
            indicators=indicators,
            daily_vol=daily_vol,
            fills=fills,
            qualifying_trade_count=qualifying,
            peak_equity=self._peak_equity,
            current_drawdown=dd,
            step_started_monotonic=t0,
        )

    def _drawdown_scale(self, dd: float) -> float:
        if dd <= self.cfg.dd_throttle_start:
            return 1.0
        if dd >= self.cfg.dd_throttle_full:
            return self.cfg.dd_min_scale
        span = max(self.cfg.dd_throttle_full - self.cfg.dd_throttle_start, 1e-6)
        frac = (dd - self.cfg.dd_throttle_start) / span
        return 1.0 - frac * (1.0 - self.cfg.dd_min_scale)

    def sanitize_weights(
        self,
        raw_weights: dict[str, float],
        snapshot: MarketSnapshot,
    ) -> dict[str, float]:
        """Enforce non-bypassable vol cap, per-asset cap, drawdown governor, and gross wall."""
        dd_scale = self._drawdown_scale(snapshot.current_drawdown)
        cleaned: dict[str, float] = {}

        for inst_id in snapshot.instruments:
            w = float(raw_weights.get(inst_id, 0.0))
            if not (w == w) or abs(w) < 1e-6:  # NaN or near-zero
                cleaned[inst_id] = 0.0
                continue
            cd = self._stop_cooldown.get(inst_id)
            if cd is not None and snapshot.state.step_index < cd[1]:
                blocked_sign = cd[0]
                if (w > 0 and blocked_sign > 0) or (w < 0 and blocked_sign < 0):
                    cleaned[inst_id] = 0.0
                    continue
            dvol = max(snapshot.daily_vol.get(inst_id, 0.03), self.cfg.min_daily_vol_floor)
            vol_cap = self.cfg.target_leg_daily_vol / dvol
            per_asset_cap = min(self.cfg.max_single_asset_leverage, vol_cap) * dd_scale
            if w > per_asset_cap:
                w = per_asset_cap
            elif w < -per_asset_cap:
                w = -per_asset_cap
            cleaned[inst_id] = w

        gross = sum(abs(v) for v in cleaned.values())
        gross_cap = self.cfg.max_gross_leverage * dd_scale
        if gross > gross_cap and gross > 0.0:
            scale = gross_cap / gross
            cleaned = {k: v * scale for k, v in cleaned.items()}
        return cleaned

    def _maybe_inject_rank_qualification(
        self,
        weights: dict[str, float],
        snapshot: MarketSnapshot,
    ) -> tuple[dict[str, float], set[str], str]:
        """Ensure rank qualification (>=5 fills >= $1,000) if nearing season end with low trades."""
        needed = self.cfg.min_qualifying_trades - snapshot.qualifying_trade_count
        if needed <= 0:
            return weights, set(), ""

        total = max(snapshot.state.total_steps, 1)
        remaining = total - snapshot.state.step_index
        progress = snapshot.state.step_index / total
        # Trigger if past trigger progress OR remaining steps barely enough for needed round-trips
        if progress < self.cfg.qualify_trigger_progress and remaining > needed * 4 + 6:
            return weights, set(), ""

        # Pick the most liquid instrument with valid price
        best_id: str | None = None
        best_liq = -1.0
        for inst_id, bars in snapshot.klines_1h.items():
            if not bars:
                continue
            liq = sum(float(b.quote_volume) for b in bars[-12:])
            if liq > best_liq:
                best_liq = liq
                best_id = inst_id
        if best_id is None or snapshot.account.equity <= 0:
            return weights, set(), ""

        # Only trigger every 2 steps so fills settle cleanly without self-churning
        if snapshot.state.step_index % 2 != 0 and remaining > needed + 2:
            return weights, set(), ""

        probe_w = self.cfg.qualify_probe_notional_usd / float(snapshot.account.equity)
        probe_w = min(probe_w, 0.05)  # Tiny <= 5% equity probe
        pos_map = {p.instrument_id: p for p in snapshot.account.positions}
        cur_pos = pos_map.get(best_id)
        cur_w = 0.0
        if cur_pos and snapshot.account.equity > 0:
            cur_w = float((cur_pos.qty * cur_pos.mark_px) / snapshot.account.equity)

        out = dict(weights)
        if abs(cur_w - out.get(best_id, 0.0)) * float(snapshot.account.equity) >= 1_150.0:
            # Strategy already plans a qualifying trade this step
            return out, {best_id}, ""

        # Toggle tiny +/- probe offset so we produce a real qualifying fill safely
        if abs(cur_w) * float(snapshot.account.equity) >= 1_150.0:
            # Close existing tiny probe to flat (1 qualifying fill, reduces risk!)
            out[best_id] = 0.0
        else:
            out[best_id] = self._qualify_probe_side * probe_w
            self._qualify_probe_side *= -1
        return out, {best_id}, "入榜达标保护"

    def _execute_rebalance(
        self,
        snapshot: MarketSnapshot,
        target_weights: dict[str, float],
        urgent_instruments: set[str],
    ) -> list[str]:
        """Cancel stale orders, execute risk-reducing legs first, then Maker/market opens."""
        st = snapshot.state
        acct = snapshot.account
        equity = acct.equity
        if equity <= 0:
            return ["净值异常跳过下单"]

        # Cancel all stale limit & stop orders before reconciling this hour's targets
        if acct.open_orders:
            try:
                self.client.cancel_all("")
            except ArenaError:
                pass

        pos_map = {p.instrument_id: p for p in acct.positions}
        notes: list[str] = []

        # Build rebalance deltas per instrument:
        # (inst_id, is_reducing, is_closing_to_flat, delta_qty, cur_qty, mark_px, urgent)
        plan: list[tuple[str, bool, bool, Decimal, Decimal, Decimal, bool]] = []
        for inst_id, inst in sorted(snapshot.instruments.items()):
            bars = snapshot.klines_1h.get(inst_id)
            if not bars:
                continue
            mark_px = bars[-1].close
            if mark_px <= 0:
                continue
            cur_pos = pos_map.get(inst_id)
            cur_qty = cur_pos.qty if cur_pos else Decimal("0")
            cur_notional = cur_qty * mark_px

            tw = target_weights.get(inst_id, 0.0)
            target_notional = equity * Decimal(str(round(tw, 6)))
            delta_notional = target_notional - cur_notional
            abs_delta = abs(delta_notional)

            is_closing_to_flat = abs(tw) < 1e-6 and cur_qty != 0
            deadband_usd = max(
                float(equity) * self.cfg.deadband_equity_frac,
                self.cfg.min_rebalance_usd,
            )
            is_urgent = inst_id in urgent_instruments

            if not is_closing_to_flat and not is_urgent and float(abs_delta) < deadband_usd:
                continue
            if float(abs_delta) < float(inst.min_notional) * 1.1:
                continue

            if is_closing_to_flat:
                delta_qty = -cur_qty
            else:
                raw_qty = abs_delta / mark_px
                q_qty = quantize_step(raw_qty, inst.lot_size, rounding=ROUND_DOWN)
                if q_qty <= 0 or (q_qty * mark_px) < inst.min_notional:
                    continue
                delta_qty = q_qty if delta_notional > 0 else -q_qty

            # Determine if this trade strictly reduces current position
            is_reducing = (cur_qty > 0 and delta_qty < 0 and abs(delta_qty) <= cur_qty) or (
                cur_qty < 0 and delta_qty > 0 and abs(delta_qty) <= abs(cur_qty)
            )
            if not is_urgent and float(abs_delta) >= float(equity) * self.cfg.urgent_turnover_frac:
                is_urgent = True

            plan.append(
                (inst_id, is_reducing, is_closing_to_flat, delta_qty, cur_qty, mark_px, is_urgent)
            )

        # Execute risk-reducing trades FIRST to free margin before any risk-increasing entries
        plan.sort(key=lambda item: (0 if item[1] else 1, item[0]))

        for (
            inst_id,
            is_reducing,
            is_closing_to_flat,
            delta_qty,
            cur_qty,
            mark_px,
            is_urgent,
        ) in plan:
            if (time.monotonic() - snapshot.step_started_monotonic) > self.cfg.step_wall_budget_s:
                notes.append("接近步时限停单")
                break

            inst = snapshot.instruments[inst_id]
            side = "buy" if delta_qty > 0 else "sell"
            abs_qty = abs(delta_qty)

            # Cap single market order size against conservative 1m liquidity (<= 6% of 1m bar)
            liq_1m = estimate_1m_quote_volume_median(
                snapshot.klines_1m.get(inst_id, ()), snapshot.klines_1h.get(inst_id, ())
            )
            max_mkt_notional = Decimal(str(max(liq_1m * self.cfg.max_1m_volume_frac, 2_500.0)))

            # Split sign-flips cleanly: reduce existing position first, then open opposite leg
            if (cur_qty > 0 and delta_qty < -cur_qty) or (cur_qty < 0 and delta_qty > abs(cur_qty)):
                close_qty = abs(cur_qty)
                open_qty = quantize_step(abs_qty - close_qty, inst.lot_size, rounding=ROUND_DOWN)
                self._submit_order(
                    st.step_index,
                    inst,
                    side,
                    close_qty,
                    mark_px,
                    reduce_only=True,
                    use_market=True,
                    max_mkt_notional=max_mkt_notional,
                    notes=notes,
                )
                if open_qty > 0 and (open_qty * mark_px) >= inst.min_notional:
                    self._submit_order(
                        st.step_index,
                        inst,
                        side,
                        open_qty,
                        mark_px,
                        reduce_only=False,
                        use_market=is_urgent,
                        max_mkt_notional=max_mkt_notional,
                        notes=notes,
                    )
            else:
                # Use Taker market ONLY for urgent orders or full flatten-to-zero exits;
                # routine partial trims use passive Maker limit orders to save 7+ bps/leg!
                use_market = is_urgent or (is_closing_to_flat and self.cfg.urgent_flatten_market)
                self._submit_order(
                    st.step_index,
                    inst,
                    side,
                    abs_qty,
                    mark_px,
                    reduce_only=is_reducing,
                    use_market=use_market,
                    max_mkt_notional=max_mkt_notional,
                    notes=notes,
                )

        # Refresh catastrophe stop_market orders on all currently open positions
        if self.cfg.enable_catastrophe_stops:
            self._place_catastrophe_stops(snapshot)

        return notes

    def _submit_order(
        self,
        step_index: int,
        inst: Instrument,
        side: str,
        qty: Decimal,
        mark_px: Decimal,
        *,
        reduce_only: bool,
        use_market: bool,
        max_mkt_notional: Decimal,
        notes: list[str],
    ) -> None:
        q = quantize_step(qty, inst.lot_size, rounding=ROUND_DOWN)
        if q <= 0 or (q * mark_px) < inst.min_notional:
            return

        if use_market:
            # Cap single market order notional to stay safely below 10% 1m bar liquidity limit
            if not reduce_only and (q * mark_px) > max_mkt_notional:
                q = quantize_step(max_mkt_notional / mark_px, inst.lot_size, rounding=ROUND_DOWN)
                if q <= 0 or (q * mark_px) < inst.min_notional:
                    return
            try:
                self.client.place_order(
                    step_index=step_index,
                    client_order_id=self._next_cid(step_index, "m", inst.symbol),
                    instrument_id=inst.id,
                    side=side,
                    order_type="market",
                    qty=_clean_decimal(q),
                    reduce_only=reduce_only,
                )
                notes.append(f"{inst.symbol}{'买' if side == 'buy' else '卖'}(市)")
            except ArenaError as err:
                notes.append(f"{inst.symbol}跳过({err.code})")
            return

        # Maker-first passive limit order (captures 2 bps fee + 0 slippage if touched in next 60m).
        # If the exact same direction missed fill on the prior step, tighten offset to 0.5 bps.
        req_dir = 1 if side == "buy" else -1
        eff_offset_bps = (
            min(self.cfg.maker_offset_bps, 0.5)
            if self._pending_maker_dir.get(inst.id) == req_dir
            else self.cfg.maker_offset_bps
        )
        offset = Decimal(str(eff_offset_bps)) / Decimal("10000")
        if side == "buy":
            raw_px = mark_px * (Decimal("1") - offset)
            lim_px = quantize_step(raw_px, inst.tick_size, rounding=ROUND_DOWN)
        else:
            raw_px = mark_px * (Decimal("1") + offset)
            lim_px = quantize_step(raw_px, inst.tick_size, rounding=ROUND_UP)

        if lim_px <= 0:
            return
        try:
            self.client.place_order(
                step_index=step_index,
                client_order_id=self._next_cid(step_index, "l", inst.symbol),
                instrument_id=inst.id,
                side=side,
                order_type="limit",
                qty=_clean_decimal(q),
                price=_clean_decimal(lim_px),
                reduce_only=reduce_only,
            )
            self._pending_maker_dir[inst.id] = req_dir
            notes.append(f"{inst.symbol}{'买' if side == 'buy' else '卖'}(挂)")
        except ArenaError as err:
            notes.append(f"{inst.symbol}挂单跳过({err.code})")

    def _place_catastrophe_stops(self, snapshot: MarketSnapshot) -> None:
        """Attach native reduce_only stop_market orders on every active position."""
        # Re-read account positions AFTER immediate market fills this step
        try:
            acct = self.client.account()
        except ArenaError:
            return
        st = snapshot.state
        for pos in acct.positions:
            if pos.qty == 0:
                continue
            inst = snapshot.instruments.get(pos.instrument_id)
            if inst is None or pos.mark_px <= 0:
                continue
            dvol = snapshot.daily_vol.get(pos.instrument_id, 0.03)
            dist = min(
                max(dvol * self.cfg.stop_vol_mult, self.cfg.stop_min_pct),
                self.cfg.stop_max_pct,
            )
            dist_dec = Decimal(str(round(dist, 5)))
            abs_qty = quantize_step(abs(pos.qty), inst.lot_size, rounding=ROUND_DOWN)
            if abs_qty <= 0:
                continue
            if pos.qty > 0:
                stop_px = quantize_step(
                    pos.mark_px * (Decimal("1") - dist_dec), inst.tick_size, rounding=ROUND_DOWN
                )
                side = "sell"
            else:
                stop_px = quantize_step(
                    pos.mark_px * (Decimal("1") + dist_dec), inst.tick_size, rounding=ROUND_UP
                )
                side = "buy"
            if stop_px <= 0:
                continue
            try:
                self.client.place_order(
                    step_index=st.step_index,
                    client_order_id=self._next_cid(st.step_index, "stp", inst.symbol),
                    instrument_id=inst.id,
                    side=side,
                    order_type="stop_market",
                    qty=_clean_decimal(abs_qty),
                    price=_clean_decimal(stop_px),
                    reduce_only=True,
                )
            except ArenaError:
                pass

    def run(self) -> None:
        """Execute the full Agent Arena loop with end-to-end survival guarantees."""
        self._init_static_metadata()
        while True:
            t0 = time.monotonic()
            try:
                st = self.client.state()
            except ArenaError as err:
                if err.code == "not_running":
                    break
                raise
            if st.finished or st.status != "running":
                break

            rationale_parts: list[str] = []
            try:
                snapshot = self._build_snapshot(st, t0)
                if (time.monotonic() - t0) < self.cfg.step_wall_budget_s * 0.85:
                    intent = self.brain.decide(snapshot)
                else:
                    intent = StrategyIntent(rationale="步时紧缩，维持现有仓位")

                safe_weights = self.sanitize_weights(intent.target_weights, snapshot)
                safe_weights, q_urgent, q_note = self._maybe_inject_rank_qualification(
                    safe_weights, snapshot
                )
                urgent = set(intent.urgent_instruments) | q_urgent
                exec_notes = self._execute_rebalance(snapshot, safe_weights, urgent)

                if intent.rationale:
                    rationale_parts.append(intent.rationale)
                if q_note:
                    rationale_parts.append(q_note)
                if exec_notes:
                    rationale_parts.append(" ".join(exec_notes[:6]))
            except ArenaError as err:
                if err.code == "not_running":
                    break
                rationale_parts.append(f"接口降级保护({err.code})")
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                rationale_parts.append(f"策略异常已隔离({type(exc).__name__})")

            rationale = "；".join(rationale_parts)[:240] or "风控守持"
            try:
                res = self.client.commit_step(st.step_index, rationale=rationale)
            except ArenaError as err:
                if err.code == "not_running":
                    break
                if err.code == "stale_step":
                    continue
                raise
            if res.get("finished") or res.get("liquidated"):
                break
