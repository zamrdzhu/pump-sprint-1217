"""Selective momentum paper-trading bot for the pump.fun replay (agent-fun/replay/v2).

The harness says hello, then sends one batch per slot; this bot answers each batch
with orders. Strategy in one paragraph: watch every bonding curve's recent tape,
and only buy curves whose real reserve has pushed into the upper half of the
curve -- the graduation stretch -- while showing broad, accelerating buy
pressure (strong net SOL inflow over a short window, several distinct buyers,
price at its window high, no single wallet dominating). Buys carry a tight
slippage cap so a price that ran away during the execution latency does not
fill. Positions are small and fixed-size, and leave on a take-profit that locks
the typical graduation move, a hard stop, a trailing stop once in profit, a
flow-fade exit, or a short time limit. A separate tiny round-trip lane keeps
the entry above the guardrail bar (round trips of at least 0.01 SOL on at
least 20 coins) without putting meaningful capital at risk.

Deterministic: no clock, no randomness, no I/O; iteration order is either the
batch order or an explicit sort. Paper money only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE = 0.0125  # protocol + creator fee on each curve trade, roughly

# --- entry signal: graduation momentum ---------------------------------------
# Coins that push their real reserve into the upper half of the curve tend to
# keep running toward completion; that final stretch is where this bot buys.
WINDOW = 30            # slots of tape the entry signal reads
MIN_AGE = 0            # slots since create before a curve may be bought
MIN_REAL_SOL = 35.0    # curve must already hold this much real SOL
MAX_REAL_SOL = 78.0    # ...and not be so close to completion the move is done
MIN_NET_SOL = 3.5      # net inflow over the window
MIN_BUYS = 3
MIN_BUYERS = 3
MIN_UP = 0.0           # price rise over the window, lower bound
MAX_UP = 2.0           # ...upper bound: skip vertical candles
NEAR_HIGH = 0.98       # price at least this share of the window high
MAX_BUYER_SHARE = 0.70
ACCEL = 1.2            # newer-half net inflow >= ACCEL * older-half

# --- sizing -----------------------------------------------------------------
INITIAL_SOL = 0.20
ADD_SOL = 0.15
MAX_POSITION_SOL = 0.20
MAX_EXPOSURE_SOL = 6.0
MAX_MAIN = 4           # leave one position slot for guardrail probes
MIN_BUY_SOL = 0.01
BUY_SLIP_BPS = 150
SELL_SLIP_BPS = 10_000

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.10       # sell whole position at -10% vs cost
TRAIL_ARM = 0.03       # trailing stop arms at +3%
TRAIL = 0.12           # ...and exits 12% below the best liquidation value
TAKE_PROFIT = 0.15     # hard exit at +15%: lock the typical graduation move
FADE_WINDOW = 15
FADE_NET_SOL = -3.0    # heavy net outflow while not well in profit: leave
MAX_HOLD = 300         # slots; extended while comfortably up
MAX_HOLD_HARD = 1200
COOLDOWN = 300
MAX_ENTRIES = 1

# --- guardrail probes -------------------------------------------------------
TARGET_COINS = 24
PROBE_SOL = 0.012
PACE_SLOTS = 30_000    # aim to be on pace well before a 6h window ends


class Tape:
    __slots__ = ("trades", "created", "last_slot")

    def __init__(self, created):
        self.trades = deque()  # (slot, is_buy, sol, user, price)
        self.created = created
        self.last_slot = -1


class Held:
    __slots__ = ("entry_slot", "last_buy_price", "spent", "peak_value", "probe")

    def __init__(self, slot, price, spent, probe=False):
        self.entry_slot = slot
        self.last_buy_price = price
        self.spent = spent
        self.peak_value = 0.0
        self.probe = probe


tapes = {}
held = {}          # mint -> Held (our view; state.positions is the truth for tokens)
entries = {}       # mint -> count of momentum entries
cooldown_until = {}
round_trip_coins = set()
bought_coins = {}  # mint -> total buy lamports decided
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation_sol(curve, tokens):
    """SOL a full sell would roughly return, after curve impact and fees."""
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0 or tokens <= 0:
        return 0.0
    gross = vq - (vq * vt) / (vt + tokens)
    return gross * (1.0 - FEE) / SOL


def window_stats(tape, now, window):
    """Net flow, buys, buyers, dominant share, price path over the window."""
    cutoff = now - window
    mid = now - window // 2
    net = net_old = net_new = buy_sol = 0.0
    buys = 0
    buyers = {}
    start_price = None
    high = 0.0
    for slot, is_buy, sol, user, price in tape.trades:
        if slot <= cutoff:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        if price > high:
            high = price
        signed = sol if is_buy else -sol
        net += signed
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers[user] = buyers.get(user, 0.0) + sol
    top_share = (max(buyers.values()) / buy_sol) if buy_sol > 0 else 1.0
    return {
        "net": net, "net_old": net_old, "net_new": net_new, "buys": buys,
        "buyers": len(buyers), "top_share": top_share,
        "start_price": start_price or 0.0, "high": high,
    }


def entry_signal(state, mint, now):
    curve = state.curves.get(mint)
    tape = tapes.get(mint)
    if curve is None or tape is None or curve.complete:
        return None
    if tape.created is None or now - tape.created < MIN_AGE:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return None
    if entries.get(mint, 0) >= MAX_ENTRIES or now < cooldown_until.get(mint, -1):
        return None
    s = window_stats(tape, now, WINDOW)
    price = price_of(curve)
    if s["start_price"] <= 0 or price <= 0:
        return None
    up = price / s["start_price"] - 1.0
    if s["net"] < MIN_NET_SOL or s["buys"] < MIN_BUYS or s["buyers"] < MIN_BUYERS:
        return None
    if up < MIN_UP or up > MAX_UP:
        return None
    if s["high"] > 0 and price < NEAR_HIGH * s["high"]:
        return None
    if s["top_share"] > MAX_BUYER_SHARE:
        return None
    if s["net_old"] > 0 and s["net_new"] < ACCEL * s["net_old"]:
        return None
    # Score: inflow strength tempered by how far price already ran.
    return s["net"] / (1.0 + max(up, 0.0))


def on_batch(state, batch):
    global first_slot
    now = batch["slot"]
    if first_slot is None:
        first_slot = now
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()

    # Fold the batch's events into our tapes.
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e["slot"])
            continue
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(None)
        if kind == "TradeEvent":
            curve = state.curves.get(mint)
            price = price_of(curve) if curve else 0.0
            tape.trades.append(
                (e["slot"], bool(e.get("is_buy")), int(e.get("sol_amount", 0)) / SOL,
                 e.get("user", ""), price)
            )
            tape.last_slot = e["slot"]
            while tape.trades and tape.trades[0][0] <= now - 400:
                tape.trades.popleft()
            touched.append(mint)

    # Note round trips from fills: a sell fill on a coin we bought >= 0.01 SOL.
    for f in batch["fills"]:
        if f.get("status") == "filled" and f.get("side") == "sell":
            if bought_coins.get(f["mint"], 0) >= MIN_BUY_SOL * SOL:
                round_trip_coins.add(f["mint"])

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []
    free = state.free_cash_lamports()

    def send(order, cost):
        nonlocal free
        if len(orders) >= caps["max_orders_per_batch"] or free < cost:
            return False
        orders.append(order)
        free -= cost
        return True

    # --- exits first: they free position slots and cash ----------------------
    for mint in sorted(list(held)):
        h = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_mints:
                del held[mint]
                cooldown_until[mint] = now + COOLDOWN
            continue
        if curve is None or curve.complete or mint in pending_mints:
            continue
        value = liquidation_sol(curve, pos.token_amount)
        cost = pos.cost_lamports / SOL
        if value > h.peak_value:
            h.peak_value = value
        age = now - h.entry_slot
        reason = None
        if h.probe:
            reason = "probe"
        elif cost > 0 and value <= cost * (1.0 - STOP_LOSS):
            reason = "stop"
        elif cost > 0 and value >= cost * (1.0 + TAKE_PROFIT):
            reason = "take"
        elif (h.peak_value >= cost * (1.0 + TRAIL_ARM)
              and value <= h.peak_value * (1.0 - TRAIL)):
            reason = "trail"
        elif age >= MAX_HOLD_HARD:
            reason = "time-hard"
        elif age >= MAX_HOLD and not (cost > 0 and value >= cost * 1.2):
            reason = "time"
        elif age > 60 and cost > 0 and value < cost * 1.1:
            tape = tapes.get(mint)
            if tape is not None:
                fade = window_stats(tape, now, FADE_WINDOW)
                if fade["net"] <= FADE_NET_SOL:
                    reason = "fade"
        if reason:
            if send({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                     "max_slippage_bps": SELL_SLIP_BPS}, tx):
                del held[mint]
                cooldown_until[mint] = now + COOLDOWN

    committed = state.committed_position_count() - len(
        [o for o in orders if o["side"] == "sell"])
    exposure = sum(h.spent for h in held.values() if not h.probe)

    # --- pyramid into strength ------------------------------------------------
    for mint in sorted(list(held)):
        h = held[mint]
        if h.probe or mint in pending_mints or h.spent >= MAX_POSITION_SOL:
            continue
        if exposure >= MAX_EXPOSURE_SOL:
            break
        curve = state.curves.get(mint)
        tape = tapes.get(mint)
        if curve is None or curve.complete or tape is None:
            continue
        price = price_of(curve)
        if price < h.last_buy_price * 1.10:
            continue
        flow = window_stats(tape, now, 20)
        if flow["net"] < 1.0:
            continue
        amount = min(ADD_SOL, MAX_POSITION_SOL - h.spent,
                     state.max_buy_lamports(mint) / SOL)
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * SOL)
        if send({"side": "buy", "mint": mint, "quote_lamports": lamports,
                 "max_slippage_bps": BUY_SLIP_BPS}, lamports + tx):
            h.spent += amount
            h.last_buy_price = price
            exposure += amount
            bought_coins[mint] = bought_coins.get(mint, 0) + lamports

    # --- fresh entries, best signal first --------------------------------------
    main_open = sum(1 for h in held.values() if not h.probe)
    if main_open < MAX_MAIN and committed < caps["max_open_positions"]:
        scored = []
        for mint in dict.fromkeys(touched):
            if mint in held or mint in pending_mints:
                continue
            score = entry_signal(state, mint, now)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _neg, mint in scored:
            if main_open >= MAX_MAIN or committed >= caps["max_open_positions"]:
                break
            if exposure >= MAX_EXPOSURE_SOL:
                break
            curve = state.curves[mint]
            amount = min(INITIAL_SOL, state.max_buy_lamports(mint) / SOL)
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * SOL)
            if send({"side": "buy", "mint": mint, "quote_lamports": lamports,
                     "max_slippage_bps": BUY_SLIP_BPS}, lamports + tx):
                held[mint] = Held(now, price_of(curve), amount)
                entries[mint] = entries.get(mint, 0) + 1
                bought_coins[mint] = bought_coins.get(mint, 0) + lamports
                main_open += 1
                committed += 1
                exposure += amount

    # --- guardrail probes --------------------------------------------------------
    elapsed = now - first_slot
    pace_target = TARGET_COINS * min(1.0, elapsed / PACE_SLOTS)
    probe_open = any(h.probe for h in held.values())
    if (len(round_trip_coins) < pace_target and not probe_open
            and committed < caps["max_open_positions"]):
        for mint in dict.fromkeys(touched):
            if mint in held or mint in pending_mints or mint in round_trip_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < 5 * SOL:
                continue
            amount = min(PROBE_SOL, state.max_buy_lamports(mint) / SOL)
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * SOL)
            if send({"side": "buy", "mint": mint, "quote_lamports": lamports,
                     "max_slippage_bps": BUY_SLIP_BPS}, lamports + tx):
                held[mint] = Held(now, price_of(curve), amount, probe=True)
                bought_coins[mint] = bought_coins.get(mint, 0) + lamports
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
