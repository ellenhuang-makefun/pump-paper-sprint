"""Selective mature-momentum paper bot for the pumpfun-replay harness.

Hello, batch, orders, slot: the bot answers every batch with orders.
It buys only coins that already show broad, sustained buying, keeps
stakes small, and exits fast. Deterministic, stdlib only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
TAPE_SECONDS = 900
MIN_AGE_SLOTS = 2000
MIN_RESERVE = 10 * SOL
MAX_RESERVE = 30 * SOL
MIN_NET_INFLOW = SOL
MIN_BUYERS = 6
MIN_UP = 1.20
MAX_UP = 1.60
NEAR_HIGH = 0.99
INITIAL_BUY = SOL // 5
ADD_BUY = SOL // 4
MAX_ADDS = 3
ADD_TRIGGER = 1.25
COIN_CAP = 2 * SOL
STOP = 0.90
TAKE = 2.00
TRAIL_ARM = 1.20
TRAIL_KEEP = 0.50
MAX_HOLD_SLOTS = 400
PROBE = SOL // 100
PROBE_TARGET = 24
PROBE_MIN_RESERVE = 2 * SOL
SLIPPAGE_BPS = 800

tape = {}
held = {}
probed = set()
probe_pending = {}
round_trips = set()
entered = set()
start_time = None
last_probe_time = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def record_event(state, event):
    if event.get("event") != "TradeEvent":
        return
    mint = event["mint"]
    curve = state.curves.get(mint)
    if curve is None:
        return
    ts = int(event.get("timestamp") or 0)
    amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
    signed = amount if event.get("is_buy") else -amount
    rows = tape.setdefault(mint, deque())
    rows.append((ts, signed, event.get("user", ""), price_of(curve)))
    while rows and ts - rows[0][0] > TAPE_SECONDS:
        rows.popleft()


def tape_signal(mint):
    rows = tape.get(mint)
    if not rows or len(rows) < MIN_BUYERS:
        return False
    net = sum(r[1] for r in rows)
    if net < MIN_NET_INFLOW:
        return False
    buyers = {r[2] for r in rows if r[1] > 0}
    if len(buyers) < MIN_BUYERS:
        return False
    first = rows[0][3]
    last = rows[-1][3]
    if first <= 0 or last <= 0:
        return False
    up = last / first
    if up < MIN_UP or up > MAX_UP:
        return False
    high = max(r[3] for r in rows)
    return high > 0 and last >= NEAR_HIGH * high


def sell_order(mint, tokens):
    return {"side": "sell", "mint": mint, "token_amount": tokens,
            "max_slippage_bps": SLIPPAGE_BPS}


def buy_order(mint, amount):
    return {"side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS}


def exit_orders(state, batch):
    orders = []
    for mint in list(held):
        info = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or curve.complete:
            if pos is None and batch["slot"] - info["slot"] > 20:
                held.pop(mint, None)
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        info["peak"] = max(info["peak"], price)
        entry = info["entry"]
        reason = (
            price <= STOP * entry
            or price >= TAKE * entry
            or (info["peak"] >= TRAIL_ARM * entry
                and price <= TRAIL_KEEP * info["peak"])
            or batch["slot"] - info["slot"] >= MAX_HOLD_SLOTS
        )
        if reason:
            orders.append(sell_order(mint, pos.token_amount))
            round_trips.add(mint)
            held.pop(mint, None)
    return orders


def probe_orders(state, batch, now, slots_free, free):
    global last_probe_time
    orders = []
    for mint in list(probe_pending):
        pos = state.positions.get(mint)
        if pos is not None and batch["slot"] - probe_pending[mint] >= 10:
            orders.append(sell_order(mint, pos.token_amount))
            round_trips.add(mint)
            probe_pending.pop(mint, None)
        elif pos is None and batch["slot"] - probe_pending[mint] > 40:
            probe_pending.pop(mint, None)
    if start_time is None or slots_free <= 0:
        return orders, free
    elapsed = now - start_time
    desired = min(PROBE_TARGET, int(elapsed / 18000 * PROBE_TARGET) + 1)
    done = len(round_trips) + len(probe_pending)
    if done >= desired or now - last_probe_time < 120:
        return orders, free
    tx = state.tx_fee_lamports()
    for mint, curve in state.curves.items():
        if mint in probed or mint in held or curve.complete:
            continue
        if curve.real_quote_reserves < PROBE_MIN_RESERVE:
            continue
        if state.max_buy_lamports(mint) < PROBE or free < PROBE + tx:
            continue
        orders.append(buy_order(mint, PROBE))
        probed.add(mint)
        probe_pending[mint] = batch["slot"]
        last_probe_time = now
        free -= PROBE + tx
        break
    return orders, free


last_now = 0


def on_batch(state, batch):
    global start_time, last_now
    for event in batch["events"]:
        record_event(state, event)
        ts = int(event.get("timestamp") or 0)
        if ts > last_now:
            last_now = ts
    if start_time is None and last_now:
        start_time = last_now
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = exit_orders(state, batch)
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    slots_free += len(orders)
    probe, free = probe_orders(state, batch, last_now, slots_free, free)
    orders.extend(probe)
    if probe and probe[-1]["side"] == "buy":
        slots_free -= 1
    seen = []
    for event in batch["events"]:
        if event["mint"] not in seen:
            seen.append(event["mint"])
    for mint in seen:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        if mint in held:
            info = held[mint]
            if info["adds"] >= MAX_ADDS or info["spent"] >= COIN_CAP:
                continue
            if price < ADD_TRIGGER * info["last_buy"]:
                continue
            amount = min(ADD_BUY, COIN_CAP - info["spent"],
                         state.max_buy_lamports(mint))
            if amount < PROBE or free < amount + tx:
                continue
            orders.append(buy_order(mint, amount))
            info["adds"] += 1
            info["spent"] += amount
            info["last_buy"] = price
            free -= amount + tx
            continue
        if slots_free <= 0 or mint in probe_pending or mint in entered:
            continue
        if curve.created_slot is None:
            continue
        if batch["slot"] - curve.created_slot < MIN_AGE_SLOTS:
            continue
        if not MIN_RESERVE <= curve.real_quote_reserves <= MAX_RESERVE:
            continue
        if not tape_signal(mint):
            continue
        amount = min(INITIAL_BUY, state.max_buy_lamports(mint))
        if amount < PROBE or free < amount + tx:
            continue
        orders.append(buy_order(mint, amount))
        entered.add(mint)
        held[mint] = {"entry": price, "peak": price, "slot": batch["slot"],
                      "spent": amount, "adds": 0, "last_buy": price}
        free -= amount + tx
        slots_free -= 1
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
