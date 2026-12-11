#!/usr/bin/env python3
"""Exact-ledger backtest for the BTC Ledger bot (dev tool, not the entry).

Replicates the harness rules: orders fill at the next candle's open,
0.3% fee both sides, pct of total holdings E, buy rejected if spend
exceeds cash less pending buys, positions force-sold at latest close
with fee, score = floor(F * e_w / peak_w) on the step-close equity curve.
Practice candles (USD x 1e12) are quoted in BTC exactly as RULES.txt
describes: open = assetUSDopen/BTCUSDopen, close likewise, high/low the
widest ratio, widened to include open/close.
"""
import gzip
import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import Strategy, ASSETS, START_PBTC, SCALE  # noqa: E402

KIT = os.path.expanduser(
    "~/workspace/makefun/sprint-kits/"
    "u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4")


def load_steps(kit=KIT):
    raw = {}
    for a in ("BTC",) + ASSETS:
        path = os.path.join(kit, "dataset", "candles", a + ".ndjson.gz")
        rows = [json.loads(x) for x in gzip.open(path, "rt")]
        raw[a] = {r["t"]: r for r in rows}
    steps = []
    for t in sorted(raw["BTC"]):
        b = raw["BTC"][t]
        step = {}
        for a in ASSETS:
            r = raw[a].get(t)
            if r is None:
                continue
            o = int(r["o"]) * SCALE // int(b["o"])
            c = int(r["c"]) * SCALE // int(b["c"])
            h = int(r["h"]) * SCALE // int(b["l"])
            lo = int(r["l"]) * SCALE // int(b["h"])
            step[a] = {"t": t, "open": o, "close": c,
                       "high": max(h, o, c), "low": min(lo, o, c)}
        steps.append(step)
    return steps


def run(steps, decide):
    """decide(asset, t, o, h, l, c) -> action dict. Returns result dict."""
    cash = START_PBTC
    pos = {a: 0 for a in ASSETS}
    latest = {}
    pending = []  # (asset, side, spend_or_qty) in decision order
    trades = 0
    equity_curve = [START_PBTC]

    def total_e():
        e = cash
        for a in ASSETS:
            if pos[a] and a in latest:
                e += pos[a] * latest[a] // SCALE
        return e

    for i, step in enumerate(steps):
        # fills at this step's opens, decision order, before lines
        still = []
        for asset, side, amt in pending:
            if asset not in step:
                continue  # no candle next step: order lapses
            open_p = step[asset]["open"]
            if side == "buy":
                qty = (amt * 9970 // 10000) * SCALE // open_p if open_p else 0
                if qty > 0 and amt <= cash:
                    cash -= amt
                    pos[asset] += qty
                    trades += 1
            else:
                qty = min(amt, pos[asset])
                if qty > 0:
                    cash += (qty * open_p // SCALE) * 9970 // 10000
                    pos[asset] -= qty
                    trades += 1
        pending = still
        for asset in ASSETS:
            if asset not in step:
                continue
            c = step[asset]
            latest[asset] = c["close"]
            act = decide(asset, c["t"], c["open"], c["high"], c["low"],
                         c["close"]) or {"action": "hold"}
            kind, pct = act.get("action"), act.get("pct")
            if kind not in ("buy", "sell") or not isinstance(pct, (int, float)) \
                    or int(pct) != pct or not (20 <= pct <= 100):
                continue
            pct = int(pct)
            e = total_e()
            if kind == "buy":
                spend = e * pct // 100
                pending_buys = sum(x[2] for x in pending if x[1] == "buy")
                if spend <= cash - pending_buys and i < len(steps) - 1:
                    pending.append((asset, "buy", spend))
            else:
                qty = (e * pct // 100) * SCALE // c["close"] if c["close"] else 0
                qty = min(qty, pos[asset])
                if qty > 0 and i < len(steps) - 1:
                    pending.append((asset, "sell", qty))
        equity_curve.append(total_e())

    for a in ASSETS:  # force-close at latest close with fee
        if pos[a] and a in latest:
            cash += (pos[a] * latest[a] // SCALE) * 9970 // 10000
            pos[a] = 0
    final = cash
    equity_curve.append(final)
    peak, worst_ratio, worst_dd = 0, None, 0.0
    e_w = peak_w = None
    for e in equity_curve:
        peak = max(peak, e)
        ratio = e / peak if peak else 1.0
        if worst_ratio is None or ratio < worst_ratio:
            worst_ratio, e_w, peak_w = ratio, e, peak
            worst_dd = 1.0 - ratio
    score = final * e_w // peak_w if peak_w else final
    return {"score": score, "final": final, "dd_ppm": int(worst_dd * 1e6),
            "trades": trades}


def fmt(r):
    return (f"score={r['score']/SCALE:.6f} final={r['final']/SCALE:.6f} "
            f"dd={r['dd_ppm']/1e4:.2f}% trades={r['trades']}")


# ---------- baselines (own simple implementations, for reference) ----------
def hold_decide(asset, t, o, h, l, c):
    return {"action": "hold"}


class MomentumBaseline:
    """Every 16 steps, hold the best 16-step momentum asset at 100%."""
    def __init__(self):
        self.hist = {a: [] for a in ASSETS}
        self.step = -1
        self.cur_t = None
        self.held = None
        self.target = None

    def decide(self, asset, t, o, h, l, c):
        if t != self.cur_t:
            self.cur_t = t
            self.step += 1
            if self.step % 16 == 0 and self.step >= 16:
                mom = {}
                for a in ASSETS:
                    if len(self.hist[a]) > 16:
                        mom[a] = math.log(self.hist[a][-1] / self.hist[a][-17])
                self.target = max(mom, key=mom.get) if mom else None
        self.hist[asset].append(c)
        if self.held and asset == self.held and self.target != asset:
            self.held = None
            return {"action": "sell", "pct": 100}
        if not self.held and asset == self.target and self.step >= 16:
            self.held = asset
            return {"action": "buy", "pct": 100}
        return {"action": "hold"}


def mirror_steps(steps):
    """Sign-flip every log return: alts underperform BTC instead."""
    out, level = [], {a: None for a in ASSETS}
    prev = {}
    for step in steps:
        ns = {}
        for a, c in step.items():
            if level[a] is None:
                level[a] = float(c["close"])
                prev[a] = c["close"]
            ratio_o = c["open"] / prev[a]
            ratio_c = c["close"] / prev[a]
            o = int(level[a] / ratio_o)
            cl = int(level[a] / ratio_c)
            ns[a] = {"t": c["t"], "open": o, "close": cl,
                     "high": max(o, cl), "low": min(o, cl)}
            level[a] = float(cl)
            prev[a] = c["close"]
        out.append(ns)
    return out


def bootstrap_steps(steps, seed, block=24):
    """Block-bootstrap 288 steps from practice 1-step returns (joint)."""
    rng = random.Random(seed)
    rets = []  # per step: asset -> (open/prevclose, close/prevclose)
    prev = {}
    for step in steps:
        r = {}
        for a, c in step.items():
            if a in prev:
                r[a] = (c["open"] / prev[a], c["close"] / prev[a])
            prev[a] = c["close"]
        if r:
            rets.append(r)
    level = {a: float(steps[0][a]["close"]) for a in ASSETS if a in steps[0]}
    out = []
    t0 = steps[0][ASSETS[0]]["t"]
    while len(out) < 288:
        start = rng.randrange(0, len(rets) - block)
        for r in rets[start:start + block]:
            if len(out) >= 288:
                break
            ns = {}
            for a, (ro, rc) in r.items():
                o, cl = int(level[a] * ro), int(level[a] * rc)
                ns[a] = {"t": t0 + len(out) * 900000, "open": o, "close": cl,
                         "high": max(o, cl), "low": min(o, cl)}
                level[a] = float(cl)
            out.append(ns)
    return out


def evaluate(params=None, label="ours", steps=None, verbose=True):
    steps = steps if steps is not None else load_steps()
    full = run(steps, Strategy(params).decide)
    folds = []
    for k in range(4):
        folds.append(run(steps[k * 72:(k + 1) * 72], Strategy(params).decide))
    mir = run(mirror_steps(steps), Strategy(params).decide)
    boots = [run(bootstrap_steps(steps, s), Strategy(params).decide)
             for s in range(12)]
    boot_scores = sorted(b["score"] / SCALE for b in boots)
    if verbose:
        print(f"[{label}] full   {fmt(full)}")
        for k, f in enumerate(folds):
            print(f"[{label}] fold{k}  {fmt(f)}")
        print(f"[{label}] mirror {fmt(mir)}")
        print(f"[{label}] boot12 score min={boot_scores[0]:.4f} "
              f"med={boot_scores[6]:.4f} max={boot_scores[-1]:.4f} "
              f"med_trades={sorted(b['trades'] for b in boots)[6]}")
    return full, folds, mir, boots


if __name__ == "__main__":
    steps = load_steps()
    print(f"practice steps={len(steps)}")
    for a in ASSETS:
        first, last = steps[0][a]["close"], steps[-1][a]["close"]
        print(f"  {a}/BTC {first/SCALE:.6f} -> {last/SCALE:.6f} "
              f"({(last/first-1)*100:+.2f}%)")
    print("[hold]     full  ", fmt(run(steps, hold_decide)), "(ineligible)")
    print("[momentum] full  ", fmt(run(steps, MomentumBaseline().decide)))
    evaluate(label="ours", steps=steps)
