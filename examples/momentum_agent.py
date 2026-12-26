"""Rule-based multi-asset momentum baseline agent for Agent Arena (AA)."""

from __future__ import annotations

from decimal import Decimal

from aa_sdk import ArenaClient, ArenaError

if __package__:
    from .llm_quant_agent import target_quantity
else:
    from llm_quant_agent import target_quantity


def run_agent(client: ArenaClient) -> None:
    while True:
        try:
            return _run_until_stale(client)
        except ArenaError as err:
            if err.status == 409 and err.code == "not_running":
                return
            if err.status != 409 or err.code != "stale_step":
                raise
            # Discard the expired decision and read fresh state before acting again.


def _run_until_stale(client: ArenaClient) -> None:
    while True:
        st = client.state()
        if st.finished or st.status != "running":
            break

        acct = client.account()
        market = {i.id: i for i in client.instruments()}
        pos_by_inst = {p.instrument_id: p for p in acct.positions}
        notes: list[str] = []

        for inst_id in ("binance:BTCUSDT", "binance:ETHUSDT", "hyperliquid:SOL"):
            bars = client.klines(inst_id, interval="1h", limit=24)
            if len(bars) < 12:
                continue
            last_px = bars[-1].close
            fast_ma = sum((b.close for b in bars[-4:]), Decimal("0")) / Decimal("4")
            slow_ma = sum((b.close for b in bars[-12:]), Decimal("0")) / Decimal("12")

            pos = pos_by_inst.get(inst_id)
            cur_qty = pos.qty if pos else Decimal("0")
            # Target ~0.6x equity per active leg (total <= 1.8x, well within 5x cap).
            target_notional = acct.equity * Decimal("0.60")
            target_qty = target_quantity(market.get(inst_id), last_px, target_notional)
            if target_qty <= 0:
                continue

            if fast_ma > slow_ma * Decimal("1.0015") and cur_qty <= 0:
                qty_to_buy = target_qty - cur_qty if cur_qty < 0 else target_qty
                try:
                    client.place_order(
                        step_index=st.step_index,
                        client_order_id=f"mom-b-{st.step_index}-{inst_id}",
                        instrument_id=inst_id,
                        side="buy",
                        order_type="market",
                        qty=qty_to_buy,
                    )
                    notes.append(f"{inst_id}: 上穿做多 (fast={fast_ma:.1f} > slow={slow_ma:.1f})")
                except ArenaError as err:
                    if err.code == "stale_step" or (
                        err.status == 409 and err.code == "not_running"
                    ):
                        raise
                    notes.append(f"{inst_id}: 买单跳过({err.code})")
            elif fast_ma < slow_ma * Decimal("0.9985") and cur_qty >= 0:
                qty_to_sell = target_qty + cur_qty if cur_qty > 0 else target_qty
                try:
                    client.place_order(
                        step_index=st.step_index,
                        client_order_id=f"mom-s-{st.step_index}-{inst_id}",
                        instrument_id=inst_id,
                        side="sell",
                        order_type="market",
                        qty=qty_to_sell,
                    )
                    notes.append(f"{inst_id}: 下穿反手空 (fast={fast_ma:.1f} < slow={slow_ma:.1f})")
                except ArenaError as err:
                    if err.code == "stale_step" or (
                        err.status == 409 and err.code == "not_running"
                    ):
                        raise
                    notes.append(f"{inst_id}: 卖单跳过({err.code})")

        rationale = "；".join(notes) if notes else "趋势未变，维持当前多空仓位观察"
        res = client.commit_step(st.step_index, rationale=rationale)
        if res.get("finished") or res.get("liquidated"):
            break


def main() -> None:
    run_agent(ArenaClient())


if __name__ == "__main__":
    main()
