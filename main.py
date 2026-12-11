#!/usr/bin/env python3
"""BTC Ledger bot: causal cross-sectional momentum rotation vs BTC.

Reads one JSON candle line per asset-step on stdin, answers one JSON
decision line per input. Stdlib only, deterministic, no network.

Design (see STRATEGY.md): stay in BTC by default; rotate into the single
strongest of ETH/SOL/RAY (quoted in BTC) only when multi-horizon momentum
is clearly positive; size by realised volatility; exit on trend break,
trailing stop, or an equity drawdown guard. Score is final BTC times
(1 - worst drawdown), so drawdown control outranks raw return.
"""
import json
import math
import sys

ASSETS = ("ETH", "SOL", "RAY")
START_PBTC = 1_000_000_000_000
SCALE = 10 ** 12

# --- strategy parameters (plateau-chosen, see STRATEGY.md) ---
P = {
    "warmup": 40,          # steps of history before first entry
    "enter_score": 0.012,  # min weighted momentum (log) to enter
    "strong_score": 0.030, # momentum for largest entry
    "exit_r48": -0.005,    # exit if 12h return below this
    "exit_score": -0.008,  # exit if weighted momentum below this
    "stop_mult": 10.0,     # trailing stop = max(stop_min, stop_mult*vol)
    "stop_min": 0.030,
    "dd_guard": 0.025,     # exit all if equity drawdown exceeds this
    "min_hold": 12,        # steps before a non-stop exit is allowed
    "cooldown": 48,        # steps after an exit before re-entry
    "rotate_margin": 0.025,  # challenger must beat held score by this
    "size_cap": 40,        # max pct of E in one position
    "size_cap_strong": 65,  # cap when momentum is very strong
    "profit_lock_gain": 0.04,  # peak gain above entry that tightens stop
    "profit_lock_mult": 5.0,   # tightened stop = max(1.5%, mult*vol)
    "fallback_step": 180,  # guarantee a filled trade by here
    "last_entry_step": 272,  # no fresh entries after this step
}


def _logret(hist, n):
    if len(hist) <= n:
        return None
    a, b = hist[-1 - n], hist[-1]
    if a <= 0 or b <= 0:
        return None
    return math.log(b / a)


def _vol(hist, n=48):
    """Stdev of 1-step log returns over the last n steps."""
    h = hist[-(n + 1):]
    if len(h) < 9:
        return None
    rets = [math.log(h[i + 1] / h[i]) for i in range(len(h) - 1)
            if h[i] > 0 and h[i + 1] > 0]
    if len(rets) < 8:
        return None
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Strategy:
    def __init__(self, params=None):
        self.p = dict(P)
        if params:
            self.p.update(params)
        self.hist = {a: [] for a in ASSETS}       # closes, pBTC
        self.latest = {}                          # asset -> latest close
        self.cash = START_PBTC                    # pBTC (approx mirror)
        self.pos = {a: 0 for a in ASSETS}         # qty, 1e-12 units
        self.pending = {}                         # asset -> order dict
        self.step = -1                            # current step index
        self.cur_t = None
        self.entry_step = {}                      # asset -> step bought
        self.entry_close = {}                     # asset -> close at entry
        self.peak_close = {}                      # asset -> peak close held
        self.last_exit_step = -10 ** 9
        self.trades_filled = 0
        self.equity_peak = float(START_PBTC)
        self.size_factor = 1.0                    # halved after DD guard

    # ---------- ledger mirror ----------
    def _equity(self):
        e = float(self.cash)
        for a in ASSETS:
            if self.pos[a] and a in self.latest:
                e += self.pos[a] * self.latest[a] / SCALE
        return e

    def _apply_fill(self, asset, open_p):
        """Apply a pending order for `asset` filling at this open."""
        o = self.pending.pop(asset, None)
        if o is None:
            return
        if o["side"] == "buy":
            spend = o["spend"]
            qty = (spend * 9970 // 10000) * SCALE // open_p if open_p > 0 else 0
            if qty > 0 and spend <= self.cash:
                self.cash -= spend
                self.pos[asset] += qty
                self.trades_filled += 1
                if asset not in self.entry_step:
                    self.entry_step[asset] = self.step
                    self.entry_close[asset] = self.latest.get(asset, open_p)
                self.peak_close[asset] = max(
                    self.peak_close.get(asset, 0), self.latest.get(asset, open_p))
        else:
            qty = min(o["qty"], self.pos[asset])
            if qty > 0:
                proceeds = (qty * open_p // SCALE) * 9970 // 10000
                self.cash += proceeds
                self.pos[asset] -= qty
                self.trades_filled += 1
                if self.pos[asset] == 0:
                    self.entry_step.pop(asset, None)
                    self.entry_close.pop(asset, None)
                    self.peak_close.pop(asset, None)
                    self.last_exit_step = self.step

    # ---------- signals ----------
    def _score(self, asset):
        # Slow horizons only: 15m returns mean-revert in these pool
        # recordings, so 4-step momentum is mostly noise. Weights are
        # renormalised over whichever horizons exist yet.
        h = self.hist[asset]
        r16 = _logret(h, 16)
        r48 = _logret(h, 48)
        r96 = _logret(h, 96)
        parts = []
        if r16 is not None:
            parts.append((0.30, r16))
        if r48 is not None:
            parts.append((0.45, r48))
        if r96 is not None:
            parts.append((0.25, r96))
        if not parts:
            return None, r16, r48, r96
        w = sum(x for x, _ in parts)
        score = sum(x * r for x, r in parts) / w
        return score, r16, r48, r96

    def _size_pct(self, asset, score):
        vol = _vol(self.hist[asset]) or 0.004
        # Vol-target with a hard cap: score = F*(1-DD) punishes a deep
        # drawdown as much as it rewards final BTC, so a moderate
        # position in a real trend beats a full position in noise.
        base = 0.0035 / max(vol, 0.0012) * 38.0
        cap = self.p["size_cap"]
        if score >= self.p["strong_score"]:
            base *= 1.4
            cap = self.p["size_cap_strong"]
        pct = int(round(base * self.size_factor))
        return max(20, min(cap, pct))

    def _held(self):
        return [a for a in ASSETS if self.pos[a] > 0]

    def _want_exit(self, asset, score, r16, r48):
        held_steps = self.step - self.entry_step.get(asset, self.step)
        vol = _vol(self.hist[asset]) or 0.004
        stop = max(self.p["stop_min"], self.p["stop_mult"] * vol)
        peak = self.peak_close.get(asset, 0)
        entry = self.entry_close.get(asset, 0)
        if entry > 0 and peak > entry * (1.0 + self.p["profit_lock_gain"]):
            # Giving back a large gain is drawdown from the equity peak;
            # once well in profit, trail tighter to lock most of it in.
            stop = min(stop, max(0.015, self.p["profit_lock_mult"] * vol))
        last = self.latest.get(asset, 0)
        if peak > 0 and last > 0 and last < peak * (1.0 - stop):
            return True  # trailing stop, ignores min_hold
        if held_steps < self.p["min_hold"]:
            return False
        if r48 is not None and r48 < self.p["exit_r48"]:
            return True
        if score is not None and score < self.p["exit_score"]:
            return True
        return False

    # ---------- main decision ----------
    def decide(self, asset, t, open_p, high_p, low_p, close_p):
        if t != self.cur_t:
            self.cur_t = t
            self.step += 1
            # pending orders for assets that get no line this step lapse;
            # we cannot know yet, so they are applied on their line or
            # dropped when a later step starts without them.
            for a in list(self.pending):
                if self.pending[a]["step"] < self.step - 1:
                    self.pending.pop(a, None)
        # fill this asset's pending order at this candle's open
        if asset in self.pending and self.pending[asset]["step"] == self.step - 1:
            self._apply_fill(asset, open_p)
        elif asset in self.pending:
            self.pending.pop(asset, None)

        self.hist[asset].append(close_p)
        self.latest[asset] = close_p
        if self.pos[asset] > 0:
            self.peak_close[asset] = max(self.peak_close.get(asset, 0), close_p)

        equity = self._equity()
        if equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak > 0 else 0.0

        score, r16, r48, r96 = self._score(asset)
        scores = {}
        for a in ASSETS:
            s, _, _, _ = self._score(a)
            if s is not None:
                scores[a] = s
        best = max(scores, key=scores.get) if scores else None

        action = {"action": "hold"}

        # --- exits first ---
        if self.pos[asset] > 0:
            dd_exit = drawdown > self.p["dd_guard"]
            rotate = (
                best is not None and best != asset
                and (score is None or score < 0.0)
                and scores.get(best, -9) - (score if score is not None else -9)
                > self.p["rotate_margin"]
                and scores.get(best, -9) > self.p["enter_score"]
                and self.step - self.entry_step.get(asset, self.step)
                >= self.p["min_hold"]
            )
            if dd_exit or rotate or self._want_exit(asset, score, r16, r48):
                if dd_exit:
                    self.size_factor = max(0.4, self.size_factor * 0.5)
                action = {"action": "sell", "pct": 100}
                e = int(equity)
                qty = (e * SCALE // close_p) if close_p > 0 else self.pos[asset]
                self.pending[asset] = {
                    "side": "sell", "qty": min(qty, self.pos[asset]),
                    "step": self.step}
                return action
            return action  # holding, no add-ons (keeps fee bleed low)

        # --- entries ---
        if self._held() or self.pending:
            return action  # one position at a time; wait for fills/exits
        if self.step < self.p["warmup"]:
            return action
        if self.step - self.last_exit_step < self.p["cooldown"]:
            return action

        want = None
        pct = 20
        if (best == asset and score is not None
                and score > self.p["enter_score"]
                and r16 is not None and r16 > 0
                and (r48 is None or r48 > 0.004)
                and self.step <= self.p["last_entry_step"]):
            want = asset
            pct = self._size_pct(asset, score)
        elif (self.trades_filled == 0
                and self.step >= self.p["fallback_step"]):
            # Guarantee eligibility: one small trade in the least-weak /
            # calmest asset available, then normal exit rules apply.
            # Retries every step until a fill lands (an order lapses if
            # its asset has no candle next step); late in the window any
            # asset that actually sends a line will do.
            calm = min(ASSETS, key=lambda a: (_vol(self.hist[a]) or 9.9))
            pick = best if (best is not None and scores.get(best, -9) > -0.01) else calm
            if self.step >= 260:
                pick = asset
            if asset == pick:
                want = asset
                pct = 20

        if want is not None:
            e = int(equity)
            spend = e * pct // 100
            if spend > 0 and spend <= self.cash:
                self.pending[asset] = {
                    "side": "buy", "spend": spend, "step": self.step}
                action = {"action": "buy", "pct": pct}
        return action


def main():
    strat = Strategy()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            act = strat.decide(
                str(d["asset"]), int(d["t"]),
                int(d["open"]), int(d["high"]), int(d["low"]), int(d["close"]))
        except Exception:
            act = {"action": "hold"}
        out.write(json.dumps(act, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
