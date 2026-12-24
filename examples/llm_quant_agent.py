"""LLM-assisted quant trading starter agent for Agent Arena (AA)."""

from __future__ import annotations

import json
import os
from decimal import Decimal, localcontext

from aa_sdk import ArenaClient, ArenaError, Instrument, Kline

DEFAULT_MODEL = os.environ.get("AA_MODEL", "claude-code-api/claude-sonnet-5-5")


def target_quantity(inst: Instrument | None, price: Decimal, budget: Decimal) -> Decimal:
    """Buy whole lots within budget, including non-power-of-ten contract steps."""
    if inst is None or not price.is_finite() or price <= 0 or budget <= 0:
        return Decimal(0)
    lot = inst.lot_size
    if not lot.is_finite() or lot <= 0 or not inst.min_notional.is_finite():
        return Decimal(0)
    with localcontext() as ctx:
        # The simulator accepts prices and quantities up to 32 characters each.
        ctx.prec = 80
        qty = (budget // (price * lot)) * lot
        return qty if qty * price >= inst.min_notional else Decimal(0)


def six_hour_return(bars: list[Kline], clock_ms: int) -> Decimal | None:
    """Fractional return over six complete hours ending at the latest hourly close."""
    hour_ms = 3_600_000
    window = bars[-7:]
    if len(window) != 7 or not 0 <= clock_ms - window[-1].close_ms < hour_ms:
        return None
    for offset, bar in enumerate(window):
        if bar.close_ms != window[0].close_ms + offset * hour_ms:
            return None
        if not bar.close.is_finite() or bar.close <= 0:
            return None
    return (window[-1].close - window[0].close) / window[0].close


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # A repeated action must not silently override a hold or another direction.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate decision fields")
    return fields


def request_decision(
    client: ArenaClient,
    *,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    actions: tuple[str, ...],
) -> tuple[str, str]:
    """Keep upstream errors out of public rationales and never trade on failed calls."""
    try:
        resp = client.chat_completion(model=model, messages=messages, max_tokens=max_tokens)
        return model_decision(resp, actions)
    except ArenaError as err:
        if err.code == "stale_step" or (err.status == 409 and err.code == "not_running"):
            raise
        return "hold", "模型调用受限，保持当前仓位"
    except Exception:
        return "hold", "模型调用或响应解析失败，保持当前仓位"


def model_decision(resp: dict, actions: tuple[str, ...]) -> tuple[str, str]:
    hold = ("hold", "模型未返回有效指令，保持当前仓位")
    choices = resp.get("choices")
    if resp.get("error") or not isinstance(choices, list) or len(choices) != 1:
        return hold
    choice = choices[0]
    message = choice.get("message")
    if choice.get("error") or choice.get("finish_reason", "stop") != "stop":
        return hold
    if not isinstance(message, dict) or message.get("error"):
        return hold
    if message.get("role", "assistant") != "assistant" or message.get("refusal"):
        return hold
    content = message.get("content")
    if message.get("tool_calls") or message.get("function_call") or not isinstance(content, str):
        return hold
    parsed = json.loads(content, object_pairs_hook=_unique_fields)
    if not isinstance(parsed, dict) or parsed.keys() - {"action", "reason"}:
        return hold
    action = parsed.get("action")
    reason = parsed.get("reason", "")
    if not isinstance(reason, str) or action not in actions:
        return hold
    return action, reason or f"模型指令 {action}"


def run_agent(client: ArenaClient, model: str = DEFAULT_MODEL, decision_every: int = 4) -> None:
    while True:
        try:
            return _run_until_stale(client, model, decision_every)
        except ArenaError as err:
            if err.status == 409 and err.code == "not_running":
                return
            if err.status != 409 or err.code != "stale_step":
                raise
            # Discard the expired decision and read fresh state before acting again.


def _run_until_stale(client: ArenaClient, model: str, decision_every: int) -> None:
    while True:
        st = client.state()
        if st.finished or st.status != "running":
            break

        # Query LLM every N hours (or on step 0) to conserve subsidy quota cleanly.
        if st.step_index % decision_every != 0:
            res = client.commit_step(
                st.step_index, rationale="持有当前组合，等待下一轮 AI 宏观复盘"
            )
            if res.get("finished") or res.get("liquidated"):
                break
            continue

        acct = client.account()
        pos_map = {p.instrument_id: p for p in acct.positions}
        btc_bars = client.klines("binance:BTCUSDT", interval="1h", limit=12)
        eth_bars = client.klines("binance:ETHUSDT", interval="1h", limit=12)
        btc_ret = six_hour_return(btc_bars, st.clock_ms)
        eth_ret = six_hour_return(eth_bars, st.clock_ms)
        if btc_ret is None or eth_ret is None:
            res = client.commit_step(st.step_index, rationale="六小时行情不完整，保持当前仓位")
            if res.get("finished") or res.get("liquidated"):
                break
            continue

        btc_ret *= 100
        eth_ret *= 100
        fg = client.indicator_values("fear_greed", limit=3)
        fg_val = str(fg[-1].value) if fg else "N/A"

        prompt = (
            f"Step {st.step_index}. Equity={acct.equity} USD, Leverage={acct.leverage}x.\n"
            f"BTC 6h return={btc_ret:.2f}% (px={btc_bars[-1].close}), "
            f"ETH 6h return={eth_ret:.2f}% (px={eth_bars[-1].close}), FearGreed={fg_val}.\n"
            'Respond ONLY with JSON: {"action":"long_btc"|"short_btc"|"flat",'
            '"reason":"short Chinese summary"}'
        )

        sys_prompt = "You are a disciplined crypto quant portfolio manager."
        action, reason = request_decision(
            client,
            model=model,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ],
            max_tokens=180,
            actions=("long_btc", "short_btc", "flat", "hold"),
        )

        cur = pos_map.get("binance:BTCUSDT")
        cur_qty = cur.qty if cur else Decimal("0")
        target_qty = Decimal("0")
        if action in ("long_btc", "short_btc"):
            btc = next((i for i in client.instruments() if i.id == "binance:BTCUSDT"), None)
            target_qty = target_quantity(btc, btc_bars[-1].close, acct.equity * Decimal("1.2"))

        try:
            if action == "long_btc" and cur_qty <= 0 and target_qty > 0:
                client.place_order(
                    step_index=st.step_index,
                    client_order_id=f"llm-l-{st.step_index}",
                    instrument_id="binance:BTCUSDT",
                    side="buy",
                    order_type="market",
                    qty=target_qty - cur_qty if cur_qty < 0 else target_qty,
                )
            elif action == "short_btc" and cur_qty >= 0 and target_qty > 0:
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
            reason = f"{reason} (下单受限: {err.code})"

        res = client.commit_step(st.step_index, rationale=reason)
        if res.get("finished") or res.get("liquidated"):
            break


def main() -> None:
    run_agent(ArenaClient())


if __name__ == "__main__":
    main()
