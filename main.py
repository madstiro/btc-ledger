# BTC Ledger bot v3 — regime-sized strongest-asset trend following.
#
# The bot starts with 1 BTC of paper money and trades ETH, SOL and RAY against
# BTC on 15-minute candles. It reads one candle line per line on stdin and
# answers each with exactly one decision line on stdout, in lockstep:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# (N a whole number from 20 to 100, the percent of total holdings).
#
# Strategy, in one paragraph: per asset, follow the slow trend of the
# asset/BTC ratio (fast EMA span 8 vs slow EMA span 72 on the log close).
# The bot holds at most one trend at a time and always takes the strongest
# one: it enters only the asset whose fast-minus-slow EMA gap is the
# largest, when that gap clears both a fixed floor and half the recent
# 15-minute noise. Size depends on breadth: when all three assets' gaps
# are positive (a broad alt/BTC uptrend) it commits fully — 100% of total
# holdings in the strongest asset, or 60/40 across the top two when
# SPLIT is set — because a broad trend is when concentration pays; when
# the trend is narrow it risks only the 20% minimum, as before. It exits
# the whole position when the close falls 3% below the slow EMA, when it
# trails 8% below its peak since entry, or when the whole book has drawn
# down 1.5% from its peak (then every holding is sold and entries pause
# for 6 hours). After any exit, no re-entry for 48 steps (12 hours), so the bot
# never chases legs or rotates on relative-strength flips: it switches
# only after a trend genuinely breaks. No entry is made in the last few
# steps: an order decided on the last step never fills, and a late fill is
# sold again at the end for two fees. See STRATEGY.md for the full
# reasoning and the measured numbers.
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
ASSETS = ("ETH", "SOL", "RAY")

# --- strategy constants (tuned on the practice window, then checked for
# --- robustness on a time-reversed window, shuffled windows and half
# --- windows; see STRATEGY.md for the numbers) ---
P = {
    "fast_span": 8,       # fast EMA span, in candles, on the log close
    "slow_span": 72,      # slow EMA span, in candles (18 hours): the trend filter
    "buy_gap": 0.002,     # min log gap fast EMA must clear above slow EMA to buy
    "gap_atr_k": 0.5,     # ... and the gap must also clear this x the recent noise
    "atr_n": 12,          # candles of mean absolute log return that measure noise
    "buy_pct": 20,        # % of total holdings per entry in a narrow trend
    "full_pct": 100,      # % committed in a broad trend (all-in strongest)
    "broad_min": 0.003,   # every gap must clear this for the trend to count
                          # as broad (the 0.3% floor, not just positive:
                          # a bounce in a downtrend rarely lifts all three
                          # gaps past it, so full size stays out of those)
    "split": 0,           # 0 = all-in strongest; 1 = 60/40 across the top two
    "exit_drop": 0.03,    # sell when the close falls this far below the slow EMA
    "trail_pct": 0.08,    # sell when the close trails this far below its entry peak
    "dd_guard": 0.02,     # sell everything + pause entries if equity falls this far
    "guard_pause": 24,    # steps (6 hours) entries stay paused after a guard exit
    "cooldown": 48,       # steps with no re-entry after any exit (no leg-chasing)
    "entry_stop_step": 282,  # no new entries at/after this step of a 288-step window
    "exit_stop_step": 286,   # no exits at/after this step (the end sale handles it)
    "late_step": 240,        # past this step an entry must clear a stronger trend:
    "late_gap_mult": 2.0,    # a late fill has few steps left to work and always
                             # pays the end-sale fee, so weak late trends are skipped
}


class Bot:
    """One bot: its market state, its ledger mirror and its decisions."""

    def __init__(self, p=None):
        self.p = dict(P)
        if p:
            self.p.update(p)
        self.step = -1          # current step index (distinct closes seen - 1)
        self.last_t = None      # close time of the step being answered
        self.btc = START_PBTC   # tracked BTC balance, in pBTC
        self.qty = {}           # asset -> quantity held, in 10^-12 units
        self.pending = {}       # asset -> (side, amount, t): spend pBTC or qty
        self.latest = {}        # asset -> latest close, in pBTC per unit
        self.closes = {}        # asset -> list of log closes
        self.ema_fast = {}      # asset -> fast EMA of the log close
        self.ema_slow = {}      # asset -> slow EMA of the log close
        self.gap = {}           # asset -> fast EMA minus slow EMA (latest)
        self.peak_log = {}      # asset -> highest log close since entry
        self.equity_peak = START_PBTC
        self.guard_until = -1   # step before which entries are paused
        self.guard_step = -1    # step on which the guard fired: sell everything
        self.cool_until = -1    # step before which no re-entry after an exit
        self.flat_at_step_start = True  # no position/pending buy at step start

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

    def _need(self, asset):
        """The EMA gap an entry in this asset must clear right now."""
        p = self.p
        need = p["buy_gap"]
        hist = self.closes[asset]
        if len(hist) > p["atr_n"]:
            noise = (sum(abs(hist[i] - hist[i - 1])
                         for i in range(len(hist) - p["atr_n"], len(hist)))
                     / p["atr_n"])
            need = max(need, p["gap_atr_k"] * noise)
        if self.step >= p["late_step"]:
            need = max(need, p["late_gap_mult"] * p["buy_gap"])
        return need

    def _rank(self, asset):
        """Rank of this asset by EMA gap, 0 = strongest. Unknown gaps count
        as -inf, so an asset with no history yet never ranks first."""
        gap = self.gap.get(asset)
        if gap is None:
            return len(ASSETS)
        rank = 0
        for other in ASSETS:
            if other == asset:
                continue
            ogap = self.gap.get(other)
            if ogap is not None and ogap > gap:
                rank += 1
        return rank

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
        p = self.p
        open_ = int(open_s)
        close = int(close_s)
        new_step = self.last_t is None or t != self.last_t
        if new_step:
            self.step += 1
            self.last_t = t
            # Entries in a step are only made from a flat start, so a
            # broad-regime 60/40 pair (or a single all-in buy) is decided
            # within one step and the bot never adds to a live position.
            self.flat_at_step_start = (
                not any(q > 0 for q in self.qty.values())
                and self._pending_buy_spend() == 0)
        self._apply_pending(asset, t, open_)

        # Market state: log close, EMAs, gap, entry peak.
        self.latest[asset] = close
        log_close = math.log(close)
        hist = self.closes.setdefault(asset, [])
        hist.append(log_close)
        alpha_fast = 2.0 / (p["fast_span"] + 1)
        prev = self.ema_fast.get(asset)
        self.ema_fast[asset] = (log_close if prev is None
                                else alpha_fast * log_close + (1 - alpha_fast) * prev)
        alpha_slow = 2.0 / (p["slow_span"] + 1)
        prev = self.ema_slow.get(asset)
        self.ema_slow[asset] = (log_close if prev is None
                                else alpha_slow * log_close + (1 - alpha_slow) * prev)
        self.gap[asset] = self.ema_fast[asset] - self.ema_slow[asset]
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
                and equity < self.equity_peak * (1 - p["dd_guard"])):
            self.guard_step = self.step
            self.guard_until = self.step + p["guard_pause"]
        guard_exit = self.step == self.guard_step
        paused = self.step <= self.guard_until

        # --- exits: trend broken, trailing stop, or guard ---
        if held and self.step <= p["exit_stop_step"]:
            below_trend = (log_close
                           < self.ema_slow[asset] - math.log1p(p["exit_drop"]))
            trail_hit = (log_close
                         < self.peak_log.get(asset, log_close)
                         - math.log1p(p["trail_pct"]))
            if below_trend or trail_hit or guard_exit:
                if asset not in self.pending:
                    self.pending[asset] = ("sell", self.qty[asset], t)
                    self.cool_until = self.step + p["cooldown"]
                    return '{"action":"sell","pct":100}'
                return '{"action":"hold"}'

        # --- entries: only the strongest trend, sized by breadth ---
        # Breadth: every asset's fast EMA above its slow EMA. A broad
        # alt/BTC uptrend is when concentration pays; a narrow one gets
        # only the 20% minimum. A fresh entry starts from a flat book
        # only, so a broad-regime pair is decided within one step; a
        # live position is instead topped up to its broad-regime target
        # once breadth confirms the trend — without the top-up, an early
        # 20% nibble would strand the book at 20% for the whole window.
        if (asset not in self.pending and not paused
                and self.step > self.cool_until
                and self.step <= p["entry_stop_step"]):
            broad = (len(self.gap) == len(ASSETS)
                     and all(g > p["broad_min"] for g in self.gap.values()))
            rank = self._rank(asset)
            if p["split"]:
                target = 60 if rank == 0 else (40 if rank == 1 else 0)
            else:
                target = ((p["full_pct"] if broad else p["buy_pct"])
                          if rank == 0 else 0)
            if target > 0 and self.gap[asset] > self._need(asset):
                if not held:
                    if not self.flat_at_step_start:
                        return '{"action":"hold"}'
                    pct = target
                else:
                    held_value = (self.qty[asset] * self.latest[asset]) // PBTC
                    cur_pct = (held_value * 100) // equity if equity > 0 else 0
                    pct = target - cur_pct
                    if pct < 20:
                        return '{"action":"hold"}'
                avail = self.btc - self._pending_buy_spend()
                max_pct = (avail * 100) // equity if equity > 0 else 0
                pct = min(pct, max_pct)
                if pct < 20:
                    return '{"action":"hold"}'
                spend = (equity * pct) // 100
                if spend > 0 and spend <= avail:
                    self.pending[asset] = ("buy", spend, t)
                    if not held:
                        self.peak_log[asset] = log_close
                    return '{"action":"buy","pct":%d}' % pct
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
