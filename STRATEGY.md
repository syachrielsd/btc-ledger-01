# BTC Ledger strategy

Causal cross-sectional momentum rotation with drawdown-first sizing.
The final window is in the future, so nothing here is fitted to the
practice window's price path; parameters were chosen on a plateau
across the practice window, its sign-flipped mirror, block-bootstrap
resamples, and 72-step folds (see `backtest.py`, an exact-ledger
simulator of the harness rules).

## Why this shape

Score = final BTC x (1 - worst drawdown). A deep drawdown costs as
much as the same-sized final gain earns, and every round trip pays
0.6% in fees. Fifteen-minute returns in these pool recordings
mean-revert (lag-1 autocorrelation about -0.13 to -0.16 for ETH/SOL),
so fast signals are mostly noise. The bot therefore trades rarely,
slowly, and at moderate size, and defaults to holding BTC.

## Rules

- Mirror the ledger internally (cash, positions, pending orders fill
  at the next candle's open) so sizing and exits use real holdings.
- Signal per asset (ETH/SOL/RAY quoted in BTC): weighted log momentum
  over 16/48/96 steps (weights 0.30/0.45/0.25, renormalised while
  history is short). No entries in the first 40 steps.
- Enter only the single strongest asset, only when its score exceeds
  1.2%, its 16-step return is positive, and its 48-step return (when
  it exists) exceeds 0.4%. One position at a time.
- Size by realised volatility (48-step), capped at 40% of total
  holdings, or 65% when momentum is very strong (score above 3%).
  Minimum order is the protocol's 20%.
- Exit (sell 100%, closing the position) on any of:
  - trailing stop: close falls max(3%, 10x step-vol) below the peak
    close since entry; once peak gain exceeds 4% the stop tightens
    to max(1.5%, 5x step-vol) to lock gains in (give-back is
    drawdown from the equity peak);
  - trend break: 48-step return below -0.5% or score below -0.8%
    (after a 12-step minimum hold);
  - rotation: another asset's score beats the held asset's by more
    than 2.5% while the held score is negative;
  - drawdown guard: equity drawdown from its peak exceeds 2.5%
    (also halves future position size).
- After an exit, wait 48 steps before re-entering. This long cooldown
  was the single most robust anti-whipsaw choice in testing.
- No fresh entries after step 272. A position still open at the end
  is force-sold by the harness at the same fee, so there is no gain
  in pre-selling a healthy trend.
- Eligibility guarantee: if no trade has filled by step 180, buy 20%
  of the strongest (or calmest, if all are weak) asset, retrying
  until a fill lands; normal exit rules then apply. In a flat market
  this costs about 0.12% of score and keeps the entry prize-eligible.

## Practice-window reference (dev only, not the final)

Exact-ledger backtest (`python3 backtest.py`): score 1.0061, final
1.0193 BTC, worst drawdown 1.29%, 5 trades. Sign-flipped mirror of
the same window: score 0.9836. Hold-BTC scores 1.0000 but is
ineligible (no trades); a simple 16-step momentum rotation at 100%
size scores 0.9655 with 3.73% drawdown.
