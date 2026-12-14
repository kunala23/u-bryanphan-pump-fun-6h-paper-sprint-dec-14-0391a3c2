"""Paper-only pump.fun replay bot (agent-fun/replay/v2), written from scratch.

Hello / batch / orders / slot protocol over stdin-stdout NDJSON.
No network, no clock, no randomness: the same batches always produce the
same orders. All money here is simulated paper capital inside the harness;
nothing in this file can move real funds.

Idea (revised after grading several versions on the dev window):
taker entries on bonding curves are structurally adverse here -- the
fill lands two slots after the spike that triggered it, fees are
~1.25% a side plus a fixed tx fee, and late momentum, create-sniping
and dip-buying all lost ~10% a trade on the dev window. The only
bucket with a positive mean forward return was curves reaching
20 SOL of real reserve within a few slots of creation. So the bot
concentrates its stake there (main tier, winners left to run behind
a trailing stop), and fills the 20-coin guardrail with minimum-stake
entries paced over the window. This is a variance-seeking tournament
entry, not a claim of positive expectancy.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters -------------------------------------------------------
MIN_REAL_LAMPORTS = 3 * LAMPORTS   # filler tier; main tier below
MIN_BUYERS = 2                          # early: breadth arrives after the move
MIN_BUY_SHARE = 0.55                    # buy SOL / (buy+sell SOL)
MIN_LIFT = 1.00                         # price vs launch price
MAX_LIFT = 99.0                         # refuse already-vertical curves
MAX_AGE_SLOTS = 1_500                   # filler age cap
RECENT_SLOTS = 750                      # ~5 min momentum window
MIN_RECENT_BUY_SHARE = 0.40
MIN_RECENT_BUY_LAMPORTS = 0

# --- sizing / exits ------------------------------------------------------
TARGET_STAKE = LAMPORTS // 100  # filler stake: exactly the 0.01 bar     # 0.15 SOL paper, cap usually binds
MIN_STAKE = LAMPORTS // 50              # 0.02 SOL; also clears 0.01 bar
TAKE_PROFIT = 9.0                       # no fixed cap: winners must run
TRAIL_ARM = 0.15                        # trailing starts after +15%
TRAIL_DROP = 0.10                       # sell 10% below the peak mark
STOP_LOSS = -0.25
MAX_HOLD_SLOTS = 750                    # ~5 min, then free the slot
SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 10_000              # an exit that fills beats a perfect price
COOLDOWN_SLOTS = 20_000                 # effectively never re-buy a coin
# Main tier, from dev-window feature analysis: curves that reach 20 SOL
# of real reserve within a few slots of creation were the only bucket
# with a positive mean forward return; slower arrivals were exit
# liquidity. They are rare (~8-9 per 6h), so a tiny-stake filler tier
# keeps the 20-coin guardrail reachable without risking much on it.
MAIN_MIN_REAL = 20 * LAMPORTS
MAIN_MAX_AGE_SLOTS = 10
MAIN_STAKE = LAMPORTS // 5
FILLER_PACE_SLOTS = 2_700               # ~1 filler entry per 18 min


class Curve:
    __slots__ = (
        "mint", "created_slot", "launch_price", "price", "real_quote",
        "buy_sol", "sell_sol", "buyers", "trades", "complete",
        "recent", "last_slot", "peak_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.launch_price = None
        self.price = None
        self.real_quote = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyers = set()
        self.trades = 0
        self.complete = False
        self.recent = deque()           # (slot, is_buy, lamports)
        self.last_slot = slot
        self.peak_price = None

    def mark(self, slot, virtual_quote, virtual_token, real_quote):
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            if self.launch_price is None:
                self.launch_price = self.price
            if self.peak_price is None or self.price > self.peak_price:
                self.peak_price = self.price
        self.real_quote = real_quote
        self.last_slot = slot

    def recent_flow(self, slot):
        while self.recent and self.recent[0][0] < slot - RECENT_SLOTS:
            self.recent.popleft()
        buys = sum(v for _, b, v in self.recent if b)
        sells = sum(v for _, b, v in self.recent if not b)
        return buys, sells


class Bot:
    def __init__(self):
        self.caps = {}
        self.tx_fee = 105_000
        self.curves = {}
        self.positions = {}             # mint -> {tokens, cost, since, peak}
        self.pending_buys = set()
        self.pending_sells = set()
        self.traded = {}                # mint -> slot of last exit
        self.seq_counter = 0
        self.entries = 0
        self.first_slot = None

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        self.caps = msg.get("caps", {})
        fees = msg.get("fees", {})
        self.tx_fee = int(fees.get("base_fee_lamports", 5_000)) + int(
            fees.get("priority_fee_lamports", 100_000))

    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint, slot)
            self.curves[mint] = c
        return c

    def apply_events(self, batch):
        slot = int(batch["slot"])
        for e in batch.get("events", []):
            mint = e["mint"]
            c = self.curve(mint, int(e.get("slot", slot)))
            kind = e.get("event")
            if kind == "CreateEvent":
                c.created_slot = int(e.get("slot", slot))
                c.mark(slot, int(e["virtual_quote_reserves"]),
                       int(e["virtual_token_reserves"]), 0)
            elif kind == "TradeEvent":
                c.mark(slot, int(e["virtual_quote_reserves"]),
                       int(e["virtual_token_reserves"]),
                       int(e["real_quote_reserves"]))
                amount = int(e["quote_amount"])
                is_buy = str(e.get("is_buy")).lower() == "true"
                c.trades += 1
                if is_buy:
                    c.buy_sol += amount
                    c.buyers.add(e.get("user", ""))
                else:
                    c.sell_sol += amount
                c.recent.append((slot, is_buy, amount))
            elif kind == "CompleteEvent":
                c.complete = True
        for m in batch.get("marks", []):
            c = self.curve(m["mint"], int(m.get("slot", slot)))
            c.mark(slot, int(m["virtual_quote_reserves"]),
                   int(m["virtual_token_reserves"]),
                   int(m["real_quote_reserves"]))

    def apply_fills(self, batch):
        slot = int(batch["slot"])
        for f in batch.get("fills", []):
            mint = f["mint"]
            if f["side"] == "buy":
                self.pending_buys.discard(mint)
                if f["status"] != "filled":
                    # A refused buy means the price ran away from us;
                    # chasing it next batch is how tops get bought.
                    self.traded[mint] = slot
            else:
                self.pending_sells.discard(mint)
                if f["status"] == "filled":
                    self.traded[mint] = slot
                    self.positions.pop(mint, None)

    def apply_account(self, batch):
        slot = int(batch["slot"])
        seen = {}
        for p in batch.get("account", {}).get("positions", []):
            mint = p["mint"]
            tokens = int(p["token_amount"])
            if tokens <= 0:
                continue
            old = self.positions.get(mint)
            seen[mint] = {
                "tokens": tokens,
                "cost": int(p["cost_lamports"]),
                "since": old["since"] if old else slot,
                "peak": old["peak"] if old else None,
            }
        self.positions = seen
        return int(batch.get("account", {}).get("cash_lamports", 0))

    # -- decisions --------------------------------------------------------
    def mark_value(self, mint, tokens):
        c = self.curves.get(mint)
        if c is None or c.price is None:
            return None
        return c.price * tokens

    def exit_orders(self, slot, budget):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in self.pending_sells:
                continue
            pos = self.positions[mint]
            c = self.curves.get(mint)
            if c is None or c.complete or c.price is None:
                continue
            value = c.price * pos["tokens"]
            if pos["peak"] is None or value > pos["peak"]:
                pos["peak"] = value
            gain = value / pos["cost"] - 1.0 if pos["cost"] > 0 else 0.0
            held = slot - pos["since"]
            reason = None
            if gain >= TAKE_PROFIT:
                reason = "tp"
            elif gain <= STOP_LOSS:
                reason = "sl"
            elif (pos["peak"] > pos["cost"] * (1 + TRAIL_ARM)
                    and value <= pos["peak"] * (1 - TRAIL_DROP)):
                reason = "trail"
            elif held >= MAX_HOLD_SLOTS:
                reason = "time"
            if reason:
                orders.append(self.order("sell", mint,
                                         token_amount=pos["tokens"]))
                self.pending_sells.add(mint)
        return orders

    def entry_score(self, c, slot):
        """Return a rank score, or None when the curve is refused."""
        if c.complete or c.price is None or c.launch_price is None:
            return None
        if c.real_quote < MIN_REAL_LAMPORTS:
            return None
        if slot - c.created_slot > MAX_AGE_SLOTS:
            return None
        if len(c.buyers) < MIN_BUYERS:
            return None
        total = c.buy_sol + c.sell_sol
        if total <= 0 or c.buy_sol / total < MIN_BUY_SHARE:
            return None
        lift = c.price / c.launch_price
        if lift < MIN_LIFT or lift > MAX_LIFT:
            return None
        buys, sells = c.recent_flow(slot)
        if buys < MIN_RECENT_BUY_LAMPORTS:
            return None
        if buys + sells > 0 and buys / (buys + sells) < MIN_RECENT_BUY_SHARE:
            return None
        # Main tier first, then first-come (not hottest-first: ranking
        # by fresh flow picks the coin that just spiked, whose fill two
        # slots later is already chasing the top).
        main = (c.real_quote >= MAIN_MIN_REAL
                and slot - c.created_slot <= MAIN_MAX_AGE_SLOTS)
        return (1 if main else 0, -c.created_slot)

    def entry_orders(self, slot, cash, budget, free_slots):
        if budget <= 0 or free_slots <= 0:
            return []
        cap_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        scored = []
        for mint, c in self.curves.items():
            if mint in self.positions or mint in self.pending_buys:
                continue
            if slot - self.traded.get(mint, -10**9) < COOLDOWN_SLOTS:
                continue
            score = self.entry_score(c, slot)
            if score is not None:
                scored.append(((-score[0], -score[1]), mint))
        scored.sort()
        orders = []
        elapsed = slot - (self.first_slot or slot)
        filler_budget = 2 + elapsed // FILLER_PACE_SLOTS
        for (neg_tier, _), mint in scored:
            if len(orders) >= budget or free_slots <= 0:
                break
            main = neg_tier == -1
            if not main and self.entries >= filler_budget:
                continue
            c = self.curves[mint]
            cap = c.real_quote * cap_bps // 10_000
            stake = min(MAIN_STAKE if main else TARGET_STAKE, cap)
            if stake < (MIN_STAKE if main else TARGET_STAKE):
                continue
            if cash < stake + self.tx_fee:
                continue
            orders.append(self.order("buy", mint, quote_lamports=stake))
            self.pending_buys.add(mint)
            self.entries += 1
            cash -= stake + self.tx_fee
            free_slots -= 1
        return orders

    def order(self, side, mint, quote_lamports=None, token_amount=None):
        self.seq_counter += 1
        o = {"side": side, "client_id": f"b{self.seq_counter}",
             "mint": mint,
             "max_slippage_bps": SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS}
        if side == "buy":
            o["quote_lamports"] = str(int(quote_lamports))
        else:
            o["token_amount"] = str(int(token_amount))
        return o

    def on_batch(self, batch):
        slot = int(batch["slot"])
        if self.first_slot is None:
            self.first_slot = slot
        self.apply_events(batch)
        self.apply_fills(batch)
        cash = self.apply_account(batch)
        max_orders = int(self.caps.get("max_orders_per_batch", 16))
        max_pos = int(self.caps.get("max_open_positions", 5))
        orders = self.exit_orders(slot, max_orders)
        committed = len(self.positions) + len(self.pending_buys)
        orders += self.entry_orders(
            slot, cash, max_orders - len(orders), max_pos - committed)
        return orders[:max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
