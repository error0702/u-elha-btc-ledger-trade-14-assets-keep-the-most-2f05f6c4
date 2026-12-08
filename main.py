# VoidForge BTC-ledger bot: EMA trend following with a drawdown guard.
#
# Python 3.13, standard library only, single file. It reads 15-minute candles
# quoted in BTC off stdin (agent-fun/btc-ledger/v1) and answers each line with
# exactly one JSON decision before the next line is read:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# Prices arrive as decimal integer strings in pBTC (10^-12 BTC) per whole
# unit; volume is always "0" and is ignored.
#
# How it decides (see STRATEGY.md for the full write-up):
#   * Per asset it tracks a fast EMA (6 candles) and a slow EMA (24 candles)
#     over closes, plus the 8-candle return and the 48-candle trailing peak.
#   * It buys 40% of total holdings when the fast EMA sits above the slow
#     EMA, the close sits above the fast EMA, and the last 8 candles gained
#     more than 1%: a trend that has actually started moving, not noise.
#     A buy is capped by the BTC balance left after buys already waiting to
#     fill, and skipped when the affordable size drops under the 20% minimum.
#   * It sells everything when the fast EMA crosses back under the slow EMA,
#     when the 8-candle return drops under -3%, when the close falls more
#     than 6% under its 48-candle peak, or when total holdings fall more
#     than 5% under their peak (the drawdown guard). After a sell it waits
#     8 candles before re-entering the same asset, so a choppy market cannot
#     make it churn: every round trip pays 0.3% each way.
#   * It mirrors its own ledger (BTC balance, positions, orders waiting to
#     fill) from the candles it has seen, because an order fills at the open
#     of the asset's next candle and total holdings are needed to size buys.
#
# Fully deterministic: no randomness, no clock, no network, no file reads.
# Every price comparison uses exact integers; the EMAs are plain floats
# updated the same way on every run, so two runs decide identically.

import json
import sys

STEP_MS = 15 * 60_000
START_PBTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
FEE_BPS = 30

FAST_N = 6            # fast EMA length, in candles
SLOW_N = 24           # slow EMA length, in candles
MOM_K = 8             # momentum window, in candles
MOM_ENTRY = 0.010     # buy only if the last MOM_K candles gained > 1%
MOM_EXIT = -0.030     # sell if the last MOM_K candles lost > 3%
BUY_PCT = 40          # buy this percent of total holdings per entry
TRAIL_WIN = 48        # trailing-peak window, in candles
TRAIL_DROP = 0.06     # sell if close falls > 6% under the trailing peak
COOL_STEPS = 8        # candles to wait before re-entering after a sell
GUARD_DROP = 0.05     # sell all if holdings fall > 5% under their peak
HISTORY = 96          # closes kept per asset (covers every window above)

HOLD = {"action": "hold"}


def _value(qty, price):
    """pBTC value of qty (in 10^-12 units) at price pBTC per whole unit."""
    return (qty * price) // QTY_PER_UNIT


def _after_fee(amount):
    return (amount * (10000 - FEE_BPS)) // 10000


class AssetState:
    """One asset's price history, trend state and ledger mirror."""

    def __init__(self):
        self.closes = []        # recent closes, oldest first, ints
        self.ema_fast = None    # float EMA over closes
        self.ema_slow = None
        self.holding = False    # a filled buy is open (per the mirror)
        self.pending = None     # (side, t) of an order waiting to fill
        self.cool = 0           # steps left before a new entry is allowed
        self.qty = 0            # position, in 10^-12 units
        self.pending_buy_spend = 0
        self.pending_sell_qty = 0

    def resolve_pending(self, t, open_price, bot):
        """Apply the fill of the order decided on this asset's previous line.
        It filled at this candle's open when this is the very next step; a
        later line means the asset had no candle at the next step and the
        order was rejected."""
        if self.pending is None:
            return
        side, decided_t = self.pending
        self.pending = None
        if t != decided_t + STEP_MS:
            # Rejected (no candle at the next step): nothing changes, and a
            # buy that never filled frees its reserved BTC.
            self.pending_buy_spend = 0
            self.pending_sell_qty = 0
            return
        if side == "buy":
            spend = self.pending_buy_spend
            self.pending_buy_spend = 0
            qty = (_after_fee(spend) * QTY_PER_UNIT) // open_price
            if qty > 0:
                bot.balance -= spend
                self.qty += qty
                self.holding = True
        else:
            qty = self.pending_sell_qty
            self.pending_sell_qty = 0
            if qty > 0:
                bot.balance += _after_fee(_value(qty, open_price))
                self.qty -= qty
                self.holding = False


class Bot:
    def __init__(self):
        self.balance = START_PBTC
        self.assets = {}
        self.latest_close = {}
        self.equity_peak = START_PBTC

    def state(self, asset):
        return self.assets.setdefault(asset, AssetState())

    def total_holdings(self):
        total = self.balance
        for asset, st in self.assets.items():
            if st.qty and asset in self.latest_close:
                total += _value(st.qty, self.latest_close[asset])
        return total

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_price, close = int(open_s), int(close_s)
        if open_price <= 0 or close <= 0:
            return HOLD

        st = self.state(asset)
        st.resolve_pending(t, open_price, self)
        self.latest_close[asset] = close

        # Trend state from this close.
        st.closes.append(close)
        if len(st.closes) > HISTORY:
            st.closes.pop(0)
        if st.ema_fast is None:
            st.ema_fast = float(close)
            st.ema_slow = float(close)
        else:
            af = 2.0 / (FAST_N + 1)
            st.ema_fast = af * close + (1.0 - af) * st.ema_fast
            a_s = 2.0 / (SLOW_N + 1)
            st.ema_slow = a_s * close + (1.0 - a_s) * st.ema_slow
        if st.cool > 0:
            st.cool -= 1

        total = self.total_holdings()
        if total > self.equity_peak:
            self.equity_peak = total

        n = len(st.closes)
        if n < SLOW_N + 2:
            return HOLD
        mom = (close / st.closes[-1 - MOM_K] - 1.0) if n > MOM_K else 0.0
        peak = max(st.closes[-TRAIL_WIN:])
        drop_from_peak = close / peak - 1.0

        if st.holding:
            guard_hit = total < self.equity_peak * (1.0 - GUARD_DROP)
            exit_signal = (
                st.ema_fast < st.ema_slow
                or mom < MOM_EXIT
                or drop_from_peak < -TRAIL_DROP
                or guard_hit
            )
            if not exit_signal:
                return HOLD
            want = total  # sell 100% of total holdings
            qty = (want * QTY_PER_UNIT) // close
            avail = st.qty - st.pending_sell_qty
            if avail <= 0:
                return HOLD
            if qty >= avail:
                qty = avail
            if qty <= 0:
                return HOLD
            st.pending = ("sell", t)
            st.pending_sell_qty = qty
            st.cool = COOL_STEPS
            return {"action": "sell", "pct": 100}

        # Not holding: enter only on a confirmed uptrend, and only after the
        # post-sell cooldown has run out.
        if st.cool > 0:
            return HOLD
        uptrend = (
            st.ema_fast > st.ema_slow
            and close > st.ema_fast
            and mom > MOM_ENTRY
        )
        if not uptrend:
            return HOLD
        reserved = sum(
            s.pending_buy_spend for s in self.assets.values()
        )
        spend = (total * BUY_PCT) // 100
        if spend > self.balance - reserved:
            pct = (self.balance - reserved) * 100 // total if total > 0 else 0
            if pct < 20:
                return HOLD
            spend = (total * pct) // 100
        else:
            pct = BUY_PCT
        st.pending = ("buy", t)
        st.pending_buy_spend = spend
        return {"action": "buy", "pct": pct}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
