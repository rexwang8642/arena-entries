"""Historical smoke entry. Run practice.py locally without a model.

The offline competition decision is in paper.py.
"""

from __future__ import annotations

import os
from decimal import Decimal

from aa_sdk import ArenaClient, ArenaError
from examples.llm_quant_agent import request_decision, six_hour_return

USE_LLM = os.environ.get("AA_USE_LLM", "0") == "1"
MODEL = os.environ.get("AA_MODEL", "claude-code-api/claude-sonnet-5-5")
INSTRUMENTS = ("binance:BTCUSDT", "binance:ETHUSDT", "hyperliquid:SOL")


def run_strategy(client: ArenaClient) -> None:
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
        pos_map = {p.instrument_id: p for p in acct.positions}
        notes: list[str] = []

        if USE_LLM and st.step_index % 4 == 0:
            btc = client.klines("binance:BTCUSDT", interval="1h", limit=8)
            ret = six_hour_return(btc, st.clock_ms)
            reason = "六小时行情不完整，保持当前仓位"
            if ret is not None:
                ret *= 100
                prompt = (
                    f"Step {st.step_index}. Equity={acct.equity} USD, Leverage={acct.leverage}x, "
                    f"BTC 6h return={ret:+.2f}% (px={btc[-1].close}). "
                    "Use hold to keep BTC unchanged or flat to close BTC. "
                    'Reply ONLY JSON: {"action":"long"|"short"|"flat"|"hold",'
                    '"reason":"简短中文理由"}'
                )
                action, reason = request_decision(
                    client,
                    actions=("long", "short", "flat", "hold"),
                    model=MODEL,
                    messages=[
                        {"role": "system", "content": "You are a disciplined crypto quant PM."},
                        {"role": "user", "content": prompt},
                    ],
                    max_tokens=160,
                )
                cur = pos_map.get("binance:BTCUSDT")
                cur_qty = cur.qty if cur else Decimal("0")
                target_qty = Decimal("0")
                if action in ("long", "short"):
                    target_qty = (acct.equity * Decimal("0.9") / btc[-1].close).quantize(
                        Decimal("0.001")
                    )
                try:
                    if action == "long" and cur_qty <= 0 and target_qty > 0:
                        client.place_order(
                            step_index=st.step_index,
                            client_order_id=f"llm-l-{st.step_index}",
                            instrument_id="binance:BTCUSDT",
                            side="buy",
                            order_type="market",
                            qty=target_qty - cur_qty if cur_qty < 0 else target_qty,
                        )
                    elif action == "short" and cur_qty >= 0 and target_qty > 0:
                        client.place_order(
                            step_index=st.step_index,
                            client_order_id=f"llm-s-{st.step_index}",
                            instrument_id="binance:BTCUSDT",
                            side="sell",
                            order_type="market",
                            qty=target_qty + cur_qty if cur_qty > 0 else target_qty,
                        )
                    elif action == "flat" and cur_qty != 0:
                        client.place_order(
                            step_index=st.step_index,
                            client_order_id=f"llm-f-{st.step_index}",
                            instrument_id="binance:BTCUSDT",
                            side="sell" if cur_qty > 0 else "buy",
                            order_type="market",
                            qty=abs(cur_qty),
                            reduce_only=True,
                        )
                except ArenaError as err:
                    if err.code == "stale_step" or (err.status == 409 and err.code == "not_running"):
                        raise
                    reason = "下单受限，保持当前仓位"
            res = client.commit_step(st.step_index, rationale=reason)
            if res.get("finished") or res.get("liquidated"):
                break
            continue

        # Default rule-based multi-asset 6h momentum strategy (zero LLM cost).
        for inst_id in INSTRUMENTS:
            bars = client.klines(inst_id, interval="1h", limit=12)
            ret6 = six_hour_return(bars, st.clock_ms)
            if ret6 is None:
                continue
            px = bars[-1].close
            cur = pos_map.get(inst_id)
            cur_qty = cur.qty if cur else Decimal("0")
            lot = (
                Decimal("0.001") if "BTC" in inst_id
                else (Decimal("0.01") if "ETH" in inst_id else Decimal("0.1"))
            )
            target_qty = (acct.equity * Decimal("0.45") / px).quantize(lot)
            if target_qty <= 0:
                continue
            try:
                if ret6 > Decimal("0.004") and cur_qty <= 0:
                    qty = target_qty - cur_qty if cur_qty < 0 else target_qty
                    client.place_order(
                        step_index=st.step_index,
                        client_order_id=f"mom-b-{st.step_index}-{inst_id}",
                        instrument_id=inst_id,
                        side="buy",
                        order_type="market",
                        qty=qty,
                    )
                    notes.append(f"{inst_id} 6h +{ret6*100:.2f}% 做多")
                elif ret6 < Decimal("-0.004") and cur_qty >= 0:
                    qty = target_qty + cur_qty if cur_qty > 0 else target_qty
                    client.place_order(
                        step_index=st.step_index,
                        client_order_id=f"mom-s-{st.step_index}-{inst_id}",
                        instrument_id=inst_id,
                        side="sell",
                        order_type="market",
                        qty=qty,
                    )
                    notes.append(f"{inst_id} 6h {ret6*100:.2f}% 做空")
            except ArenaError as err:
                if err.code == "stale_step" or (err.status == 409 and err.code == "not_running"):
                    raise
                notes.append(f"{inst_id} 拒单({err.code})")

        rationale = "；".join(notes) if notes else "区间震荡，维持当前仓位观望"
        res = client.commit_step(st.step_index, rationale=rationale)
        if res.get("finished") or res.get("liquidated"):
            break


def main() -> None:
    run_strategy(ArenaClient())


if __name__ == "__main__":
    main()
