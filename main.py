"""Six-Hour Pump.fun Paper Trading Sprint: a conservative replay bot.

Speaks agent-fun/replay/v2 directly on stdin/stdout (Python standard library
only): reads the hello, answers every batch with one reply of orders decided
on that slot, and stops at done. Paper trading only; nothing here can move
real funds.

Strategy, in short: stay in cash unless a mature bonding curve shows broad,
accelerating buy pressure with real SOL behind it. Prefer curves further
along (deeper real reserves, nearer completion) with many distinct buyers.
Buy small, add only into strength, and leave fast on a hard stop, a
trailing stop, fading flow, a reserve drop, a creator sell, staleness, or a
time limit. Tiny probe round trips keep the run over the 20-coin bar.
New entries stop late in the window and everything is flattened before
the end. Deterministic: no clock, no randomness, no environment reads;
time comes only from batch slots and event block times.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS = 1_000_000_000
BPS = 10_000

# Entry signal over the last WINDOW slots of a curve's tape.
WINDOW = 40
MIN_RQ = 3 * LAMPORTS          # real SOL reserve floor at entry
MAX_RQ = 82 * LAMPORTS         # stay off curves about to complete
MIN_AGE = 350                  # slots since create (or first sighting)
MIN_BUYS = 4
MIN_BUYERS = 6                 # distinct buyers in the window
MIN_NET = 850_000_000          # net SOL inflow over the window (0.85 SOL)
MIN_UP = 0.03                  # price rise over the window, at least
MAX_UP = 1.20                  # ...and at most (skip vertical chases)
NEAR_HIGH = 0.96               # last price at least this share of the high
ACCEL = 0.7                    # newer-half net >= ACCEL * older-half net
MAX_TOP_SHARE = 0.65           # one wallet's share of window buy SOL
MAX_SELL_SHARE = 0.6           # window sell SOL at most this share of buys

# Sizing: small fixed stakes, capped by the 1%-of-reserve reply cap.
STAKE = 450_000_000            # most SOL sent into one position (0.45)
INITIAL = 120_000_000          # first buy (0.12)
ADD = 120_000_000              # each add-on buy (0.12)
MIN_BUY = 12_000_000           # smallest buy worth its tx fee (0.012)
MAX_EXPOSURE = 2_000_000_000   # most SOL at cost across positions (2.0)
MAX_MAIN = 4                   # main positions at once (one slot spare)
MAX_NEW_PER_BATCH = 2
MAX_ENTRIES = 1                # entries per curve over the run
COOLDOWN = 200                 # slots to ignore a curve after an exit
BUY_SLIP = 1500                # buy slippage tolerance, bps
SELL_SLIP = 10_000             # sells must land: widest tolerance

# Exits.
STOP = 0.84                    # hard stop: value under 84% of basis
TAKE_PROFIT = 1.45             # bank the win at +45% over basis
TRAIL_ARM = 1.10               # trailing stop arms at +10% over basis
TRAIL = 0.80                   # ...and exits 20% under the peak value
FADE_WINDOW = 25
FADE_NET = 300_000_000         # exit when 25-slot net flow < -0.30 SOL
RQ_DROP = 0.82                 # exit when real reserves fall to 82% of entry
MAX_HOLD = 1400                # slots held at most
STALE = 250                    # slots without a trade: leave

# Guardrail probes: round trips of at least 0.01 SOL on 20+ coins.
PROBE = 15_000_000             # probe buy (0.015 SOL)
PROBE_MIN_RQ = 2_500_000_000
TARGET_COINS = 30
PACE_SECS = 12_600             # reach the coin pace over the first 3.5 hours

# End of window: stop opening, then flatten (6 hours = 21600 seconds).
STOP_ENTRIES_SECS = 19_500
FLATTEN_SECS = 20_700
STOP_ENTRIES_SLOTS = 48_750
FLATTEN_SLOTS = 51_750


def u64(value):
    """A protocol u64 (decimal string or int) as an int; 0 when absent."""
    if type(value) is int:
        return value
    if isinstance(value, str) and value:
        return int(value)
    return 0


class Curve:
    __slots__ = (
        "mint", "created", "first_seen", "creator", "vq", "vt", "rq",
        "reserves_slot", "complete", "trades", "last_trade_slot",
        "dev_sold", "entries", "cool_until",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = None        # CreateEvent slot, when seen
        self.first_seen = slot
        self.creator = None
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.reserves_slot = slot
        self.complete = False
        self.trades = []           # (slot, is_buy, sol_lamports, user, price)
        self.last_trade_slot = slot
        self.dev_sold = False
        self.entries = 0
        self.cool_until = -1

    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


class Holding:
    __slots__ = (
        "opened", "peak", "sent", "entry_rq", "last_buy_price",
        "exiting", "filled", "tx_paid", "probe",
    )

    def __init__(self, slot, rq, price, probe):
        self.opened = slot
        self.peak = 0
        self.sent = 0              # buy lamports sent for this position
        self.entry_rq = rq
        self.last_buy_price = price
        self.exiting = False
        self.filled = False
        self.tx_paid = 0           # tx fees of this position's filled buys
        self.probe = probe


class Bot:
    def __init__(self, hello):
        self.hello = hello
        caps = hello.get("caps") or {}
        fees = hello.get("fees") or {}
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)
        self.max_open = int(caps.get("max_open_positions") or 5)
        self.cap_bps = int(caps.get("max_order_bps_of_real_reserve") or 100)
        self.tx = u64(fees.get("base_fee_lamports")) + u64(
            fees.get("priority_fee_lamports"))
        self.curve_fee_bps = int(fees.get("protocol_bps_fallback") or 95) + int(
            fees.get("creator_bps_fallback") or 30)
        self.cash = u64((hello.get("capital") or {}).get("lamports"))
        self.positions = {}        # mint -> (tokens, cost_lamports)
        self.curves = {}           # mint -> Curve, first-seen order
        self.holdings = {}         # mint -> Holding
        self.pending = {}          # client_id -> order dict
        self.next_id = 1
        self.slot = -1
        self.first_slot = None
        self.first_block = None
        self.last_block = None
        self.my_coins = set()      # mints with a filled buy of ours
        self.big_buys = set()      # mints bought for at least 0.01 SOL
        self.round_trips = set()   # big buys later sold by us

    # -- wire helpers ------------------------------------------------------

    def client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def curve_of(self, mint, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, slot)
            self.curves[mint] = curve
        return curve

    def pending_mints(self):
        return {o["mint"] for o in self.pending.values()}

    def has_pending_sell(self, mint):
        return any(o["mint"] == mint and o["side"] == "sell"
                   for o in self.pending.values())

    def free_cash(self, queued):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx
            if order["side"] == "buy":
                free -= order["amount"]
        for order in queued:
            free -= self.tx
            if order["side"] == "buy":
                free -= order["amount"]
        return free

    def committed(self, queued):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        for order in queued:
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def buy_cap(self, mint):
        """Per-reply buy cap with a 3% margin for our own flow shifting it."""
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.cap_bps // BPS * 97 // 100

    def sell_value(self, tokens, vq, vt, rq):
        """Lamports a sale of tokens would net after curve fees and one tx."""
        if tokens <= 0 or vt <= 0:
            return 0
        quote = tokens * vq // (vt + tokens)
        if quote > rq:
            quote = rq
        fee = (quote * self.curve_fee_bps + BPS - 1) // BPS
        return quote - fee - self.tx

    def elapsed_secs(self):
        if self.first_block is not None and self.last_block is not None:
            return self.last_block - self.first_block
        if self.first_slot is not None:
            return (self.slot - self.first_slot) * 2 // 5
        return 0

    # -- batch intake ------------------------------------------------------

    def apply_batch(self, batch):
        self.slot = int(batch.get("slot") or 0)
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills") or []:
            self.apply_fill(fill)
        account = batch.get("account") or {}
        self.cash = u64(account.get("cash_lamports"))
        self.positions = {}
        for pos in account.get("positions") or []:
            tokens = u64(pos.get("token_amount"))
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, u64(pos.get("cost_lamports")))
        traded = []
        for event in batch.get("events") or []:
            block = event.get("block_time")
            if block is not None:
                if self.first_block is None:
                    self.first_block = block
                if self.last_block is None or block > self.last_block:
                    self.last_block = block
            kind = event.get("event")
            mint = event.get("mint")
            slot = int(event.get("slot") or self.slot)
            if kind == "CreateEvent":
                curve = self.curve_of(mint, slot)
                curve.created = slot
                curve.creator = event.get("creator") or event.get("user")
                curve.vq = u64(event.get("virtual_quote_reserves"))
                curve.vt = u64(event.get("virtual_token_reserves"))
                curve.rq = 0
                curve.reserves_slot = slot
                curve.last_trade_slot = slot
            elif kind == "TradeEvent":
                curve = self.curve_of(mint, slot)
                if curve.creator is None:
                    curve.creator = event.get("creator")
                curve.vq = u64(event.get("virtual_quote_reserves"))
                curve.vt = u64(event.get("virtual_token_reserves"))
                curve.rq = u64(event.get("real_quote_reserves"))
                curve.reserves_slot = slot
                curve.last_trade_slot = slot
                sol = u64(event.get("sol_amount"))
                is_buy = bool(event.get("is_buy"))
                user = event.get("user") or ""
                curve.trades.append((slot, is_buy, sol, user, curve.price()))
                if not is_buy and curve.creator is not None and user == curve.creator:
                    curve.dev_sold = True
                if mint not in traded:
                    traded.append(mint)
            elif kind == "CompleteEvent":
                self.curve_of(mint, slot).complete = True
        marks = {}
        for mark in batch.get("marks") or []:
            mint = mark.get("mint")
            marks[mint] = mark
            curve = self.curve_of(mint, int(mark.get("slot") or self.slot))
            if int(mark.get("slot") or 0) >= curve.reserves_slot:
                curve.vq = u64(mark.get("virtual_quote_reserves"))
                curve.vt = u64(mark.get("virtual_token_reserves"))
                curve.rq = u64(mark.get("real_quote_reserves"))
                curve.reserves_slot = int(mark.get("slot") or self.slot)
        for mint in traded:
            trades = self.curves[mint].trades
            cut = 0
            while cut < len(trades) and trades[cut][0] <= self.slot - 400:
                cut += 1
            if cut:
                del trades[:cut]
            if len(trades) > 240:
                del trades[: len(trades) - 240]
        self.reconcile()
        return traded, marks

    def apply_fill(self, fill):
        cid = fill.get("client_id") or ""
        mint = fill.get("mint")
        order = self.pending.pop(cid, None)
        if cid.startswith("_"):
            self.holdings.pop(mint, None)
            return
        status = fill.get("status")
        holding = self.holdings.get(mint)
        if status == "filled":
            if fill.get("side") == "buy":
                self.my_coins.add(mint)
                if order is not None and order["amount"] >= 10_000_000:
                    self.big_buys.add(mint)
                if holding is not None:
                    holding.filled = True
                    holding.tx_paid += u64(fill.get("tx_fee_lamports"))
            elif fill.get("side") == "sell" and mint in self.big_buys:
                self.round_trips.add(mint)
        elif holding is not None:
            if fill.get("side") == "sell":
                holding.exiting = False    # the exit did not land: retry it
            elif order is not None:
                holding.sent -= order["amount"]

    def reconcile(self):
        pending = self.pending_mints()
        for mint in list(self.holdings):
            if mint not in self.positions and mint not in pending:
                holding = self.holdings.pop(mint)
                curve = self.curves.get(mint)
                if curve is not None:
                    if holding.filled:
                        curve.cool_until = self.slot + COOLDOWN
                    elif curve.entries > 0:
                        curve.entries -= 1   # the opening buy never landed
        for mint in self.positions:
            if mint not in self.holdings:
                curve = self.curves.get(mint)
                price = curve.price() if curve is not None else 0.0
                rq = curve.rq if curve is not None else 0
                self.holdings[mint] = Holding(self.slot, rq, price, False)
                self.holdings[mint].filled = True

    # -- signals -----------------------------------------------------------

    def flow(self, curve, window):
        net = 0
        for slot, is_buy, sol, _user, _price in reversed(curve.trades):
            if slot <= self.slot - window:
                break
            net += sol if is_buy else -sol
        return net

    def entry_signal(self, curve):
        """Score for a fresh entry, or None when the setup is not strong."""
        now = self.slot
        if curve.complete or curve.dev_sold:
            return None
        if curve.rq < MIN_RQ or curve.rq > MAX_RQ:
            return None
        born = curve.created if curve.created is not None else curve.first_seen
        if now - born < MIN_AGE:
            return None
        if curve.created is None and len(curve.trades) < 15:
            return None
        if now - curve.last_trade_slot > 5:
            return None
        start = now - WINDOW
        mid = now - WINDOW // 2
        buy_sol = 0
        sell_sol = 0
        buys = 0
        net_old = 0
        net_new = 0
        start_price = -1.0
        high = 0.0
        last = 0.0
        by_user = {}
        for slot, is_buy, sol, user, price in curve.trades:
            if slot <= start:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                by_user[user] = by_user.get(user, 0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
            return None
        net = buy_sol - sell_sol
        if net < MIN_NET or sell_sol > buy_sol * MAX_SELL_SHARE:
            return None
        if start_price <= 0 or last <= 0:
            return None
        up = last / start_price - 1.0
        if up < MIN_UP or up > MAX_UP or last < high * NEAR_HIGH:
            return None
        if net_new <= 0 or net_new < ACCEL * net_old:
            return None
        top = max(by_user.values()) if by_user else 0
        if buy_sol > 0 and top > MAX_TOP_SHARE * buy_sol:
            return None
        # Prefer deeper reserves (nearer completion), broader buying and
        # stronger inflow when position slots are scarce.
        return net / LAMPORTS + 0.02 * (curve.rq / LAMPORTS) + 0.15 * len(by_user) + up

    # -- decisions ---------------------------------------------------------

    def decide(self, traded, marks):
        orders = []
        now = self.slot
        elapsed = self.elapsed_secs()
        slot_elapsed = now - (self.first_slot or now)
        flatten = elapsed > FLATTEN_SECS or slot_elapsed > FLATTEN_SLOTS
        stop_entries = (
            flatten or elapsed > STOP_ENTRIES_SECS
            or slot_elapsed > STOP_ENTRIES_SLOTS
        )

        def queue(order):
            if len(orders) < self.max_orders:
                orders.append(order)
                return True
            return False

        def buy(mint, amount, slip):
            return queue({
                "side": "buy", "client_id": self.client_id(), "mint": mint,
                "quote_lamports": str(amount), "max_slippage_bps": slip,
                "amount": amount,
            })

        def sell(mint, tokens):
            return queue({
                "side": "sell", "client_id": self.client_id(), "mint": mint,
                "token_amount": str(tokens), "max_slippage_bps": SELL_SLIP,
                "amount": 0,
            })

        # Exits first: probes leave at once, main positions on their rules.
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            holding = self.holdings.get(mint)
            if curve is None or curve.complete or holding is None:
                continue
            if self.has_pending_sell(mint):
                continue
            mark = marks.get(mint)
            if mark is not None:
                vq = u64(mark.get("virtual_quote_reserves"))
                vt = u64(mark.get("virtual_token_reserves"))
                rq = u64(mark.get("real_quote_reserves"))
            else:
                vq, vt, rq = curve.vq, curve.vt, curve.rq
            value = self.sell_value(tokens, vq, vt, rq)
            basis = cost + holding.tx_paid
            if value > holding.peak:
                holding.peak = value
            leave = flatten or holding.probe
            if not leave and basis > 0:
                if value < basis * STOP:
                    leave = True
                elif value >= basis * TAKE_PROFIT:
                    leave = True
                elif holding.peak >= basis * TRAIL_ARM and value < holding.peak * TRAIL:
                    leave = True
                elif self.flow(curve, FADE_WINDOW) < -FADE_NET and value < basis * 1.03:
                    leave = True
                elif rq < holding.entry_rq * RQ_DROP and value < basis:
                    leave = True
            if not leave and curve.dev_sold:
                leave = True
            if not leave and now - curve.last_trade_slot >= STALE:
                leave = True
            if not leave and now - holding.opened >= MAX_HOLD:
                leave = True
            if leave and sell(mint, tokens):
                holding.exiting = True

        if flatten:
            return orders

        exposure = sum(h.sent for h in self.holdings.values() if not h.probe)

        # Adds: only into strength, while flow still comes in.
        if not stop_entries:
            for mint in sorted(self.holdings):
                holding = self.holdings[mint]
                if holding.probe or holding.exiting or not holding.filled:
                    continue
                if mint not in self.positions or mint in self.pending_mints():
                    continue
                if holding.sent >= STAKE - MIN_BUY:
                    continue
                curve = self.curves.get(mint)
                if curve is None or curve.complete or curve.rq > MAX_RQ:
                    continue
                if curve.price() < holding.last_buy_price * 0.995:
                    continue
                if self.flow(curve, WINDOW) < 200_000_000:
                    continue
                amount = min(ADD, STAKE - holding.sent, self.buy_cap(mint),
                             MAX_EXPOSURE - exposure)
                if amount < MIN_BUY or self.free_cash(orders) < amount + self.tx:
                    continue
                if buy(mint, amount, BUY_SLIP):
                    holding.sent += amount
                    holding.last_buy_price = curve.price()
                    exposure += amount

        # Fresh entries on curves that traded this slot, best score first.
        if not stop_entries:
            main_open = sum(1 for h in self.holdings.values() if not h.probe)
            scored = []
            for mint in traded:
                if mint in self.positions or mint in self.holdings:
                    continue
                if mint in self.pending_mints():
                    continue
                curve = self.curves.get(mint)
                if curve is None or curve.entries >= MAX_ENTRIES:
                    continue
                if now < curve.cool_until:
                    continue
                score = self.entry_signal(curve)
                if score is not None:
                    scored.append((-score, mint))
            scored.sort()
            entered = 0
            for _neg, mint in scored:
                if entered >= MAX_NEW_PER_BATCH or main_open >= MAX_MAIN:
                    break
                if self.committed(orders) >= self.max_open:
                    break
                curve = self.curves[mint]
                amount = min(INITIAL, STAKE, self.buy_cap(mint),
                             MAX_EXPOSURE - exposure)
                if amount < MIN_BUY or self.free_cash(orders) < amount + self.tx:
                    continue
                if buy(mint, amount, BUY_SLIP):
                    holding = Holding(now, curve.rq, curve.price(), False)
                    holding.sent = amount
                    self.holdings[mint] = holding
                    curve.entries += 1
                    exposure += amount
                    main_open += 1
                    entered += 1

        # Probes: keep the coin count on pace for the 20-coin bar.
        pace = min(1.0, elapsed / PACE_SECS) if elapsed > 0 else 0.0
        need = int(TARGET_COINS * pace + 0.999)
        probes_open = sum(1 for h in self.holdings.values() if h.probe)
        if probes_open < 1 and len(self.my_coins) < need:
            if self.committed(orders) < self.max_open:
                candidates = []
                for mint in traded:
                    if mint in self.positions or mint in self.holdings:
                        continue
                    if mint in self.pending_mints():
                        continue
                    curve = self.curves.get(mint)
                    if curve is None or curve.complete or curve.rq < PROBE_MIN_RQ:
                        continue
                    if now < curve.cool_until:
                        continue
                    fresh = 0 if mint not in self.my_coins else 1
                    candidates.append((fresh, -curve.rq, mint))
                candidates.sort()
                for _fresh, _neg_rq, mint in candidates:
                    if self.buy_cap(mint) < PROBE:
                        continue
                    if self.free_cash(orders) < PROBE + self.tx:
                        break
                    if buy(mint, PROBE, 2500):
                        holding = Holding(now, self.curves[mint].rq,
                                          self.curves[mint].price(), True)
                        holding.sent = PROBE
                        self.holdings[mint] = holding
                    break
        return orders

    def on_batch(self, batch):
        traded, marks = self.apply_batch(batch)
        try:
            orders = self.decide(traded, marks)
        except Exception:
            orders = []
        wire = []
        for order in orders:
            self.pending[order["client_id"]] = order
            if order["side"] == "buy":
                wire.append({
                    "side": "buy", "client_id": order["client_id"],
                    "mint": order["mint"],
                    "quote_lamports": order["quote_lamports"],
                    "max_slippage_bps": order["max_slippage_bps"],
                })
            else:
                wire.append({
                    "side": "sell", "client_id": order["client_id"],
                    "mint": order["mint"],
                    "token_amount": order["token_amount"],
                    "max_slippage_bps": order["max_slippage_bps"],
                })
        return wire


def main():
    bot = None
    source = sys.stdin.buffer
    while True:
        line = source.readline()
        if not line:
            return 1
        if not line.strip():
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                return 1
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                return 1
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return 0
        else:
            return 1


if __name__ == "__main__":
    sys.exit(main())
