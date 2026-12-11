# SPDX-License-Identifier: MIT
"""Cautious demand-confirmed rotation bot for a pump.fun paper sprint.

Written for this entry. Wire protocol: agent-fun/replay/v2, handled by the
vendored shim in vendor/makefun_bot.py; this file only decides orders.

Reasoning
---------
A fresh bonding-curve coin is usually a lottery ticket that expires in
minutes, and every round trip pays protocol + creator fees on both sides
plus a fixed transaction fee. Spraying buys at every launch therefore
bleeds fees, while holding one coin for hours wastes the five position
slots. The compromise used here:

1. Wait for evidence. A coin must be a little old, traded by several
   distinct buyers, with recent flow dominated by buys and a price that
   has climbed a moderate amount from its first observed level. Coins
   that already went vertical, or that sit near graduation, are skipped:
   the remaining upside rarely pays for the reversal risk.
2. Bet small and once. Each mint gets a single modest stake, clipped by
   the harness cap (1% of real reserve) and by free cash, and never
   below the 0.01 SOL round-trip guardrail minimum. No averaging down,
   no re-entry after an exit.
3. Leave on a schedule, not on hope. Take-profit, a trailing exit after
   a real run, a hard stop-loss, a flow-reversal exit, and two time
   exits (soft: leave if it is not working; hard: leave regardless)
   keep capital rotating so at least twenty distinct coins can be
   round-tripped inside six hours with only five slots.
4. Watch the pace. If elapsed time says the twenty-coin guardrail is at
   risk, the evidence bar drops in two steps; while the pace is healthy
   it stays strict. Selectivity is spent only when the guardrail needs it.

Deterministic throughout: no clock, no randomness, no environment reads,
ties broken by mint address. Malformed or missing fields read as "no
signal" instead of raising, so one odd batch cannot kill the run.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- position sizing -----------------------------------------------------
STAKE_TARGET = SOL * 10 // 100       # 0.10 SOL desired per coin
STAKE_FLOOR = SOL * 2 // 100         # 0.02 SOL; safely above 0.01 guardrail
CASH_BUFFER = SOL // 2               # keep 0.5 SOL uncommitted when ahead

# --- entry evidence: early demand, before the move is obvious -----------
AGE_MIN_SLOTS = 5                    # a couple of seconds after creation
AGE_MAX_SLOTS = 7_500                # roughly 50 minutes; older is stale
TRADES_MIN = 8
BUYERS_MIN = 4
BUY_SHARE_MIN = 0.60                 # share of recent flow that is buys
MULT_MIN = 1.05                      # price vs first observed price
MULT_MAX = 1.8                       # above this we are chasing
RESERVE_MIN = 1 * SOL                # real SOL reserve liquidity band
RESERVE_MAX = 20 * SOL

# --- exit discipline ------------------------------------------------------
TAKE_PROFIT = 0.50                   # sell at +50% estimated net gain
TRAIL_ARM = 0.20                     # trailing exit arms at +20%
TRAIL_GIVEBACK = 0.40                # leave if gain sheds 40% of its peak
STOP_LOSS = -0.18                    # cut at -18%
SOFT_HOLD_SLOTS = 900                # ~6 min: leave if gain under +3%
HARD_HOLD_SLOTS = 2_700              # ~18 min: leave no matter what
FLOW_COLLAPSE = 0.35                 # recent buy share below this = exit

BUY_SLIPPAGE_BPS = 1_200
SELL_SLIPPAGE_BPS = 2_500            # exits value certainty over price

WINDOW_SLOTS = 54_000                # six hours of slots, pace math only
DISTINCT_TARGET = 26                 # aim past the 20-coin guardrail
MAX_COINS = 30                       # hard cap: fee bleed beats churn


def as_int(value, fallback=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


class Tracked:
    """Evidence accumulated for one mint from the event stream."""

    __slots__ = ("mint", "born_slot", "anchor_price", "peak_price",
                 "trade_count", "buyer_set", "flow")

    def __init__(self, mint, slot):
        self.mint = mint
        self.born_slot = slot
        self.anchor_price = None
        self.peak_price = 0.0
        self.trade_count = 0
        self.buyer_set = set()
        self.flow = deque(maxlen=20)   # (is_buy, lamports), newest last

    def buy_share(self):
        total = sum(amount for _, amount in self.flow)
        if total <= 0:
            return 0.0
        bought = sum(amount for is_buy, amount in self.flow if is_buy)
        return bought / total


class RotationBot:
    def __init__(self):
        self.tracked = {}
        self.ever_bought = set()
        self.bought_at = {}            # mint -> slot the buy was decided
        self.best_gain = {}            # mint -> peak estimated gain
        self.first_slot = None

    # -- observation -------------------------------------------------------
    def observe(self, state, batch):
        slot = as_int(batch.get("slot"), state.slot)
        if self.first_slot is None:
            self.first_slot = slot
        for event in batch.get("events") or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            coin = self.tracked.get(mint)
            if coin is None:
                coin = self.tracked[mint] = Tracked(
                    mint, as_int(event.get("slot"), slot))
            if event.get("event") == "TradeEvent":
                coin.trade_count += 1
                amount = as_int(event.get("sol_amount")) or as_int(
                    event.get("quote_amount"))
                is_buy = bool(event.get("is_buy"))
                coin.flow.append((is_buy, max(amount, 0)))
                user = event.get("user")
                if is_buy and isinstance(user, str) and user:
                    coin.buyer_set.add(user)
        for mint, coin in self.tracked.items():
            price = self.price_of(state.curves.get(mint))
            if price is None:
                continue
            if coin.anchor_price is None:
                coin.anchor_price = price
            if price > coin.peak_price:
                coin.peak_price = price

    @staticmethod
    def price_of(curve):
        if curve is None:
            return None
        tokens = getattr(curve, "virtual_token_reserves", 0) or 0
        quote = getattr(curve, "virtual_quote_reserves", 0) or 0
        if tokens <= 0 or quote <= 0:
            return None
        return quote / tokens

    def estimated_gain(self, state, mint, holding):
        """Net gain fraction if the whole position sold right now.

        Constant-product proceeds against the virtual reserves, less a
        1.5% allowance for sell-side protocol/creator fees.
        """
        curve = state.curves.get(mint)
        if curve is None or holding is None:
            return None
        cost = getattr(holding, "cost_lamports", 0) or 0
        tokens = getattr(holding, "token_amount", 0) or 0
        v_tokens = getattr(curve, "virtual_token_reserves", 0) or 0
        v_quote = getattr(curve, "virtual_quote_reserves", 0) or 0
        if cost <= 0 or tokens <= 0 or v_tokens <= 0 or v_quote <= 0:
            return None
        proceeds = v_quote * tokens / (v_tokens + tokens) * 0.985
        return proceeds / cost - 1.0

    # -- pace-aware entry bar ----------------------------------------------
    def urgency(self, slot):
        """0 strict, 1 loosened, 2 guardrail pace genuinely at risk."""
        if self.first_slot is None:
            return 0
        elapsed = max(slot - self.first_slot, 0)
        expected = DISTINCT_TARGET * elapsed / WINDOW_SLOTS
        if elapsed > WINDOW_SLOTS * 0.5 and len(self.ever_bought) < 13:
            return 2
        if expected - len(self.ever_bought) > 4:
            return 1
        if elapsed > WINDOW_SLOTS * 0.3 and len(self.ever_bought) < 8:
            return 1
        return 0

    def qualifies(self, state, coin, slot, level):
        curve = state.curves.get(coin.mint)
        if curve is None or getattr(curve, "complete", False):
            return False
        age = slot - coin.born_slot
        if age < (AGE_MIN_SLOTS if level == 0 else 10):
            return False
        if age > (AGE_MAX_SLOTS if level < 2 else AGE_MAX_SLOTS * 2):
            return False
        if coin.trade_count < (TRADES_MIN if level == 0 else 6 if level == 1 else 4):
            return False
        if len(coin.buyer_set) < (BUYERS_MIN if level == 0 else 3 if level == 1 else 2):
            return False
        share_floor = BUY_SHARE_MIN if level == 0 else 0.55 if level == 1 else 0.50
        if coin.buy_share() < share_floor:
            return False
        price = self.price_of(curve)
        if price is None or not coin.anchor_price:
            return False
        mult = price / coin.anchor_price
        mult_lo = MULT_MIN if level == 0 else 1.06 if level == 1 else 1.02
        mult_hi = MULT_MAX if level < 2 else 8.0
        if mult < mult_lo or mult > mult_hi:
            return False
        # Do not buy the exact top tick of a spike that already tripled.
        if mult > 2.5 and coin.peak_price > 0 and price > coin.peak_price * 0.995:
            return False
        reserve = getattr(curve, "real_quote_reserves", 0) or 0
        reserve_floor = RESERVE_MIN if level == 0 else SOL if level == 1 else SOL * 4 // 5
        if reserve < reserve_floor or reserve > RESERVE_MAX:
            return False
        return True

    def rank_key(self, state, coin):
        """Higher is better; every term bounded so none dominates."""
        price = self.price_of(state.curves.get(coin.mint)) or 0.0
        mult = price / coin.anchor_price if coin.anchor_price else 1.0
        momentum = min(mult, 3.5) / 3.5
        breadth = min(len(coin.buyer_set), 25) / 25.0
        activity = min(coin.trade_count, 50) / 50.0
        return momentum + breadth + activity + coin.buy_share()

    # -- decisions -----------------------------------------------------------
    def decide(self, state, batch):
        try:
            self.observe(state, batch)
        except Exception:
            pass  # observation must never take the bot down
        slot = as_int(batch.get("slot"), getattr(state, "slot", 0))
        caps = (state.hello or {}).get("caps") or {}
        max_orders = as_int(caps.get("max_orders_per_batch"), 16)
        max_positions = as_int(caps.get("max_open_positions"), 5)
        if max_orders <= 0 or max_positions <= 0:
            return []
        try:
            tx_fee = state.tx_fee_lamports()
            free_cash = state.free_cash_lamports()
            committed = state.committed_position_count()
        except Exception:
            return []
        in_flight = set()
        try:
            for pending in state.pending.values():
                in_flight.add(pending.order.get("mint"))
        except Exception:
            pass

        orders = []

        # Exits first: a freed slot is worth more than a fresh entry.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or mint in in_flight:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is not None and getattr(curve, "complete", False):
                continue  # the harness closes completed curves itself
            gain = self.estimated_gain(state, mint, holding)
            if gain is not None:
                self.best_gain[mint] = max(self.best_gain.get(mint, gain), gain)
            held_for = slot - self.bought_at.get(mint, slot)
            leave = held_for >= HARD_HOLD_SLOTS
            if gain is not None and not leave:
                peak = self.best_gain.get(mint, gain)
                coin = self.tracked.get(mint)
                if gain >= TAKE_PROFIT or gain <= STOP_LOSS:
                    leave = True
                elif peak >= TRAIL_ARM and gain <= peak * (1.0 - TRAIL_GIVEBACK):
                    leave = True
                elif held_for >= SOFT_HOLD_SLOTS and gain < 0.03:
                    leave = True
                elif (coin is not None and len(coin.flow) >= 8
                        and coin.buy_share() < FLOW_COLLAPSE
                        and gain < 0.10 and held_for >= 250):
                    leave = True
            if leave and holding.token_amount > 0 and free_cash > tx_fee:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                free_cash -= tx_fee
                committed -= 1

        # Entries, strongest evidence first, mint address breaks ties.
        if len(self.ever_bought) >= MAX_COINS:
            self.prune(slot)
            return orders[:max_orders]
        level = self.urgency(slot)
        shortlist = []
        for mint, coin in self.tracked.items():
            if mint in self.ever_bought or mint in state.positions:
                continue
            if mint in in_flight:
                continue
            try:
                if self.qualifies(state, coin, slot, level):
                    shortlist.append((-self.rank_key(state, coin), mint))
            except Exception:
                continue
        shortlist.sort()
        for _, mint in shortlist:
            if len(orders) >= max_orders or committed >= max_positions:
                break
            try:
                cap = state.max_buy_lamports(mint)
            except Exception:
                continue
            stake = min(STAKE_TARGET, cap)
            if stake < STAKE_FLOOR:
                continue
            if free_cash < stake + tx_fee:
                continue
            # Preserve the cash buffer only once the guardrail is covered;
            # before that, reaching twenty coins matters more.
            if (len(self.ever_bought) >= 20
                    and free_cash - stake - tx_fee < CASH_BUFFER):
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.ever_bought.add(mint)
            self.bought_at[mint] = slot
            free_cash -= stake + tx_fee
            committed += 1

        self.prune(slot)
        return orders[:max_orders]

    def prune(self, slot):
        """Forget stale coins we will never buy, bounding memory."""
        if len(self.tracked) < 4000:
            return
        stale = [mint for mint, coin in self.tracked.items()
                 if mint not in self.ever_bought
                 and slot - coin.born_slot > AGE_MAX_SLOTS * 2]
        for mint in stale:
            del self.tracked[mint]


_bot = RotationBot()


def on_batch(state, batch):
    return _bot.decide(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
