# BTC Ledger bot — trend-following, risk-managed, for the btc-ledger/v1 harness.
#
# The bot starts with 1 BTC of paper money and trades ETH, SOL and RAY against
# BTC on 15-minute candles. It reads one candle line per line on stdin and
# answers each with exactly one decision line on stdout, in lockstep:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# (N a whole number from 20 to 100, the percent of total holdings).
#
# Strategy, in one paragraph: per asset, follow the slow trend of the
# asset/BTC ratio. Enter with 20% of total holdings when the fast EMA of the
# log close sits clearly above the slow EMA — clearly meaning the gap beats
# both a fixed floor and half the recent mean absolute 15-minute move, so
# entries do not chase EMA crossings that are just noise. Exit the whole
# position when the close falls 3% below the slow EMA, when it trails 5%
# below its peak since entry, or when the whole book has drawn down 3% from
# its peak (then every holding is sold and entries pause for 6 hours). No
# entry is made in the last few steps: an order decided on the last step
# never fills, and a late fill is sold again at the end for two fees.
# See STRATEGY.md for the full reasoning, including why the sizes are small:
# the score is final BTC times (1 - worst drawdown), so a shallow drawdown
# is worth as much as a bigger final balance.
#
# The bot keeps an exact mirror of its own ledger (BTC balance, quantities,
# pending orders, latest closes) from the lines it has seen and the decisions
# it has made, so it sizes buys off its true total holdings and never asks
# for a buy its BTC balance cannot cover. Fills happen at the next candle's
# open; a pending order is applied when that asset's next line arrives, and
# dropped (rejected, no fill) when the next line jumps past it. Everything
# is computed with integers except the log-price signals, which use plain
# floats: the same input always gives the same decisions, so the two
# graded runs agree. Standard library only, no network, no files, no
# randomness, no environment reads.

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = 10 ** 12

# --- strategy constants (tuned on the practice window, then checked for
# --- robustness on a time-reversed window, shuffled windows and half
# --- windows; see STRATEGY.md for the numbers) ---
FAST_SPAN = 8        # fast EMA span, in candles, on the log close
SLOW_SPAN = 72       # slow EMA span, in candles (18 hours): the trend filter
BUY_GAP = 0.003      # min log gap fast EMA must clear above slow EMA to buy
GAP_ATR_K = 0.5      # ... and the gap must also clear this x the recent noise
ATR_N = 12           # candles of mean absolute log return that measure noise
BUY_PCT = 20         # % of total holdings per entry (the minimum trade size)
EXIT_DROP = 0.03     # sell when the close falls this far below the slow EMA
TRAIL_PCT = 0.05     # sell when the close trails this far below its entry peak
DD_GUARD = 0.03      # sell everything + pause entries if equity falls this far
GUARD_PAUSE = 24     # steps (6 hours) entries stay paused after a guard exit
ENTRY_STOP_STEP = 282  # no new entries at/after this step of a 288-step window
EXIT_STOP_STEP = 286   # no exits at/after this step (the end sale handles it)
LATE_STEP = 240        # past this step an entry must clear a stronger trend:
LATE_GAP_MULT = 2.0    # a late fill has few steps left to work and always
                       # pays the end-sale fee, so weak late trends are skipped


class Bot:
    """One bot: its market state, its ledger mirror and its decisions."""

    def __init__(self):
        self.step = -1          # current step index (distinct closes seen - 1)
        self.last_t = None      # close time of the step being answered
        self.btc = START_PBTC   # tracked BTC balance, in pBTC
        self.qty = {}           # asset -> quantity held, in 10^-12 units
        self.pending = {}       # asset -> (side, amount, t): spend pBTC or qty
        self.latest = {}        # asset -> latest close, in pBTC per unit
        self.closes = {}        # asset -> list of log closes
        self.ema_fast = {}      # asset -> fast EMA of the log close
        self.ema_slow = {}      # asset -> slow EMA of the log close
        self.peak_log = {}      # asset -> highest log close since entry
        self.equity_peak = START_PBTC
        self.guard_until = -1   # step before which entries are paused
        self.guard_step = -1    # step on which the guard fired: sell everything

    # --- the ledger mirror: exactly the replay's rules, from our own data ---
    def _apply_pending(self, asset, t, open_):
        """Apply (or drop) this asset's pending order at this candle's open."""
        pend = self.pending.get(asset)
        if pend is None:
            return
        side, amount, decided_t = pend
        if t == decided_t + STEP_MS:
            if side == "buy":
                qty = ((amount * 9970 // 10000) * PBTC) // open_
                if qty > 0:
                    self.btc -= amount
                    self.qty[asset] = self.qty.get(asset, 0) + qty
            else:
                gross = (amount * open_) // PBTC
                self.btc += gross * 9970 // 10000
                self.qty[asset] = self.qty.get(asset, 0) - amount
        # A later t means the asset had no candle at the next step: the
        # order was rejected and nothing changed.
        del self.pending[asset]

    def _equity(self):
        """Total holdings: BTC plus every position at its latest close."""
        total = self.btc
        for asset, qty in self.qty.items():
            if qty > 0 and asset in self.latest:
                total += (qty * self.latest[asset]) // PBTC
        return total

    def _pending_buy_spend(self):
        return sum(amount for side, amount, _ in self.pending.values()
                   if side == "buy")

    def decide(self, line):
        """The decision for one candle line. Anything unreadable is a hold,
        so the bot stays in lockstep whatever comes."""
        try:
            candle = json.loads(line)
        except (ValueError, RecursionError):
            return '{"action":"hold"}'
        if not isinstance(candle, dict):
            return '{"action":"hold"}'
        asset, t = candle.get("asset"), candle.get("t")
        open_s, close_s = candle.get("open"), candle.get("close")
        if (not isinstance(asset, str) or type(t) is not int
                or not isinstance(open_s, str) or not open_s.isdigit()
                or not isinstance(close_s, str) or not close_s.isdigit()):
            return '{"action":"hold"}'
        open_ = int(open_s)
        close = int(close_s)
        new_step = self.last_t is None or t != self.last_t
        if new_step:
            self.step += 1
            self.last_t = t
        self._apply_pending(asset, t, open_)

        # Market state: log close, EMAs, entry peak, noise measure.
        self.latest[asset] = close
        log_close = math.log(close)
        hist = self.closes.setdefault(asset, [])
        hist.append(log_close)
        alpha_fast = 2.0 / (FAST_SPAN + 1)
        prev = self.ema_fast.get(asset)
        self.ema_fast[asset] = (log_close if prev is None
                                else alpha_fast * log_close + (1 - alpha_fast) * prev)
        alpha_slow = 2.0 / (SLOW_SPAN + 1)
        prev = self.ema_slow.get(asset)
        self.ema_slow[asset] = (log_close if prev is None
                                else alpha_slow * log_close + (1 - alpha_slow) * prev)
        held = self.qty.get(asset, 0) > 0
        if held and log_close > self.peak_log.get(asset, log_close):
            self.peak_log[asset] = log_close

        # Equity and the drawdown guard. On trigger, every holding is sold
        # during this step (all three assets get a line this step) and
        # entries pause. The peak is re-based only once the step advances
        # past the trigger step, so every asset still sees the trigger.
        equity = self._equity()
        if new_step and self.guard_step >= 0 and self.step > self.guard_step:
            self.equity_peak = equity
            self.guard_step = -1
        elif equity > self.equity_peak:
            self.equity_peak = equity
        if (self.guard_step < 0
                and equity < self.equity_peak * (1 - DD_GUARD)):
            self.guard_step = self.step
            self.guard_until = self.step + GUARD_PAUSE
        guard_exit = self.step == self.guard_step
        paused = self.step <= self.guard_until

        # --- exits: trend broken, trailing stop, or guard ---
        if held and self.step <= EXIT_STOP_STEP:
            below_trend = (log_close
                           < self.ema_slow[asset] - math.log1p(EXIT_DROP))
            trail_hit = (log_close
                         < self.peak_log.get(asset, log_close)
                         - math.log1p(TRAIL_PCT))
            if below_trend or trail_hit or guard_exit:
                if asset not in self.pending:
                    self.pending[asset] = ("sell", self.qty[asset], t)
                    return '{"action":"sell","pct":100}'
                return '{"action":"hold"}'

        # --- entries: a clear slow uptrend, sized off true total holdings ---
        if (not held and asset not in self.pending and not paused
                and self.step <= ENTRY_STOP_STEP):
            gap = self.ema_fast[asset] - self.ema_slow[asset]
            need = BUY_GAP
            if len(hist) > ATR_N:
                noise = (sum(abs(hist[i] - hist[i - 1])
                             for i in range(len(hist) - ATR_N, len(hist)))
                         / ATR_N)
                need = max(need, GAP_ATR_K * noise)
            if self.step >= LATE_STEP:
                need = max(need, LATE_GAP_MULT * BUY_GAP)
            if gap > need:
                spend = (equity * BUY_PCT) // 100
                if spend > 0 and spend <= self.btc - self._pending_buy_spend():
                    self.pending[asset] = ("buy", spend, t)
                    self.peak_log[asset] = log_close
                    return '{"action":"buy","pct":%d}' % BUY_PCT
        return '{"action":"hold"}'


def main():
    """Answer every line on stdin with one decision line on stdout, flushed
    at once, until end of input."""
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(bot.decide(line) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
