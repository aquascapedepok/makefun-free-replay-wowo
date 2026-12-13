"""Wowo free-replay bot: core/filler hybrid for the Pump.fun 6h replay.

Deterministic, stdlib only. Filler entries take profit at 1.25x and never
chase past a 1.40x entry multiple; core entries need broad buyer flow on
an older coin. A total-loss kill switch caps downside.
"""
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
FILLER_MAX_AGE = 25
FILLER_MIN_RESERVE = 25 * LAMPORTS // 10
FILLER_MAX_RESERVE = 10 * LAMPORTS
FILLER_MAX_MULTIPLE = 1.40
FILLER_MAX_SELL_SHARE = 0.08
CORE_SIZE = 18 * LAMPORTS // 100
FILLER_SIZE = 2 * LAMPORTS // 100
MIN_SIZE = LAMPORTS // 100
STOP_FRACTION = 0.82
TRAIL_ARM = 1.30
TRAIL_KEEP = 0.85
SOFT_STOP_AGE = 1500
HARD_STOP_AGE = 9000
LOSS_CAP = 35 * LAMPORTS // 100

tracked = {}
ever_entered = set()
open_meta = {}
kind_of = {}
realised = {}
streak = 0
pause_until = -1


def spot(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def exit_value(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0:
        return 0
    gross = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
    return gross - gross * 125 // 10000


def note_event(event):
    mint = event["mint"]
    coin = tracked.setdefault(
        mint,
        {"born": event["slot"], "creator": event.get("creator"),
         "open_price": 0.0, "high": 0.0, "tape": deque()},
    )
    if event["event"] == "CreateEvent":
        coin["born"] = event["slot"]
        coin["creator"] = event.get("creator")
        coin["open_price"] = int(event["virtual_quote_reserves"]) / int(
            event["virtual_token_reserves"])
    elif event["event"] == "TradeEvent":
        price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
        coin["high"] = max(coin["high"], price)
        coin["tape"].append((event["slot"], bool(event["is_buy"]),
                             int(event["quote_amount"]), event["user"], price))
        horizon = event["slot"] - 7500
        while coin["tape"] and coin["tape"][0][0] < horizon:
            coin["tape"].popleft()


def note_fills(state, batch):
    global streak, pause_until
    for fill in batch["fills"]:
        if fill["status"] != "filled":
            continue
        mint = fill["mint"]
        quote = int(fill["quote_lamports"])
        fee = int(fill["tx_fee_lamports"])
        if fill["side"] == "buy":
            meta = open_meta.setdefault(
                mint, {"since": fill["slot"], "spent": 0, "peak": 0, "got": 0})
            meta["spent"] += quote + fee
        else:
            meta = open_meta.get(mint)
            if meta is not None:
                meta["got"] += quote - fee
            if mint not in state.positions and meta is not None:
                pnl = meta["got"] - meta["spent"]
                realised[mint] = pnl
                if pnl < 0:
                    streak += 1
                    if streak >= 4:
                        pause_until = batch["slot"] + 375
                        streak = 0
                else:
                    streak = 0
                del open_meta[mint]


def equity(state):
    total = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        value = exit_value(state, mint, holding.token_amount)
        if curve is not None:
            value = min(value, curve.real_quote_reserves)
        total += value
    return total


def payable_tokens(state, mint, wanted):
    """Never ask the curve to pay out more than its real reserve holds."""
    curve = state.curves.get(mint)
    if curve is None or wanted <= 0:
        return 0
    gross = wanted * curve.virtual_quote_reserves // (
        curve.virtual_token_reserves + wanted)
    if gross <= curve.real_quote_reserves:
        return wanted
    if curve.real_quote_reserves <= 2 * state.tx_fee_lamports():
        return 0
    target = curve.real_quote_reserves * 9 // 10
    if target >= curve.virtual_quote_reserves:
        return wanted
    amount = target * curve.virtual_token_reserves // (
        curve.virtual_quote_reserves - target)
    return min(wanted, amount)


def sell_order(mint, tokens):
    return {"side": "sell", "mint": mint, "token_amount": tokens,
            "max_slippage_bps": 10000}


def exits(state, batch):
    orders = []
    busy = {p.order["mint"] for p in state.pending.values()}
    for mint, holding in sorted(state.positions.items()):
        if mint in busy:
            continue
        meta = open_meta.setdefault(
            mint, {"since": batch["slot"], "spent": holding.cost_lamports,
                   "peak": 0, "got": 0, "trimmed": False})
        left = exit_value(state, mint, holding.token_amount)
        if left <= state.tx_fee_lamports():
            continue
        worth = left + meta["got"]
        meta["peak"] = max(meta["peak"], worth)
        held = batch["slot"] - meta["since"]

        if kind_of.get(mint) == "filler" and worth >= meta["spent"] * 1.25:
            tokens = payable_tokens(state, mint, holding.token_amount)
            if tokens > 0:
                orders.append(sell_order(mint, tokens))
            continue
        if not meta.get("trimmed") and worth >= meta["spent"] * 1.60:
            tokens = payable_tokens(state, mint, max(1, holding.token_amount // 2))
            if tokens > 0:
                meta["trimmed"] = True
                orders.append(sell_order(mint, tokens))
            continue

        if meta.get("trimmed"):
            bail = worth <= meta["peak"] * 0.70 or held >= HARD_STOP_AGE
        else:
            bail = (
                worth <= meta["spent"] * STOP_FRACTION
                or (held >= 300 and meta["peak"] < meta["spent"] * 1.08)
                or (meta["peak"] >= meta["spent"] * TRAIL_ARM
                    and worth <= meta["peak"] * TRAIL_KEEP)
                or (held >= SOFT_STOP_AGE and meta["peak"] < meta["spent"] * 1.20)
                or held >= HARD_STOP_AGE
            )
        if bail:
            tokens = payable_tokens(state, mint, holding.token_amount)
            if tokens > 0:
                orders.append(sell_order(mint, tokens))
    return orders


def flow(tape, slot, span):
    recent = [t for t in tape if t[0] > slot - span]
    bought = sum(t[2] for t in recent if t[1])
    sold = sum(t[2] for t in recent if not t[1])
    buyers = {t[3] for t in recent if t[1]}
    drift = recent[-1][4] / recent[0][4] if recent and recent[0][4] > 0 else 1.0
    return bought, sold, buyers, drift


def assess(state, mint, slot):
    """(score, kind, size) for a possible entry, else None."""
    coin = tracked.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or mint in ever_entered:
        return None
    if coin["open_price"] <= 0 or coin["high"] <= 0:
        return None
    age = slot - coin["born"]
    price = spot(curve)
    tape = list(coin["tape"])
    if not tape:
        return None

    if age >= 7500 and 10 * LAMPORTS <= curve.real_quote_reserves <= 60 * LAMPORTS:
        bought, sold, buyers, drift = flow(tape, slot, 2250)
        sell_share = sold / (bought + sold) if bought + sold else 1.0
        if (len(buyers) >= 20 and bought > sold and sell_share < 0.45
                and price / coin["high"] >= 0.70 and 1.0 <= drift <= 1.25):
            return 100.0 + min(len(buyers), 60) + (bought - sold) / LAMPORTS, "core", CORE_SIZE

    if age < 0 or age > FILLER_MAX_AGE:
        return None
    if not FILLER_MIN_RESERVE <= curve.real_quote_reserves <= FILLER_MAX_RESERVE:
        return None
    multiple = price / coin["open_price"]
    if multiple < 1.05 or multiple > FILLER_MAX_MULTIPLE:
        return None
    bought = sum(t[2] for t in tape if t[1])
    sold = sum(t[2] for t in tape if not t[1])
    if bought <= 0 or sold / (bought + sold) > FILLER_MAX_SELL_SHARE:
        return None
    if any(not t[1] and t[3] == coin["creator"] for t in tape):
        return None
    buyers = {}
    for trade in tape:
        if trade[1]:
            buyers[trade[3]] = buyers.get(trade[3], 0) + trade[2]
    if len(buyers) < 2 and not (age == 0 and curve.real_quote_reserves >= 4 * LAMPORTS):
        return None
    top_share = max(buyers.values()) / bought if buyers else 1.0
    score = min(len(buyers), 5) * 2.0
    score += 3.0 if age == 0 else max(0.0, 2.0 - age * 0.2)
    score += 2.0 if 3 * LAMPORTS <= curve.real_quote_reserves <= 8 * LAMPORTS else 0.5
    score += 2.0 if 1.10 <= multiple <= 1.60 else 0.0
    score += 1.5 if top_share < 0.80 else 0.0
    return score, "filler", FILLER_SIZE


def on_batch(state, batch):
    for event in batch["events"]:
        note_event(event)
    note_fills(state, batch)

    orders = exits(state, batch)
    if batch["slot"] <= pause_until:
        return orders
    capital = int(state.hello["capital"]["lamports"])
    if equity(state) <= capital - LOSS_CAP:
        return orders

    caps = state.hello["caps"]
    room = caps["max_open_positions"] - state.committed_position_count()
    cash = state.free_cash_lamports()
    fee = state.tx_fee_lamports()
    ranked = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint in seen:
            continue
        seen.add(mint)
        found = assess(state, mint, batch["slot"])
        if found is not None:
            ranked.append((found[0], mint, found[1], found[2]))
    ranked.sort(reverse=True)

    committed = state.committed_position_count()
    progress = len(realised) + committed
    for _, mint, kind, size in ranked:
        if room <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if kind == "filler" and (progress >= 22 or committed >= 3):
            continue
        amount = min(size, state.max_buy_lamports(mint) * 95 // 100)
        if amount < MIN_SIZE or cash < amount + fee:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 700})
        ever_entered.add(mint)
        kind_of[mint] = kind
        cash -= amount + fee
        room -= 1
        committed += 1
        progress += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
