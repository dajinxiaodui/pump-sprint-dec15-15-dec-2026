"""Coil-break momentum bot for the pump.fun 6h paper replay.

Idea: fresh pump.fun coins that matter usually do three things -- a first
vertical leg, a sideways coil while early holders churn, then a second leg
when fresh buyers break the coil high. Chasing leg one is paying the
creator's exit; buying the dip of a dying coin is catching the rug. This
bot only trades the middle pattern: a seasoned, still-liquid coin that has
traded in a tight range for several minutes and then breaks above that
range on expanding, broad-based buy volume. The break, not the hope, is
the entry signal.

Risk shape: one entry per mint, stake capped by the harness size cap, a
hard stop below the coil, a staged take-profit (bank half, trail the
rest), a time exit if the break goes nowhere, and a guardrail-pace
fallback: if the 20-coin / 0.01 SOL round-trip minimum is falling
behind schedule, filters relax in steps and stakes shrink so the bot
still qualifies. An equity kill-switch stops new entries once the
guardrail is safe and equity has bled.

Protocol: agent-fun/replay/v2 via vendor/makefun_bot.py (the kit SDK).
Deterministic: no clock, no environment, no randomness; candidate ties
break on the mint string. Standard library only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- coil / breakout filters (strict mode) ---------------------------------
MIN_AGE_SLOTS = 450            # ~3 min old: past the sniper scrum
MAX_AGE_SLOTS = 10_800         # ~72 min: older coils rarely break cleanly
MIN_REAL_SOL = 10.0            # liquid enough that the size cap is usable
MAX_REAL_SOL = 72.0            # near completion the curve dynamics change
COIL_SLOTS = 750               # ~5 min sideways base before the break
MAX_COIL_RANGE = 0.20          # coil high/low within 20%
MIN_COIL_TRADES = 25           # a real base, not three prints and silence
BREAK_MIN = 1.035              # price at least 3.5% above the coil high ...
BREAK_MAX = 1.22               # ... but not already 22% gone (no chasing)
SURGE_SLOTS = 90               # breakout volume window (~36 s)
MIN_BUY_SHARE = 0.66           # buyers dominate the break
MIN_SURGE_BUYERS = 6           # broad-based, not one wallet painting
MIN_SURGE_SOL = 1.2            # real money behind the break
MAX_BIGGEST_SHARE = 0.45       # no single print is the whole break
SURGE_VS_COIL = 2.2            # surge buy rate vs coil buy rate

# --- sizing / portfolio ------------------------------------------------------
BASE_STAKE = int(0.40 * SOL)
MIN_STAKE = int(0.05 * SOL)    # comfortably over the 0.01 SOL guardrail
FILLER_STAKE = int(0.06 * SOL)
MAX_CONCURRENT = 4             # harness cap is 5; keep one slot of headroom
BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 2000       # exits matter more than the last percent

# --- exits -------------------------------------------------------------------
STOP_FRAC = 0.84               # -16% from entry: the break failed
TP1_FRAC = 1.45                # +45%: bank half
TRAIL_FRAC = 0.86              # then trail the peak by 14%
MAX_HOLD_SLOTS = 2_700         # ~18 min: a break that stalls is done
STALL_SLOTS = 900              # ~6 min without +8% progress: leave early
STALL_PROGRESS = 1.08

# --- guardrail pacing ----------------------------------------------------------
# 6h window is ~54,000 slots; want 20 round trips banked well before the end.
WINDOW_SLOTS = 54_000
TARGET_MINTS = 24              # aim past the 20 minimum for safety
EQUITY_FLOOR = int(6.5 * SOL)  # kill-switch once guardrail is safe


class Tape:
    """Per-mint rolling trade history: (slot, price, buy_sol, sell_sol, user)."""

    __slots__ = ("trades", "created", "peak_price")

    def __init__(self, created):
        self.trades = deque()
        self.created = created
        self.peak_price = 0.0


tapes = {}          # mint -> Tape
traded = set()      # mints ever bought (one entry per mint)
open_info = {}      # mint -> dict(entry_price, entry_slot, peak, banked)
first_slot = None
bought_count = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def record(state, batch):
    """Fold this batch's trade events into the per-mint tapes."""
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e["slot"])
            continue
        if e["event"] != "TradeEvent":
            continue
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(None)
        vt = int(e["virtual_token_reserves"])
        vq = int(e["virtual_quote_reserves"])
        if vt <= 0:
            continue
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
        if e.get("is_buy"):
            tape.trades.append((e["slot"], vq / vt, amount, 0.0, e.get("user", "")))
        else:
            tape.trades.append((e["slot"], vq / vt, 0.0, amount, e.get("user", "")))
        # Keep only what the coil+surge windows can still read.
        cutoff = slot - COIL_SLOTS - SURGE_SLOTS - 60
        while tape.trades and tape.trades[0][0] < cutoff:
            tape.trades.popleft()


def window_stats(tape, lo, hi):
    """(n, high, low, buy_sol, sell_sol, buyers, biggest_buy) over [lo, hi)."""
    n = 0
    high = 0.0
    low = float("inf")
    buy = sell = biggest = 0.0
    buyers = set()
    for slot, price, b, s, user in tape.trades:
        if slot < lo or slot >= hi:
            continue
        n += 1
        if price > high:
            high = price
        if price < low:
            low = price
        buy += b
        sell += s
        if b > biggest:
            biggest = b
        if b > 0:
            buyers.add(user)
    return n, high, low, buy, sell, buyers, biggest


def pace_tier(slot):
    """0 = strict, 1/2 = relaxed, 3 = filler mode, by guardrail pace.

    Expected distinct mints by now grows linearly to TARGET_MINTS at 75%
    of the window; falling behind relaxes the filters in steps.
    """
    if first_slot is None:
        return 0
    elapsed = max(0, slot - first_slot)
    expected = TARGET_MINTS * min(1.0, elapsed / (0.75 * WINDOW_SLOTS))
    behind = expected - bought_count
    if behind >= 7:
        return 3
    if behind >= 4:
        return 2
    if behind >= 2:
        return 1
    return 0


def coil_break_score(state, mint, curve, slot, tier):
    """Score a mint as a coil-break candidate; None if it does not qualify.

    Higher is better: a tighter coil, a cleaner break and broader surge
    volume all raise the score, so when slots are scarce the best break
    wins the capital.
    """
    tape = tapes.get(mint)
    if tape is None or curve.complete or mint in traded:
        return None
    created = tape.created if tape.created is not None else curve.created_slot
    if created is None:
        return None
    age = slot - created
    min_age = MIN_AGE_SLOTS // (1 + tier)
    if age < min_age or age > MAX_AGE_SLOTS:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL / (1 + 0.5 * tier) or real_sol > MAX_REAL_SOL:
        return None
    price = price_of(curve)
    if price <= 0:
        return None

    coil_lo = slot - SURGE_SLOTS - COIL_SLOTS
    coil_hi = slot - SURGE_SLOTS
    n, high, low, coil_buy, _cs, _cb, _cg = window_stats(tape, coil_lo, coil_hi)
    if tier < 3:
        if n < MIN_COIL_TRADES // (1 + tier) or high <= 0 or low == float("inf"):
            return None
        coil_range = high / low - 1.0
        if coil_range > MAX_COIL_RANGE * (1 + 0.6 * tier):
            return None
        if price < high * (BREAK_MIN - 0.012 * tier) or price > high * BREAK_MAX:
            return None
    else:
        # Filler mode: any liquid coin drifting up off a recent base.
        if n < 8 or high <= 0:
            return None
        coil_range = high / low - 1.0 if low != float("inf") else 1.0
        if price < high * 0.98 or price > high * 1.35:
            return None

    sn, _sh, _sl, sbuy, ssell, buyers, biggest = window_stats(
        tape, slot - SURGE_SLOTS, slot + 1
    )
    total = sbuy + ssell
    if total <= 0 or sn < 4:
        return None
    buy_share = sbuy / total
    if buy_share < MIN_BUY_SHARE - 0.07 * tier:
        return None
    if len(buyers) < max(3, MIN_SURGE_BUYERS - tier):
        return None
    if sbuy < MIN_SURGE_SOL / (1 + tier):
        return None
    if biggest > MAX_BIGGEST_SHARE * max(sbuy, 1e-9) and tier < 2:
        return None
    coil_rate = coil_buy / COIL_SLOTS
    surge_rate = sbuy / SURGE_SLOTS
    if tier < 3 and coil_rate > 0 and surge_rate < SURGE_VS_COIL / (1 + 0.5 * tier) * coil_rate:
        return None

    break_frac = price / high - 1.0 if high > 0 else 0.0
    score = (
        2.0 * buy_share
        + min(1.5, surge_rate / (coil_rate + 1e-9) / 4.0)
        + min(1.0, len(buyers) / 12.0)
        - 1.5 * coil_range
        - 2.0 * abs(break_frac - 0.07)
        + min(0.5, real_sol / 80.0)
    )
    return score


def exit_orders(state, slot, pending_mints):
    """Stop / take-profit / trail / stall / time exits for held positions."""
    orders = []
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        info = open_info.get(mint)
        if curve is None or curve.complete or info is None:
            continue
        price = price_of(curve)
        if price <= 0 or info["entry_price"] <= 0:
            continue
        info["peak"] = max(info["peak"], price)
        held = slot - info["entry_slot"]
        rel = price / info["entry_price"]
        tokens = state.positions[mint].token_amount
        sell_all = (
            rel <= STOP_FRAC
            or held >= MAX_HOLD_SLOTS
            or (info["banked"] and price <= info["peak"] * TRAIL_FRAC)
            or (held >= STALL_SLOTS and info["peak"] < info["entry_price"] * STALL_PROGRESS)
        )
        if sell_all:
            orders.append(
                {"side": "sell", "mint": mint, "token_amount": tokens,
                 "max_slippage_bps": SELL_SLIPPAGE_BPS}
            )
        elif not info["banked"] and rel >= TP1_FRAC:
            info["banked"] = True
            orders.append(
                {"side": "sell", "mint": mint, "token_amount": tokens // 2,
                 "max_slippage_bps": SELL_SLIPPAGE_BPS}
            )
    return orders


def on_batch(state, batch):
    global first_slot, bought_count
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    record(state, batch)

    # Register fills we can see: a position we hold that we bought gets its
    # entry marker from the decision price recorded at order time.
    for mint in list(open_info):
        if mint not in state.positions and not any(
            p.order["mint"] == mint for p in state.pending.values()
        ):
            del open_info[mint]

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = exit_orders(state, slot, pending_mints)

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    slots_free = min(MAX_CONCURRENT, caps["max_open_positions"]) - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= max_orders:
        return orders[:max_orders]

    # Equity kill-switch: guardrail safe and equity bled -> stop entering.
    equity = state.cash
    for mint, holding in state.positions.items():
        curve = state.curves.get(mint)
        if curve is not None:
            equity += int(holding.token_amount * price_of(curve))
    if bought_count >= 20 and equity < EQUITY_FLOOR:
        return orders[:max_orders]

    tier = pace_tier(slot)
    # Only scan mints that traded in this batch: a break prints trades.
    touched = {e["mint"] for e in batch["events"] if e["event"] == "TradeEvent"}
    scored = []
    for mint in touched:
        if mint in state.positions or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None:
            continue
        score = coil_break_score(state, mint, curve, slot, tier)
        if score is not None:
            scored.append((-score, mint))
    scored.sort()

    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    stake_target = BASE_STAKE if tier < 3 else FILLER_STAKE
    for _neg, mint in scored:
        if slots_free <= 0 or len(orders) >= max_orders:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap, stake_target)
        if amount < (MIN_STAKE if tier < 3 else int(0.02 * SOL)):
            continue
        if free < amount + tx:
            continue
        curve = state.curves[mint]
        open_info[mint] = {
            "entry_price": price_of(curve),
            "entry_slot": slot,
            "peak": price_of(curve),
            "banked": False,
        }
        traded.add(mint)
        bought_count += 1
        orders.append(
            {"side": "buy", "mint": mint, "quote_lamports": amount,
             "max_slippage_bps": BUY_SLIPPAGE_BPS}
        )
        free -= amount + tx
        slots_free -= 1
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
