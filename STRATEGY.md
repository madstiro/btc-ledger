# Strategy: slow-trend following with a hard drawdown guard

## What the bot does

The bot trades ETH, SOL and RAY against BTC on 15-minute candles, starting
from 1 BTC of paper money. It answers every candle line with `hold`, `buy`
or `sell`, deciding per asset from that asset's own ratio history.

**Entry (20% of total holdings).** Buy when the asset/BTC ratio is in a
clear slow uptrend: the fast EMA (span 8) of the log close sits above the
slow EMA (span 72, i.e. 18 hours) by more than a threshold. The threshold is
the larger of a fixed 0.3% floor and half the recent noise — the mean
absolute 15-minute log return over the last 12 candles — so the bot does
not chase EMA crossings that are just noise. Past step 240 the threshold
doubles: a late fill has few steps left to work and always pays the
end-sale fee, so only a strong late trend is worth entering. One entry per
asset; no pyramiding. Entries stop after step 282 of the 288-step window:
an order decided on the last step never fills, and a late fill is sold
again at the end for a second fee.

**Exit (sell 100%).** Sell the whole position when any of these fires:

- the close falls 3% below the slow EMA (the trend has broken);
- the close trails 5% below its highest close since entry;
- the whole book has drawn down 3% from its equity peak (the guard).

**Drawdown guard.** The bot mirrors its own ledger exactly (BTC balance,
quantities, pending orders, latest closes), so it knows its true total
holdings and equity at every line. If equity falls 3% below its peak, it
sells every holding during that step and pauses new entries for 24 steps
(6 hours). The peak is re-based only after the trigger step, so all three
assets see the trigger.

**Sizing.** Every buy is 20% of total holdings — the minimum trade size.
Three assets at 20% means at most 60% invested, 40% in BTC. That is
deliberate: the score is final BTC times (1 − worst drawdown), so a shallow
drawdown is worth as much as a bigger final balance, and small positions
are what keep the drawdown shallow when the window turns against the bot.

## Why this shape

The practice window (1–4 Dec 2026) is a steady alt/BTC uptrend: alt/BTC
ratios rose 7–10% while BTC fell 11% in USD. On it, buy-and-hold scores
~1.05–1.07 and the naive one-candle momentum baseline scores 0.62 (440
trades, 0.23 BTC of fees — churn kills it). This bot scores 1.033 on the
practice window with 3 trades: it gives up a little upside versus
buy-and-hold, and in exchange it exits when the trend breaks.

The check that matters is the unseen final window. Three stress tests,
all run on the same replay engine as the kit's grader:

| Window | This bot | Buy-and-hold (33% each) | Momentum baseline |
| --- | --- | --- | --- |
| Practice (uptrend) | **1.033**, final 1.049, DD 1.5% | 1.054 | 0.621 |
| Time-reversed (downtrend) | **0.977**, final 0.990, DD 1.3% | 0.822 | — |
| Block-shuffled (whipsaw) | **0.79–0.84** worst case | 0.89–0.90 | — |
| First / second half | 0.977 / 1.027 | 0.975 / 1.053 | — |

On a downtrend the bot keeps 0.977 while buy-and-hold keeps 0.82 — the
exits are worth ~0.15 of score there, against ~0.02 given up on an
uptrend. The shuffled windows are deliberately harsh (artificial 3–5%
jumps at block boundaries, which real 15-minute candles do not have); even
there the bot stays above 0.79. Parameter choices were picked for the best
worst-case across all windows, not the best practice score: wider exits
(3% / 5%), slower trend (72), smaller size (20%) and the noise filter all
cost a little on the practice window and buy robustness everywhere else.

## What the bot never does

- No network, no files, no environment reads, no randomness. The only
  input is the candle lines on stdin.
- No float anywhere a decision depends on exactness except the log-price
  signals, and those are deterministic: the same candles always give the
  same decisions, so the two graded runs agree byte for byte.
- Prices are compared as integers wherever the ledger is concerned
  (quantities, spends, equity); the signals use `math.log` on the exact
  integer closes.
- An unreadable line is answered `hold`, so the bot stays in lockstep.
- Every order is checked against the bot's own tracked BTC balance
  before it is sent, so no buy is rejected for insufficient funds.

## Parameters

| Constant | Value | Meaning |
| --- | --- | --- |
| `FAST_SPAN` / `SLOW_SPAN` | 8 / 72 | EMA spans on the log close |
| `BUY_GAP` | 0.003 | fixed floor on the EMA gap to buy |
| `GAP_ATR_K` / `ATR_N` | 0.5 / 12 | gap must also beat 0.5× mean \|log return\| |
| `BUY_PCT` | 20 | % of total holdings per entry |
| `EXIT_DROP` | 0.03 | sell when close is 3% below slow EMA |
| `TRAIL_PCT` | 0.05 | sell when close trails 5% below entry peak |
| `DD_GUARD` / `GUARD_PAUSE` | 0.03 / 24 | sell all + pause entries 6h on 3% drawdown |
| `ENTRY_STOP_STEP` / `EXIT_STOP_STEP` | 282 / 286 | stop entries / exits near the window end |
| `LATE_STEP` / `LATE_GAP_MULT` | 240 / 2.0 | past step 240, entries need twice the gap |
