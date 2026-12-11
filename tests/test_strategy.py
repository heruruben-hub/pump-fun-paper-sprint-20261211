# SPDX-License-Identifier: MIT
"""Unit tests for the rotation bot using a minimal fake harness state."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402

SOL = main.SOL
MINT = "11111111111111111111111111111111"


class FakeCurve:
    def __init__(self, v_tokens, v_quote, real_quote, complete=False):
        self.virtual_token_reserves = v_tokens
        self.virtual_quote_reserves = v_quote
        self.real_token_reserves = v_tokens
        self.real_quote_reserves = real_quote
        self.complete = complete


class FakeHolding:
    def __init__(self, tokens, cost):
        self.token_amount = tokens
        self.cost_lamports = cost


class FakeState:
    def __init__(self):
        self.hello = {"caps": {"max_open_positions": 5,
                               "max_orders_per_batch": 16,
                               "max_order_bps_of_real_reserve": 100}}
        self.slot = 0
        self.curves = {}
        self.positions = {}
        self.pending = {}
        self.cash = 10 * SOL

    def tx_fee_lamports(self):
        return 105_000

    def free_cash_lamports(self):
        return self.cash

    def committed_position_count(self):
        return len(self.positions)

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves // 100


def trade_batch(slot, mint=MINT, buys=16, sells=2):
    events = []
    for i in range(buys):
        events.append({"event": "TradeEvent", "mint": mint, "slot": slot,
                       "is_buy": True, "sol_amount": str(SOL // 2),
                       "user": f"buyer{i % 8}"})
    for i in range(sells):
        events.append({"event": "TradeEvent", "mint": mint, "slot": slot,
                       "is_buy": False, "sol_amount": str(SOL // 20),
                       "user": f"seller{i}"})
    return {"slot": slot, "events": events}


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.bot = main.RotationBot()
        self.state = FakeState()

    def seed_coin(self, slot=100, price_mult=1.6, reserve=10 * SOL):
        # Anchor price 30 SOL / 1e9 tokens, then move to price_mult x.
        self.state.curves[MINT] = FakeCurve(10**9, 30 * SOL, reserve)
        self.bot.decide(self.state, trade_batch(slot))
        self.state.curves[MINT] = FakeCurve(
            10**9, int(30 * SOL * price_mult), reserve)

    def test_buys_coin_with_confirmed_demand(self):
        self.seed_coin()
        orders = self.bot.decide(self.state, {"slot": 200, "events": []})
        buys = [o for o in orders if o["side"] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["mint"], MINT)
        self.assertGreaterEqual(buys[0]["quote_lamports"], SOL // 100)
        self.assertLessEqual(buys[0]["quote_lamports"], main.STAKE_TARGET)

    def test_no_second_buy_of_same_mint(self):
        self.seed_coin()
        self.bot.decide(self.state, {"slot": 200, "events": []})
        orders = self.bot.decide(self.state, {"slot": 300, "events": []})
        self.assertEqual([o for o in orders if o["side"] == "buy"], [])

    def test_skips_coin_without_demand(self):
        self.state.curves[MINT] = FakeCurve(10**9, 30 * SOL, 10 * SOL)
        self.bot.decide(self.state, trade_batch(100, buys=2, sells=6))
        self.state.curves[MINT] = FakeCurve(10**9, 48 * SOL, 10 * SOL)
        orders = self.bot.decide(self.state, {"slot": 200, "events": []})
        self.assertEqual(orders, [])

    def test_skips_vertical_chase(self):
        self.seed_coin(price_mult=9.0)
        orders = self.bot.decide(self.state, {"slot": 200, "events": []})
        self.assertEqual([o for o in orders if o["side"] == "buy"], [])

    def test_stop_loss_exit(self):
        self.seed_coin()
        self.bot.decide(self.state, {"slot": 200, "events": []})
        # Position worth far less than its cost.
        self.state.positions[MINT] = FakeHolding(10**6, SOL // 10)
        self.state.curves[MINT] = FakeCurve(10**9, 20 * SOL, 5 * SOL)
        orders = self.bot.decide(self.state, {"slot": 400, "events": []})
        sells = [o for o in orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["token_amount"], 10**6)

    def test_take_profit_exit(self):
        self.seed_coin()
        self.bot.decide(self.state, {"slot": 200, "events": []})
        self.state.positions[MINT] = FakeHolding(10**7, SOL // 10)
        self.state.curves[MINT] = FakeCurve(10**9, 60 * SOL, 20 * SOL)
        orders = self.bot.decide(self.state, {"slot": 400, "events": []})
        self.assertEqual(len([o for o in orders if o["side"] == "sell"]), 1)

    def test_malformed_batch_is_safe(self):
        orders = self.bot.decide(
            self.state, {"slot": "x", "events": [None, {"mint": 3}, {}]})
        self.assertEqual(orders, [])


if __name__ == "__main__":
    unittest.main()
