"""Free-replay final bot (Pump.fun 6h Free Paper Replay, latihan lokal).

Basis sprint-final; staged changes: v1 filler full take-profit, v2 filler
take-profit 1.25x, final filler MAX_ENTRY_MULTIPLE 1.65 -> 1.40
(anti latency-chase). Deterministic, stdlib only, no network/credentials.
"""
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MAX_ENTRY_AGE_SLOTS = 25
MIN_REAL_RESERVE = 25 * SOL // 10
MAX_REAL_RESERVE = 10 * SOL
MAX_ENTRY_MULTIPLE = 1.40
MAX_SELL_SHARE = 0.08
CORE_STAKE = 18 * SOL // 100
FILLER_STAKE = 2 * SOL // 100
MIN_STAKE = SOL // 100
STOP_RATIO = 0.82
TRAIL_ACTIVATE = 1.30
TRAIL_RATIO = 0.85
SOFT_TIME_STOP_SLOTS = 1500
MAX_HOLD_SLOTS = 9000
MAX_TOTAL_LOSS = 35 * SOL // 100

coins = {}
entered = set()
position_meta = {}
entry_kind = {}
closed_pnl = {}
loss_streak = 0
cooldown_until = -1


def curve_price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    return gross - gross * 125 // 10000


def remember_event(event):
    mint = event["mint"]
    coin = coins.setdefault(
        mint,
        {
            "created_slot": event["slot"],
            "creator": event.get("creator"),
            "initial_price": 0.0,
            "peak_price": 0.0,
            "trades": deque(),
        },
    )
    if event["event"] == "CreateEvent":
        coin["created_slot"] = event["slot"]
        coin["creator"] = event.get("creator")
        coin["initial_price"] = int(event["virtual_quote_reserves"]) / int(
            event["virtual_token_reserves"]
        )
    elif event["event"] == "TradeEvent":
        trade_price = int(event["virtual_quote_reserves"]) / int(
            event["virtual_token_reserves"]
        )
        coin["peak_price"] = max(coin["peak_price"], trade_price)
        coin["trades"].append(
            (
                event["slot"],
                bool(event["is_buy"]),
                int(event["quote_amount"]),
                event["user"],
                trade_price,
            )
        )
        cutoff = event["slot"] - 7500
        while coin["trades"] and coin["trades"][0][0] < cutoff:
            coin["trades"].popleft()


def record_fills(state, batch):
    global loss_streak, cooldown_until
    for fill in batch["fills"]:
        if fill["status"] != "filled":
            continue
        mint = fill["mint"]
        quote = int(fill["quote_lamports"])
        tx = int(fill["tx_fee_lamports"])
        if fill["side"] == "buy":
            meta = position_meta.setdefault(
                mint, {"entry_slot": fill["slot"], "cost": 0, "peak_value": 0, "sold": 0}
            )
            meta["cost"] += quote + tx
        else:
            meta = position_meta.get(mint)
            if meta is not None:
                meta["sold"] += quote - tx
            if mint not in state.positions and meta is not None:
                pnl = meta["sold"] - meta["cost"]
                closed_pnl[mint] = pnl
                if pnl < 0:
                    loss_streak += 1
                    if loss_streak >= 4:
                        cooldown_until = batch["slot"] + 375
                        loss_streak = 0
                else:
                    loss_streak = 0
                del position_meta[mint]


def equity_estimate(state):
    total = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        value = sell_value(state, mint, holding.token_amount)
        if curve is not None:
            value = min(value, curve.real_quote_reserves)
        total += value
    return total


def sellable_amount(state, mint, desired_tokens):
    """Cap a sell at what the real quote reserve can actually pay."""
    curve = state.curves.get(mint)
    if curve is None or desired_tokens <= 0:
        return 0
    gross = desired_tokens * curve.virtual_quote_reserves // (
        curve.virtual_token_reserves + desired_tokens
    )
    if gross <= curve.real_quote_reserves:
        return desired_tokens
    if curve.real_quote_reserves <= 2 * state.tx_fee_lamports():
        return 0
    target_gross = curve.real_quote_reserves * 9 // 10
    if target_gross >= curve.virtual_quote_reserves:
        return desired_tokens
    amount = target_gross * curve.virtual_token_reserves // (
        curve.virtual_quote_reserves - target_gross
    )
    return min(desired_tokens, amount)


def exit_orders(state, batch):
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint, holding in sorted(state.positions.items()):
        if mint in pending_mints:
            continue
        meta = position_meta.setdefault(
            mint,
            {
                "entry_slot": batch["slot"],
                "cost": holding.cost_lamports,
                "peak_value": 0,
                "sold": 0,
                "partial_done": False,
            },
        )
        remaining_value = sell_value(state, mint, holding.token_amount)
        if remaining_value <= state.tx_fee_lamports():
            continue
        value = remaining_value + meta["sold"]
        meta["peak_value"] = max(meta["peak_value"], value)
        age = batch["slot"] - meta["entry_slot"]

        if entry_kind.get(mint) == "filler" and value >= meta["cost"] * 1.25:
            amount = sellable_amount(state, mint, holding.token_amount)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": amount, "max_slippage_bps": 10000})
            continue
        if not meta.get("partial_done") and value >= meta["cost"] * 1.60:
            meta["partial_done"] = True
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": sellable_amount(state, mint, max(1, holding.token_amount // 2)),
                    "max_slippage_bps": 10000,
                }
            )
            continue

        if meta.get("partial_done"):
            should_exit = value <= meta["peak_value"] * 0.70 or age >= MAX_HOLD_SLOTS
        else:
            should_exit = (
                value <= meta["cost"] * STOP_RATIO
                or (age >= 300 and meta["peak_value"] < meta["cost"] * 1.08)
                or (
                    meta["peak_value"] >= meta["cost"] * TRAIL_ACTIVATE
                    and value <= meta["peak_value"] * TRAIL_RATIO
                )
                or (age >= SOFT_TIME_STOP_SLOTS and meta["peak_value"] < meta["cost"] * 1.20)
                or age >= MAX_HOLD_SLOTS
            )
        if should_exit:
            amount = sellable_amount(state, mint, holding.token_amount)
            if amount <= 0:
                continue
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": amount,
                    "max_slippage_bps": 10000,
                }
            )
    return orders


def window_stats(trades, slot, window):
    recent = [t for t in trades if t[0] > slot - window]
    buy_sol = sum(t[2] for t in recent if t[1])
    sell_sol = sum(t[2] for t in recent if not t[1])
    buyers = {t[3] for t in recent if t[1]}
    momentum = recent[-1][4] / recent[0][4] if recent and recent[0][4] > 0 else 1.0
    return buy_sol, sell_sol, buyers, momentum


def candidate(state, mint, slot):
    """Return (score, kind, target_stake) or None."""
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or mint in entered:
        return None
    if coin["initial_price"] <= 0 or coin["peak_price"] <= 0:
        return None
    age = slot - coin["created_slot"]
    price = curve_price(curve)
    trades = list(coin["trades"])
    if not trades:
        return None

    # Core: older coin, sustained and broad buyer flow, not in a deep drawdown
    # from its peak and not already vertical over the last 2250 slots.
    if age >= 7500 and 10 * SOL <= curve.real_quote_reserves <= 60 * SOL:
        buy_sol, sell_sol, buyers, momentum = window_stats(trades, slot, 2250)
        sell_share = sell_sol / (buy_sol + sell_sol) if buy_sol + sell_sol else 1.0
        drawdown = price / coin["peak_price"]
        if (
            len(buyers) >= 20
            and buy_sol > sell_sol
            and sell_share < 0.45
            and drawdown >= 0.70
            and 1.0 <= momentum <= 1.25
        ):
            score = 100.0 + min(len(buyers), 60) + (buy_sol - sell_sol) / SOL
            return score, "core", CORE_STAKE

    # Filler: small early trade, only for the distinct-mint guardrail.
    if age < 0 or age > MAX_ENTRY_AGE_SLOTS:
        return None
    if not MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE:
        return None
    multiple = price / coin["initial_price"]
    if multiple < 1.05 or multiple > MAX_ENTRY_MULTIPLE:
        return None
    buy_sol = sum(t[2] for t in trades if t[1])
    sell_sol = sum(t[2] for t in trades if not t[1])
    if buy_sol <= 0 or sell_sol / (buy_sol + sell_sol) > MAX_SELL_SHARE:
        return None
    creator = coin["creator"]
    if any(not t[1] and t[3] == creator for t in trades):
        return None
    buyers = {}
    for trade in trades:
        if trade[1]:
            buyers[trade[3]] = buyers.get(trade[3], 0) + trade[2]
    if len(buyers) < 2 and not (age == 0 and curve.real_quote_reserves >= 4 * SOL):
        return None
    top_buyer_share = max(buyers.values()) / buy_sol if buyers else 1.0
    score = min(len(buyers), 5) * 2.0
    score += 3.0 if age == 0 else max(0.0, 2.0 - age * 0.2)
    score += 2.0 if 3 * SOL <= curve.real_quote_reserves <= 8 * SOL else 0.5
    score += 2.0 if 1.10 <= multiple <= 1.60 else 0.0
    score += 1.5 if top_buyer_share < 0.80 else 0.0
    return score, "filler", FILLER_STAKE


def on_batch(state, batch):
    for event in batch["events"]:
        remember_event(event)
    record_fills(state, batch)

    orders = exit_orders(state, batch)
    if batch["slot"] <= cooldown_until:
        return orders
    capital = int(state.hello["capital"]["lamports"])
    if equity_estimate(state) <= capital - MAX_TOTAL_LOSS:
        return orders

    caps = state.hello["caps"]
    slots = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    candidates = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint in seen:
            continue
        seen.add(mint)
        found = candidate(state, mint, batch["slot"])
        if found is not None:
            score, kind, stake = found
            candidates.append((score, mint, kind, stake))
    candidates.sort(reverse=True)

    committed = state.committed_position_count()
    guardrail_progress = len(closed_pnl) + committed
    for _, mint, kind, stake in candidates:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if kind == "filler" and (guardrail_progress >= 22 or committed >= 3):
            continue
        amount = min(stake, state.max_buy_lamports(mint) * 95 // 100)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": 700}
        )
        entered.add(mint)
        entry_kind[mint] = kind
        free -= amount + tx
        slots -= 1
        committed += 1
        guardrail_progress += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
