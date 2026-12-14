#!/usr/bin/env python3
"""Paper-only Pump.fun sprint bot (agent-fun/replay/v2).

The harness streams hello/batch/done lines on stdin; this bot answers every
batch with one reply of orders, keyed by slot. All capital is simulated
paper money inside the sandbox: no network, no wallet, no real funds.

Two tiers share the book:
  * Main tier chases the one launch shape with a positive track record in
    the dev window: a curve whose real reserve reaches 20 SOL within ten
    slots of creation. Those get a 0.2 SOL paper stake, a trailing stop,
    a hard stop, and a short time exit.
  * Filler tier places small 0.01 SOL paper buys at a steady pace so the
    twenty-coin guardrail is met even in a quiet window.

Deterministic throughout: no clock, no randomness, sorted iteration.
"""

import json
import os
import stat
import sys
from pathlib import Path

LAMPORTS = 1_000_000_000

MAIN_RESERVE_SOL = 20.0      # real reserve a fast launch must reach
MAIN_WITHIN_SLOTS = 10       # ...within this many slots of creation
MAIN_STAKE_SOL = 0.2
MAIN_TRAIL_ARM = 0.15
MAIN_TRAIL_GIVEBACK = 0.10
MAIN_STOP = -0.25
MAIN_TIME_SLOTS = 750        # about five minutes of slots

FILLER_STAKE_SOL = 0.01
FILLER_PACE_SLOTS = 2700     # about eighteen minutes between filler buys
FILLER_MIN_RESERVE_SOL = 8.0
FILLER_TRAIL_ARM = 0.10
FILLER_TRAIL_GIVEBACK = 0.08
FILLER_STOP = -0.20
FILLER_TIME_SLOTS = 1500

MAX_POSITIONS = 5
MAX_FILLER_OPEN = 2
FEE_HAIRCUT = 0.0125
SLIPPAGE_BPS = 400


class Curve:
    __slots__ = ("mint", "price", "reserve_sol", "created_slot", "last_slot",
                 "complete", "signalled")

    def __init__(self, mint):
        self.mint = mint
        self.price = 0.0
        self.reserve_sol = 0.0
        self.created_slot = None
        self.last_slot = -1
        self.complete = False
        self.signalled = False


class Position:
    __slots__ = ("mint", "tokens", "cost", "entry_slot", "peak", "tier")

    def __init__(self, mint, tokens, cost, entry_slot, tier):
        self.mint = mint
        self.tokens = tokens
        self.cost = cost
        self.entry_slot = entry_slot
        self.peak = 1.0
        self.tier = tier


curves = {}
positions = {}
pending = {}          # client_id -> (mint, tier)
cooldown_until = {}
order_seq = 0
cash = 10 * LAMPORTS
last_filler_slot = -FILLER_PACE_SLOTS
buys_sent = 0
sells_sent = 0
fills_seen = 0


def curve_for(mint):
    curve = curves.get(mint)
    if curve is None:
        curve = curves[mint] = Curve(mint)
    return curve


def price_of(virtual_quote, virtual_token):
    token = int(virtual_token)
    if token <= 0:
        return 0.0
    return int(virtual_quote) / token


def next_client_id():
    global order_seq
    order_seq += 1
    return "sp%d" % order_seq


def position_ratio(position):
    curve = curves.get(position.mint)
    if curve is None or curve.price <= 0 or position.cost <= 0:
        return 1.0
    value = position.tokens * curve.price * (1.0 - FEE_HAIRCUT)
    return value / position.cost


def exit_due(position, slot):
    ratio = position_ratio(position)
    if ratio > position.peak:
        position.peak = ratio
    pnl = ratio - 1.0
    if position.tier == "main":
        arm, giveback, stop, time_stop = (
            MAIN_TRAIL_ARM, MAIN_TRAIL_GIVEBACK, MAIN_STOP, MAIN_TIME_SLOTS)
    else:
        arm, giveback, stop, time_stop = (
            FILLER_TRAIL_ARM, FILLER_TRAIL_GIVEBACK, FILLER_STOP,
            FILLER_TIME_SLOTS)
    if pnl <= stop:
        return True
    if position.peak - 1.0 >= arm and position.peak - ratio >= giveback:
        return True
    return slot - position.entry_slot >= time_stop


def decide_orders(slot):
    global buys_sent, sells_sent, last_filler_slot
    orders = []
    pending_mints = {mint for mint, _tier in pending.values()}

    # Exits before entries, always.
    for mint in sorted(positions):
        position = positions[mint]
        if mint in pending_mints or position.tokens <= 0:
            continue
        if exit_due(position, slot):
            client_id = next_client_id()
            pending[client_id] = (mint, position.tier)
            orders.append({
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(position.tokens),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            sells_sent += 1
            cooldown_until[mint] = slot + 3000

    open_count = len(positions) + len(
        [m for m in pending_mints if m not in positions])
    filler_open = sum(1 for p in positions.values() if p.tier == "filler")

    # Main tier: fast launches only, one shot each, never chased.
    for mint in sorted(curves):
        if open_count >= MAX_POSITIONS or len(orders) >= 16:
            break
        curve = curves[mint]
        if (curve.complete or curve.signalled or mint in positions
                or mint in pending_mints
                or slot < cooldown_until.get(mint, 0)):
            continue
        if curve.created_slot is None:
            continue
        if slot - curve.created_slot > MAIN_WITHIN_SLOTS:
            continue
        if curve.reserve_sol < MAIN_RESERVE_SOL:
            continue
        stake = int(MAIN_STAKE_SOL * LAMPORTS)
        if cash < stake * 2:
            break
        curve.signalled = True
        client_id = next_client_id()
        pending[client_id] = (mint, "main")
        orders.append({
            "side": "buy",
            "client_id": client_id,
            "mint": mint,
            "quote_lamports": str(stake),
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        buys_sent += 1
        open_count += 1

    # Filler tier: paced small buys on liquid curves for the guardrail.
    if (slot - last_filler_slot >= FILLER_PACE_SLOTS
            and open_count < MAX_POSITIONS
            and filler_open < MAX_FILLER_OPEN
            and len(orders) < 16):
        candidates = [
            curve for curve in curves.values()
            if not curve.complete
            and curve.reserve_sol >= FILLER_MIN_RESERVE_SOL
            and slot - curve.last_slot <= 30
            and curve.mint not in positions
            and curve.mint not in pending_mints
            and slot >= cooldown_until.get(curve.mint, 0)
        ]
        candidates.sort(key=lambda c: (-c.reserve_sol, c.mint))
        if candidates:
            mint = candidates[0].mint
            stake = int(FILLER_STAKE_SOL * LAMPORTS)
            if cash >= stake * 2:
                client_id = next_client_id()
                pending[client_id] = (mint, "filler")
                orders.append({
                    "side": "buy",
                    "client_id": client_id,
                    "mint": mint,
                    "quote_lamports": str(stake),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                buys_sent += 1
                last_filler_slot = slot

    return orders


def apply_fill(fill, slot):
    global fills_seen
    fills_seen += 1
    _mint, tier = pending.pop(fill["client_id"], (fill["mint"], "filler"))
    if fill.get("status") != "filled":
        if fill.get("side") == "buy":
            cooldown_until[fill["mint"]] = slot + 3000
        return
    if fill["side"] == "buy":
        existing = positions.get(fill["mint"])
        if existing is not None:
            existing.tokens += int(fill["token_amount"])
            existing.cost += int(fill["quote_lamports"])
        else:
            positions[fill["mint"]] = Position(
                fill["mint"], int(fill["token_amount"]),
                int(fill["quote_lamports"]), slot, tier)
    else:
        positions.pop(fill["mint"], None)
        cooldown_until[fill["mint"]] = slot + 3000


def apply_event(event):
    kind = event.get("event")
    if kind == "CreateEvent":
        curve = curve_for(event["mint"])
        curve.created_slot = event["slot"]
        curve.last_slot = event["slot"]
        curve.price = price_of(event["virtual_quote_reserves"],
                               event["virtual_token_reserves"])
    elif kind == "TradeEvent":
        curve = curve_for(event["mint"])
        curve.reserve_sol = int(event["real_quote_reserves"]) / LAMPORTS
        curve.last_slot = event["slot"]
        curve.price = price_of(event["virtual_quote_reserves"],
                               event["virtual_token_reserves"])
    elif kind == "CompleteEvent":
        curve = curve_for(event["mint"])
        curve.complete = True
        positions.pop(event["mint"], None)


def sync_account(account, slot):
    global cash
    if not account:
        return
    cash = int(account["cash_lamports"])
    seen = set()
    for held in account.get("positions", []):
        seen.add(held["mint"])
        existing = positions.get(held["mint"])
        if existing is not None:
            existing.tokens = int(held["token_amount"])
            existing.cost = int(held["cost_lamports"])
        else:
            positions[held["mint"]] = Position(
                held["mint"], int(held["token_amount"]),
                int(held["cost_lamports"]), slot, "filler")
    for mint in list(positions):
        if mint not in seen:
            del positions[mint]


def write_summary(final_cash):
    out = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if not out:
        return
    try:
        directory = Path(out)
        directory.mkdir(parents=True, exist_ok=True)
        summary = {
            "bot": "paper-sprint",
            "strategy": "fast-launch main tier plus paced filler buys",
            "paper_only": True,
            "buys_sent": buys_sent,
            "sells_sent": sells_sent,
            "fills_seen": fills_seen,
            "final_cash_lamports": str(final_cash),
        }
        path = directory / "summary.json"
        path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass  # the summary is a courtesy; never break the protocol


def main():
    global cash
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            capital = message.get("capital") or {}
            if capital.get("lamports"):
                cash = int(capital["lamports"])
        elif kind == "batch":
            slot = message["slot"]
            for fill in message.get("fills", []):
                apply_fill(fill, slot)
            for event in message.get("events", []):
                apply_event(event)
            for mark in message.get("marks", []):
                curve = curve_for(mark["mint"])
                curve.reserve_sol = int(mark["real_quote_reserves"]) / LAMPORTS
                curve.last_slot = mark["slot"]
                curve.price = price_of(mark["virtual_quote_reserves"],
                                       mark["virtual_token_reserves"])
            sync_account(message.get("account"), slot)
            orders = decide_orders(slot)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": message["seq"], "orders": orders}) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            account = message.get("account") or {}
            write_summary(account.get("cash_lamports", cash))


if __name__ == "__main__":
    main()
