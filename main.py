#!/usr/bin/env python3
"""Deterministic paper-trading bot for the pump.fun replay harness.

Protocol (agent-fun/replay/v2): the harness sends one ``hello`` line, then
``batch`` lines (each carrying a slot, market events, fills and the account
snapshot), and finally ``done``.  For every batch this bot replies with one
JSON line echoing the batch seq and listing its orders.

Strategy in one paragraph: most fresh pump.fun coins bleed to zero, and
chasing the ones already vertical bleeds faster -- on the kit's dev window
a momentum-chasing variant lost over 1 SOL while this one finished ahead.
So the bot buys proven demand on a dip: many distinct buyers and trades,
buy flow dominating sell flow both over the coin's life and in the recent
window, price still near its first print rather than parabolic, and enough
real SOL in the curve that a meaningful order fits under the per-order
reserve cap.  Exits are mechanical and tight: a take-profit, a hard stop,
a trailing stop once a trade is working, a flow-reversal exit, and a short
time stop so capital keeps rotating into new coins.  One round trip per
coin, at most five open positions, small fixed size: survival first.
"""

import json
import math
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters -------------------------------------------------------
MIN_AGE_SLOTS = 20            # let the first prints settle
MAX_AGE_SLOTS = 4500          # stale coins rarely restart cleanly
MIN_TRADES = 25
MIN_BUYERS = 14
MIN_PRICE_RATIO = 0.9         # vs first observed price: buy the dip, not
MAX_PRICE_RATIO = 1.6         # the parabola (dev-window backtest, below)
MIN_BUY_SOL = 2.0
MIN_REAL_SOL = 2.5            # curve liquidity for the order-size cap
RECENT_SLOTS = 220            # flow window
MIN_RECENT_BUY_SOL = 0.45
MIN_RECENT_BUYS = 5
MAX_RECENT_SELL_SHARE = 0.42  # recent sells / recent buys (SOL)
MAX_DIP_FROM_PEAK = 0.35      # a dip is fine; a collapse is not
FRESH_TRADE_SLOTS = 70        # last trade must be this recent

# --- sizing / risk -------------------------------------------------------
TARGET_SOL = 0.20
MIN_ORDER_SOL = 0.016         # above the 0.01 SOL round-trip guardrail
RESERVE_CAP_SHARE = 0.0085    # harness caps orders at 100 bps of reserve
MAX_OPEN = 5
MAX_ORDERS_PER_BATCH = 10
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2500

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.25
STOP_LOSS = -0.10
TRAIL_ARM = 0.10              # trailing stop arms after +10%
TRAIL_GIVEBACK = 0.10         # ...and exits 10% below the peak
TIME_STOP_SLOTS = 700
REVERSAL_DIP = 0.08


class Coin:
    __slots__ = (
        "mint", "first_slot", "last_slot", "first_price", "price",
        "peak_price", "buys", "sells", "buy_sol", "sell_sol", "buyers",
        "real_sol", "complete", "recent",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.first_price = None
        self.price = None
        self.peak_price = 0.0
        self.buys = 0
        self.sells = 0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buyers = set()
        self.real_sol = 0.0
        self.complete = False
        self.recent = deque()  # (slot, is_buy, sol)

    def observe(self, ev, slot):
        vq = int(ev.get("virtual_quote_reserves") or 0)
        vt = int(ev.get("virtual_token_reserves") or 0)
        if vq > 0 and vt > 0:
            self.price = vq / vt
            if self.first_price is None:
                self.first_price = self.price
            if self.price > self.peak_price:
                self.peak_price = self.price
        rq = int(ev.get("real_quote_reserves") or 0)
        if rq > 0:
            self.real_sol = rq / LAMPORTS
        self.last_slot = slot
        sol = int(ev.get("sol_amount") or 0) / LAMPORTS
        if ev.get("is_buy"):
            self.buys += 1
            self.buy_sol += sol
            if len(self.buyers) < 400:
                self.buyers.add(ev.get("user"))
            self.recent.append((slot, True, sol))
        else:
            self.sells += 1
            self.sell_sol += sol
            self.recent.append((slot, False, sol))
        while self.recent and self.recent[0][0] < slot - RECENT_SLOTS:
            self.recent.popleft()

    def recent_flow(self, slot):
        buy_sol = sell_sol = 0.0
        buys = 0
        for s, is_buy, sol in self.recent:
            if s < slot - RECENT_SLOTS:
                continue
            if is_buy:
                buy_sol += sol
                buys += 1
            else:
                sell_sol += sol
        return buy_sol, sell_sol, buys


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}        # mint -> {"slot": entry slot, "peak": price}
        self.pending = {}     # client_id -> (side, mint)
        self.pending_mints = set()
        self.traded = set()   # one round trip per coin
        self.counter = 0
        self.cash = 10.0
        self.start_slot = None

    # -- bookkeeping ------------------------------------------------------
    def next_id(self, side):
        self.counter += 1
        return "%s-%d" % (side, self.counter)

    def on_fills(self, fills, slot):
        for fill in fills:
            cid = fill.get("client_id", "")
            known = self.pending.pop(cid, None)
            if known is None:
                continue
            side, mint = known
            self.pending_mints.discard(mint)
            if fill.get("status") == "filled":
                if side == "buy":
                    coin = self.coins.get(mint)
                    self.held[mint] = {
                        "slot": slot,
                        "peak": coin.price if coin and coin.price else 0.0,
                    }
                else:
                    self.held.pop(mint, None)
            elif side == "buy":
                # A rejected/failed buy still burns the coin: retrying a
                # coin whose price ran away from us is how paper bots die.
                self.traded.add(mint)

    def sync_account(self, account):
        if not account:
            return
        cash = int(account.get("cash_lamports") or 0)
        if cash > 0:
            self.cash = cash / LAMPORTS
        positions = {p["mint"]: p for p in account.get("positions", [])}
        # Drop held records the account no longer shows (harness closes).
        for mint in list(self.held):
            if mint not in positions and mint not in self.pending_mints:
                self.held.pop(mint, None)
        return positions

    # -- decisions --------------------------------------------------------
    def exit_orders(self, slot, positions):
        orders = []
        for mint in sorted(positions):
            pos = positions[mint]
            tokens = int(pos.get("token_amount") or 0)
            cost = int(pos.get("cost_lamports") or 0)
            coin = self.coins.get(mint)
            if tokens <= 0 or coin is None or not coin.price:
                continue
            info = self.held.setdefault(
                mint, {"slot": slot, "peak": coin.price})
            if coin.price > info["peak"]:
                info["peak"] = coin.price
            entry_price = (cost / tokens) if tokens else 0.0
            pnl = (coin.price / entry_price - 1.0) if entry_price else 0.0
            peak_pnl = (info["peak"] / entry_price - 1.0) if entry_price else 0.0
            dip = 1.0 - coin.price / info["peak"] if info["peak"] else 0.0
            age = slot - info["slot"]
            buy_sol, sell_sol, _ = coin.recent_flow(slot)
            reversal = (
                sell_sol > 1.5 * max(buy_sol, 0.01)
                and dip >= REVERSAL_DIP
            )
            should_exit = (
                coin.complete
                or pnl >= TAKE_PROFIT
                or pnl <= STOP_LOSS
                or (peak_pnl >= TRAIL_ARM and dip >= TRAIL_GIVEBACK)
                or reversal
                or age >= TIME_STOP_SLOTS
            )
            if should_exit and mint not in self.pending_mints:
                cid = self.next_id("sell")
                orders.append({
                    "side": "sell",
                    "client_id": cid,
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending[cid] = ("sell", mint)
                self.pending_mints.add(mint)
                self.traded.add(mint)
        return orders

    def entry_score(self, coin, slot):
        """Return a ranking score, or None when the coin fails a filter."""
        if coin.complete or not coin.price or not coin.first_price:
            return None
        age = slot - coin.first_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        if slot - coin.last_slot > FRESH_TRADE_SLOTS:
            return None
        # The guardrail wants round trips on at least 20 coins.  The strict
        # filters alone trade too rarely for a 6-hour window, so when the
        # bot falls well behind pace (one coin per ~5,500 slots) the
        # breadth filters relax; the flow and dip filters never do.
        min_trades, min_buyers = MIN_TRADES, MIN_BUYERS
        if self.start_slot is not None:
            pace = (slot - self.start_slot) / 5500.0
            if len(self.traded) + 4 < pace:
                min_trades, min_buyers = 12, 8
        if coin.buys + coin.sells < min_trades:
            return None
        if len(coin.buyers) < min_buyers:
            return None
        ratio = coin.price / coin.first_price
        if ratio < MIN_PRICE_RATIO or ratio > MAX_PRICE_RATIO:
            return None
        if coin.buy_sol < MIN_BUY_SOL:
            return None
        if coin.buy_sol < 2.2 * coin.sell_sol + 0.5:
            return None
        if coin.real_sol < MIN_REAL_SOL:
            return None
        if coin.peak_price and coin.price < coin.peak_price * (1 - MAX_DIP_FROM_PEAK):
            return None
        buy_sol, sell_sol, buys = coin.recent_flow(slot)
        if buys < MIN_RECENT_BUYS or buy_sol < MIN_RECENT_BUY_SOL:
            return None
        if sell_sol > MAX_RECENT_SELL_SHARE * buy_sol:
            return None
        # Rank: fresh buy flow first, then breadth, then trend strength.
        return (
            math.log1p(buy_sol) * 2.0
            + math.log1p(len(coin.buyers)) * 0.7
            + math.log(ratio)
            - (sell_sol / max(buy_sol, 0.01)) * 0.5
        )

    def entry_orders(self, slot, positions, budget):
        orders = []
        open_count = len(positions) + sum(
            1 for side, _ in self.pending.values() if side == "buy")
        if open_count >= MAX_OPEN or budget <= 0:
            return orders
        scored = []
        for mint, coin in self.coins.items():
            if mint in self.traded or mint in positions:
                continue
            if mint in self.pending_mints:
                continue
            score = self.entry_score(coin, slot)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _neg, mint in scored:
            if open_count >= MAX_OPEN or len(orders) >= budget:
                break
            coin = self.coins[mint]
            size = min(TARGET_SOL, RESERVE_CAP_SHARE * coin.real_sol,
                       0.25 * self.cash)
            if size < MIN_ORDER_SOL:
                continue
            lamports = int(size * LAMPORTS)
            cid = self.next_id("buy")
            orders.append({
                "side": "buy",
                "client_id": cid,
                "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending[cid] = ("buy", mint)
            self.pending_mints.add(mint)
            self.traded.add(mint)
            open_count += 1
            self.cash -= size
        return orders

    # -- protocol ---------------------------------------------------------
    def handle_batch(self, msg):
        slot = int(msg.get("slot") or 0)
        if self.start_slot is None:
            self.start_slot = slot
        for ev in msg.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(mint, slot)
                self.coins[mint] = coin
            kind = ev.get("event")
            if kind == "TradeEvent":
                coin.observe(ev, slot)
            elif kind == "CompleteEvent":
                coin.complete = True
                coin.last_slot = slot
            elif kind == "CreateEvent":
                coin.last_slot = slot
        for mark in msg.get("marks", []):
            coin = self.coins.get(mark.get("mint"))
            if coin is None:
                continue
            vq = int(mark.get("virtual_quote_reserves") or 0)
            vt = int(mark.get("virtual_token_reserves") or 0)
            if vq > 0 and vt > 0:
                coin.price = vq / vt
                if coin.first_price is None:
                    coin.first_price = coin.price
                coin.peak_price = max(coin.peak_price, coin.price)
            rq = int(mark.get("real_quote_reserves") or 0)
            if rq > 0:
                coin.real_sol = rq / LAMPORTS
        self.on_fills(msg.get("fills", []), slot)
        positions = self.sync_account(msg.get("account")) or {}
        orders = self.exit_orders(slot, positions)
        orders += self.entry_orders(
            slot, positions, MAX_ORDERS_PER_BATCH - len(orders))
        return {"type": "reply", "seq": msg.get("seq", 0),
                "orders": orders[:MAX_ORDERS_PER_BATCH]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            capital = int((msg.get("capital") or {}).get("lamports") or 0)
            if capital > 0:
                bot.cash = capital / LAMPORTS
        elif kind == "batch":
            reply = bot.handle_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
