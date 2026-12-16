"""Dip-pyramid compounding paper bot for pumpfun-replay/v2.

Mechanism: enter only proven runners (price at least doubled over the last
1500 slots, real reserve 15-84 SOL, broad absorbed buy flow in the last 250
slots with sells at most half of buys, no creator sell in window) when they
dip 6-20% from their 250-slot peak, then pyramid cap-sized adds every slot
while price stays at/below average cost and flow stays buy-led, compounding
position size with equity (up to 70% of equity in one coin). Exits are
mechanical: creator sell, -15% stop, 6% trailing giveback once up 15%,
+100% take-profit, or stale/no-follow-through flatten. A small filler lane
keeps the 20-coin round-trip guardrail on pace in a 6h final window.
Deterministic: no clock, no random, sorted candidate order.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
WIN = 250
HIST = 1500
RQ_MIN = 15 * SOL
RQ_MAX = 84 * SOL
MIN_TRADES = 15
MIN_BUYERS = 8
MAX_SELL_SHARE = 0.5
MOMO_MIN = 1.0
DIP_MIN = 0.06
DIP_MAX = 0.20
TP = 1.0
STOP = 0.15
TRAIL_ARM = 0.15
TRAIL = 0.06
STALE = 800
MAX_HOLD = 3000
HOLD_GAIN = 0.05
POS_FRAC = 0.70
ORDER_FRAC = 0.20
ADD_MAX_LOSS = 0.12
COOLDOWN = 300
FILLER_SIZE = 30_000_000  # 0.03 SOL
FILLER_HOLD = 350


class Coin:
    __slots__ = ("creator", "trades", "hist", "last_slot", "complete")

    def __init__(self, creator, slot):
        self.creator = creator
        self.trades = deque()
        self.hist = deque()
        self.last_slot = slot
        self.complete = False


coins = {}
held = {}  # mint -> dict(entry_slot, peak, last_buy_slot, filler)
cooldown = {}
round_tripped = set()
bought_spent = {}
start_slot = None
pending_sell = set()


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def flow(coin, slot):
    bv = 0
    sv = 0
    buyers = set()
    creator_sell = False
    peak = 0.0
    for (s, is_buy, amt, user, p, is_creator) in coin.trades:
        if p > peak:
            peak = p
        if is_buy:
            bv += amt
            buyers.add(user)
        else:
            sv += amt
            if is_creator:
                creator_sell = True
    return bv, sv, len(buyers), creator_sell, peak


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        touched.append(mint)
        if e["event"] == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e.get("creator"), slot)
        elif e["event"] == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = coins[mint] = Coin(e.get("creator"), slot)
            curve = state.curves.get(mint)
            p = price_of(curve) if curve else 0.0
            coin.trades.append(
                (slot, bool(e["is_buy"]), int(e["sol_amount"]), e["user"], p,
                 e["user"] == coin.creator)
            )
            while coin.trades and coin.trades[0][0] < slot - WIN:
                coin.trades.popleft()
            coin.hist.append((slot, p))
            while coin.hist and coin.hist[0][0] < slot - HIST:
                coin.hist.popleft()
            coin.last_slot = slot
        else:
            coin = coins.get(mint)
            if coin is not None:
                coin.complete = True
    for f in batch["fills"]:
        pending_sell.discard(f["mint"])
        if f["side"] == "buy" and f.get("status") == "filled":
            bought_spent[f["mint"]] = bought_spent.get(f["mint"], 0) + int(
                f.get("quote_lamports", 0)
            )
        if f["side"] == "sell" and f.get("status") == "filled":
            if bought_spent.get(f["mint"], 0) >= 10_000_000:
                round_tripped.add(f["mint"])
    # forget held entries that are gone
    for mint in list(held):
        if mint not in state.positions and mint not in (
            p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
        ):
            del held[mint]
            cooldown[mint] = slot
    # equity estimate: free cash + position marks at curve price
    equity = state.free_cash_lamports()
    for mint, pos in state.positions.items():
        curve = state.curves.get(mint)
        if curve and curve.virtual_token_reserves > 0:
            equity += int(
                pos.token_amount
                * curve.virtual_quote_reserves
                / (curve.virtual_token_reserves + pos.token_amount)
            )
    equity = max(equity, SOL)
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    orders = []

    # exits and pyramid adds
    for mint in sorted(state.positions):
        pos = state.positions[mint]
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        if curve is None or coin is None or curve.complete:
            continue
        meta = held.setdefault(
            mint,
            {"entry_slot": slot, "peak": 0.0, "last_buy_slot": slot, "filler": False},
        )
        price = price_of(curve)
        if price <= 0 or pos.token_amount <= 0:
            continue
        avg = pos.cost_lamports / pos.token_amount
        meta["peak"] = max(meta["peak"], price)
        gain = price / avg - 1 if avg > 0 else 0.0
        bv, sv, _buyers, creator_sell, _peak = flow(coin, slot)
        sell = False
        if meta["filler"]:
            if gain >= 0.08 or gain <= -0.08 or slot - meta["entry_slot"] > FILLER_HOLD:
                sell = True
        elif creator_sell:
            sell = True
        elif gain >= TP:
            sell = True
        elif gain <= -STOP:
            sell = True
        elif meta["peak"] > avg * (1 + TRAIL_ARM) and price < meta["peak"] * (1 - TRAIL):
            sell = True
        elif slot - coin.last_slot > STALE:
            sell = True
        elif slot - meta["entry_slot"] > MAX_HOLD and gain < HOLD_GAIN:
            sell = True
        if sell:
            if mint not in pending_sell and len(orders) < 16:
                orders.append(
                    {"side": "sell", "mint": mint,
                     "token_amount": pos.token_amount, "max_slippage_bps": 10000}
                )
                pending_sell.add(mint)
            continue
        if meta["filler"]:
            continue
        cap = state.max_buy_lamports(mint)
        pos_val = pos.token_amount * price
        if (
            slot - meta["last_buy_slot"] >= 1
            and cap >= 20_000_000
            and pos_val < equity * POS_FRAC
            and free > cap + tx
            and gain >= -ADD_MAX_LOSS
            and price <= avg * 1.0
            and bv >= sv * 0.8
            and len(orders) < 16
        ):
            amt = int(min(cap, free * 0.95, equity * ORDER_FRAC))
            if amt >= 20_000_000:
                orders.append(
                    {"side": "buy", "mint": mint, "quote_lamports": amt,
                     "max_slippage_bps": 10000}
                )
                free -= amt + tx
                meta["last_buy_slot"] = slot

    # entries
    committed = state.committed_position_count()
    elapsed = slot - start_slot
    need_filler = len(round_tripped) < 20 and elapsed > 25000 + len(round_tripped) * 2500
    main_slots = 4 if need_filler else 5
    if committed < 5:
        cands = []
        for mint in sorted(set(touched)):
            if mint in state.positions or mint in held:
                continue
            coin = coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if slot - cooldown.get(mint, -10**9) < COOLDOWN:
                continue
            rq = curve.real_quote_reserves
            if rq < RQ_MIN or rq > RQ_MAX:
                continue
            if len(coin.trades) < MIN_TRADES:
                continue
            bv, sv, buyers, creator_sell, peak = flow(coin, slot)
            if buyers < MIN_BUYERS or sv > bv * MAX_SELL_SHARE or creator_sell:
                continue
            price = price_of(curve)
            if price <= 0 or peak <= 0 or not coin.hist:
                continue
            dip = 1 - price / peak
            momo = price / coin.hist[0][1] - 1 if coin.hist[0][1] > 0 else 0.0
            if DIP_MIN <= dip <= DIP_MAX and momo >= MOMO_MIN:
                cands.append((bv * (1 + max(momo, 0.0)), mint, rq))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for _score, mint, rq in cands:
            if committed >= main_slots or len(orders) >= 16:
                break
            amt = int(min(rq // 100, equity * ORDER_FRAC, free * 0.95))
            if amt >= 20_000_000 and free > amt + tx:
                orders.append(
                    {"side": "buy", "mint": mint, "quote_lamports": amt,
                     "max_slippage_bps": 10000}
                )
                held[mint] = {"entry_slot": slot, "peak": 0.0,
                              "last_buy_slot": slot, "filler": False}
                cooldown[mint] = slot
                free -= amt + tx
                committed += 1
    # filler lane for the 20-coin guardrail pace
    if need_filler and committed < 5 and len(orders) < 16:
        for mint in sorted(set(touched)):
            if mint in state.positions or mint in held or mint in round_tripped:
                continue
            coin = coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves
            if rq < 5 * SOL or rq > RQ_MAX or len(coin.trades) < 10:
                continue
            bv, sv, buyers, creator_sell, _peak = flow(coin, slot)
            if buyers < 5 or sv > bv or creator_sell:
                continue
            amt = int(min(FILLER_SIZE, rq // 100, free * 0.95))
            if amt >= 10_000_000 and free > amt + tx:
                orders.append(
                    {"side": "buy", "mint": mint, "quote_lamports": amt,
                     "max_slippage_bps": 10000}
                )
                held[mint] = {"entry_slot": slot, "peak": 0.0,
                              "last_buy_slot": slot, "filler": True}
                free -= amt + tx
                break
    return orders[:16]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
