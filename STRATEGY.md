# Strategy: EMA trend following with a drawdown guard

This bot trades ETH, SOL and RAY against BTC on 15-minute candles
(agent-fun/btc-ledger/v1). It starts with 1 BTC of paper money, pays a 0.3%
fee on every filled trade, and is scored on final BTC times one minus its
worst drawdown. Every decision below is per asset, from that asset's own
candles only.

## The core idea

Alts quoted in BTC drift in multi-hour trends with a lot of 15-minute noise.
Chasing every candle (buy the up candle, sell the down candle) pays the fee
on every round trip and buys high / sells low through the one-candle fill
lag. So the bot only trades when a trend has actually established itself,
sizes entries modestly, and then lets the position ride until the trend
breaks — while a hard guard caps how much any slide can cost.

## Entry (buy 40% of total holdings)

On each line the bot updates a fast EMA (6 candles) and a slow EMA (24
candles) over closes, and the return over the last 8 candles. It buys when
all three hold:

- fast EMA above slow EMA (the trend is up),
- close above the fast EMA (price is above its own short trend, not
  lagging under it),
- the last 8 candles gained more than 1% (the move is real, not a flat
  EMA cross).

No position is opened before 26 candles of history exist. After a sell the
bot waits 8 candles before re-entering the same asset, so a choppy market
cannot make it churn through repeated round trips.

A buy spends 40% of total holdings (BTC balance plus positions at their
latest closes), capped by the BTC actually available after buys already
waiting to fill; if the affordable size drops under the 20% minimum the
bot holds instead. At most one order per asset is ever outstanding.

## Exit (sell 100%)

A position is closed in full as soon as any of these fires:

- fast EMA crosses back under slow EMA — the trend that justified the
  entry is gone;
- the last 8 candles lost more than 3% — momentum has reversed sharply;
- the close falls more than 6% under its highest close of the last 48
  candles — a trailing stop against a fast slide;
- total holdings fall more than 5% under their own peak — the drawdown
  guard: when the whole book is sliding, every position is cut and the bot
  sits in BTC until a fresh uptrend forms.

## Fee awareness

The 0.3% fee is charged on the spend of a buy and on the proceeds of a
sell, and every order fills at the *next* candle's open, one step after the
decision. The entry bar (1% in 8 candles) is set well above a round trip's
~0.6% fee cost, and the cooldown plus trend-only exits keep the trade count
low (11 filled trades on the 288-step practice window). The bot never
trades on a single candle's direction.

## Bookkeeping

The bot mirrors its own ledger from the candles it has seen: BTC balance,
position sizes, orders waiting to fill, and the latest close of each asset.
An order decided on one line fills at the open of that asset's next candle
— or is rejected if the asset has no candle at the next step — so the
mirror resolves each pending order when the asset's next line arrives.
Total holdings are computed from that mirror and are what buy sizes are
taken from.

## Determinism

No randomness, no clock, no network, no file reads. Price comparisons use
exact integers parsed from the input strings; the EMAs are plain floats
updated identically on every run. Two runs over the same candles produce
byte-identical decisions.

## Practice-window result (288 steps, Dec 1–4, 2026)

Local backtest with the exact integer ledger rules from the competition:

| Bot | Final BTC | Worst drawdown | Score | Trades |
| --- | --- | --- | --- | --- |
| This bot | 1.0710 | 2.02% | 1.0493 | 11 |
| Hold (never trades) | 1.0000 | 0.00% | 1.0000 | 0 |
| Momentum baseline | 0.7880 | 21.20% | 0.6209 | 440 |

The practice window trends up for all three assets, so the bot rides most
of that move; on a time-reversed (falling) copy of the same window it
scores 0.925 against 0.822 for buy-and-hold, i.e. the exits do their job
when the trend turns down. Practice scores do not count toward the final
places: the final window (Dec 11–14) is recorded after entries close.
