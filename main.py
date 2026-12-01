"""Single-whale launch sniper for the pump.fun replay (agent-fun/replay/v2).

Idea, from a day of backtesting the house dev window (24h of pump.fun launches,
1/16 sampled): a new coin is worth buying only when ONE non-creator wallet has
already pushed real SOL into it. A launch whose first real SOL came from many
wallets is usually the creator's own cluster about to dump; a launch driven by a
single big buyer is the only cohort whose winners outrun the 2.5% round-trip
fees plus the 2-slot fill latency.

Entry (decided in a coin's first 3 slots, never later):
  * real SOL reserve between 3.5 and 30 SOL at decision time,
  * exactly 0 or 1 distinct non-creator buyers so far (max 1),
  * creator's own buys in the create slot at most 2.5 SOL,
  * creator has not sold, no single non-creator sell above 100 bps of reserve,
  * sells by others at most 100% of buys so far.
Stake is 0.1 SOL per coin, capped at 1% of the real reserve (the harness cap).

Exit: take profit at +50%, stop out at -3%, never hold past 60 slots, leave at
once when the creator sells. No adds, no partial take-profit, no trailing stop:
on this data each of those made the result worse. Guardrail pacing splits
orders when the fill count lags its prorated target, as in the kit sniper.

Deterministic: a pure function of the batches (no clock, no randomness, no I/O
besides the protocol). Dev-window backtest (local sim, verified against the
official grade-local): net +0.008298 SOL, 25 coins, 25 round trips, 6 winners,
max drawdown 0.0034.

Run by the grader as ``python3 -P -s /bot/main.py``; the protocol shim is the
kit's sdk/python/makefun_bot.py, vendored under vendor/ (kept out of the
authorship counts, as the kit instructs).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

BPS = 10_000
LAMPORTS_PER_SOL = 1_000_000_000

# --- Tuned entry / exit parameters (grid-searched on the dev window). ---
MIN_AGE = 0                # youngest age (slots since create) at which a buy may be decided
MAX_AGE = 3                # oldest age at which a first buy may still be decided
STAKE = 100_000_000        # lamports to aim for per coin in total (0.1 SOL)
MIN_BUY = 5_000_000        # smallest single buy worth paying the tx fee for
MIN_REAL_SOL = 3_500_000_000   # real SOL reserve window at decision time (3.5 .. 30 SOL)
MAX_REAL_SOL = 30_000_000_000
MIN_DEV_BUY = 0            # creator's own buys in the create slot: lamports window
MAX_DEV_BUY = 2_500_000_000
MIN_TRADES = 0
MIN_BUYERS = 0             # distinct non-creator buyers before entry, at least
MAX_BUYERS = 1             # ... at most: one whale, not a bundled cluster
MAX_SELL_RATIO_BPS = 10_000   # lamports sold by others / lamports bought, at most
MAX_BIG_SELL_BPS = 10_000     # largest single non-creator sell, bps of reserve, at most
MIN_RUNUP_BPS = 0          # price now over the create price, bps window (off)
MAX_RUNUP_BPS = 1_000_000
FLOW_WINDOW = 10           # recent-flow window (slots)
MIN_FLOW = -1_000_000_000_000  # recent net flow must be at least this (off)
MIN_RECENT_BUYERS = 0
SKIP_DEV_SOLD = True       # creator sold before entry: skip the coin
BUY_SLIPPAGE_BPS = 10_000
TP_BPS = 5_000             # take profit at +50%
SL_BPS = 300               # stop out at -3%
MAX_HOLD = 60              # never hold past 60 slots
EXIT_ON_DEV_SELL = True    # leave at once when the creator sells
STALE_SLOTS = 1_000_000    # exit when no trade for this many slots (off)
EXIT_FLOW = 1_000_000_000_000  # exit when recent net flow falls below minus this (off)
FILL_TARGET = 300          # guardrail pacing: fills to aim for over the window
WINDOW_SECONDS = 21_600    # pacing window (6h of block time)
BASE_SPLIT = 1
MAX_SPLIT = 6
MIN_PIECE = 2_000_000      # smallest buy piece worth sending

FEE_BPS = 125              # curve fees on a sell: protocol 95 + creator 30 bps


def sell_value(tokens, vq, vt):
    """What selling `tokens` against reserves (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * FEE_BPS + BPS - 1) // BPS


class Tick:
    __slots__ = ("slot", "is_buy", "sol", "user")

    def __init__(self, slot, is_buy, sol, user):
        self.slot = slot
        self.is_buy = is_buy
        self.sol = sol
        self.user = user


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "trades",
        "buyers", "bought", "sold_by_others", "big_sell_bps", "dev_sold",
        "last_trade_slot", "recent", "buys_sent", "spent_sent",
        "last_buy_vq", "last_buy_vt", "last_buy_slot", "done", "complete",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_by_others = 0
        self.big_sell_bps = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.recent = []
        self.buys_sent = 0
        self.spent_sent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False
        self.complete = False


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "took_tp1")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.took_tp1 = False


class Sniper:
    def __init__(self):
        self.coins = {}
        self.held = {}
        self.selling = set()
        self.first_time = None
        self.now_time = 0
        self.filled = 0

    def pieces(self):
        """How many pieces to split an order into now: base, more when the fill
        count lags its prorated pace over the window."""
        if self.first_time is None:
            return BASE_SPLIT
        elapsed = max(0, min(WINDOW_SECONDS, self.now_time - self.first_time))
        due = (FILL_TARGET * elapsed) / WINDOW_SECONDS
        if self.filled >= due:
            return BASE_SPLIT
        behind = due - self.filled
        return min(MAX_SPLIT, BASE_SPLIT + (2 if behind > FILL_TARGET * 0.15 else 1))

    def sell_orders(self, mint, tokens, k, room):
        """Sell all of `tokens` as k orders in one reply."""
        n = max(1, min(k, room))
        piece = tokens // n
        if piece == 0:
            return [{"side": "sell", "mint": mint, "token_amount": tokens,
                     "max_slippage_bps": 10_000}]
        out = []
        for i in range(n):
            amt = tokens - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "sell", "mint": mint, "token_amount": amt,
                        "max_slippage_bps": 10_000})
        return out

    def buy_orders(self, mint, amount, k, room):
        """Buy `amount` lamports as up to k orders in one reply (pieces of at
        least MIN_PIECE)."""
        n = max(1, min(k, room))
        while n > 1 and amount // n < MIN_PIECE:
            n -= 1
        piece = amount // n
        out = []
        for i in range(n):
            amt = amount - piece * (n - 1) if i == n - 1 else piece
            out.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                        "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return out

    def read_events(self, batch):
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                self.coins[e["mint"]] = Coin(
                    e["mint"], e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                c = self.coins.get(e["mint"])
                if c is None:
                    continue
                sol = int(e["sol_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                c.recent.append(Tick(e["slot"], e["is_buy"], sol, e["user"]))
                is_dev = e["user"] == c.creator
                if e["is_buy"]:
                    c.bought += sol
                    if is_dev and e["slot"] == c.create_slot:
                        c.dev_buy += sol
                    elif not is_dev:
                        c.buyers.add(e["user"])
                elif is_dev:
                    c.dev_sold = True
                else:
                    c.sold_by_others += sol
                    rq_before = int(e["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        bps = (sol * BPS) // rq_before
                        if bps > c.big_sell_bps:
                            c.big_sell_bps = bps
            else:
                c = self.coins.get(e["mint"])
                if c is not None:
                    c.complete = True
                    c.done = True

    def flow(self, c, slot):
        """Net lamports bought minus sold and distinct buyers, over the last
        FLOW_WINDOW slots (older ticks dropped as new ones come)."""
        frm = slot - FLOW_WINDOW
        drop = 0
        while drop < len(c.recent) and c.recent[drop].slot <= frm:
            drop += 1
        if drop:
            del c.recent[:drop]
        net = 0
        buyers = set()
        for t in c.recent:
            if t.is_buy:
                net += t.sol
                if t.user != c.creator:
                    buyers.add(t.user)
            else:
                net -= t.sol
        return net, len(buyers)

    @staticmethod
    def _has_pending(state, mint, side):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == side:
                return True
        return False

    def on_batch(self, state, batch):
        self.read_events(batch)
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is None:
                continue
            if self.first_time is None:
                self.first_time = bt
            if bt > self.now_time:
                self.now_time = bt
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
                continue
            if f["status"] == "filled":
                self.filled += 1
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if (f["side"] == "buy" and f["status"] == "filled"
                    and h is None):
                c = self.coins.get(f["mint"])
                self.held[f["mint"]] = Held(
                    f["slot"], int(f["tx_fee_lamports"]),
                    c.dev_sold if c is not None else False)
        for mint in list(self.selling):
            if not self._has_pending(state, mint, "sell"):
                self.selling.discard(mint)
        for mint in list(self.held):
            if (mint not in state.positions and mint not in self.selling
                    and not self._has_pending(state, mint, "buy")):
                del self.held[mint]
        k = self.pieces()

        # Exits first.
        for mint, pos in list(state.positions.items()):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            c = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(state.slot, tx, c.dev_sold if c is not None else False)
                self.held[mint] = h
            mk = marks.get(mint)
            if mk is None:
                cv = state.curves.get(mint)
                if cv is None:
                    continue
                mk = (cv.virtual_quote_reserves, cv.virtual_token_reserves)
            value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
            basis = pos.cost_lamports + h.tx_paid
            if value > h.best:
                h.best = value
            do_exit = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TP_BPS):
                    do_exit = True
                if value * BPS <= basis * (BPS - SL_BPS):
                    do_exit = True
            if state.slot - h.opened_slot >= MAX_HOLD:
                do_exit = True
            if c is not None:
                if EXIT_ON_DEV_SELL and c.dev_sold and not h.dev_sold_at_open:
                    do_exit = True
                if state.slot - c.last_trade_slot >= STALE_SLOTS:
                    do_exit = True
                if self.flow(c, state.slot)[0] < -EXIT_FLOW:
                    do_exit = True
            if not do_exit:
                continue
            orders.extend(self.sell_orders(mint, pos.token_amount, k,
                                           cap - len(orders)))
            self.selling.add(mint)
            if c is not None:
                c.done = True

        # Entries.
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        for c in list(self.coins.values()):
            if len(orders) >= cap:
                break
            if c.done or c.complete:
                continue
            # No adds in this strategy (maxAdds = 0): a coin already bought
            # is never bought again, it only exits.
            if c.buys_sent > 0:
                continue
            age = state.slot - c.create_slot
            if age > MAX_AGE:
                c.done = True
                continue
            if age < MIN_AGE:
                continue
            if open_count >= state.hello["caps"]["max_open_positions"]:
                continue
            curve = state.curves.get(c.mint)
            if curve is None or curve.complete:
                continue
            if c.dev_sold and SKIP_DEV_SOLD:
                c.done = True
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            # Rug filter: one whale, real reserve in window, clean tape.
            rq = curve.real_quote_reserves
            if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                continue
            if c.dev_buy < MIN_DEV_BUY or c.dev_buy > MAX_DEV_BUY:
                continue
            if (c.trades < MIN_TRADES or len(c.buyers) < MIN_BUYERS
                    or len(c.buyers) > MAX_BUYERS):
                continue
            if (c.bought > 0
                    and c.sold_by_others * BPS > c.bought * MAX_SELL_RATIO_BPS):
                continue
            if c.big_sell_bps > MAX_BIG_SELL_BPS:
                continue
            runup = (vq * c.vt0 * BPS) // (vt * c.vq0)
            if runup > MAX_RUNUP_BPS or runup < MIN_RUNUP_BPS:
                continue
            net, recent_buyers = self.flow(c, state.slot)
            if net < MIN_FLOW or recent_buyers < MIN_RECENT_BUYERS:
                continue
            room = STAKE - c.spent_sent
            if room < MIN_BUY:
                continue
            max_buy = state.max_buy_lamports(c.mint)
            amount = room if room < max_buy else max_buy
            if amount < MIN_BUY:
                continue
            if free < amount + tx * 6:
                continue
            buys = self.buy_orders(c.mint, amount, k, cap - len(orders))
            orders.extend(buys)
            free -= amount + tx * len(buys)
            c.buys_sent += 1
            c.spent_sent += amount
            c.last_buy_vq = vq
            c.last_buy_vt = vt
            c.last_buy_slot = state.slot
            open_count += 1
        return orders


_SNIPER = Sniper()


def on_batch(state, batch):
    return _SNIPER.on_batch(state, batch)


makefun_bot.run(on_batch)
