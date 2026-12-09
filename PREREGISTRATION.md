# Pre-registration: Kalshi CPI forward test

Committed before the November 2026 CPI release (Thu Dec 10, 2026, 8:30 am ET).
Author: Alex Hossack. Views, not trade advice.

## 1. Live forecast (November 2026 CPI)

Kalshi prices pulled: [YYYY-MM-DD HH:MM ET], midpoint of best yes bid/ask.
Cleveland Fed nowcast vintage used: [date], core [x.xx]%, headline [x.xx]%.

| Contract (ticker) | Model | Kalshi mid | Blend (my forecast) |
|---|---|---|---|
| KXCPICORE-26NOV-T0.1 (core above 0.1%) | [ ] | [ ] | [ ] |
| KXCPICORE-26NOV-T0.2 (core above 0.2%) | [ ] | [ ] | [ ] |
| KXCPICORE-26NOV-T0.3 (core above 0.3%) | [ ] | [ ] | [ ] |
| KXCPI-26NOV-[...] (headline rungs) | [ ] | [ ] | [ ] |

Model mean / sd: core [0.213] / [0.119], headline [-0.030] / [0.157].
Blend weights (logit, fit on all history to date): core Kalshi [0.757] / model [0.243];
headline Kalshi [1.000] / model [0.000].

Headline call for the Substack post: KXCPICORE-26NOV-T0.2 at [blend]% vs Kalshi [mid]%.

## 2. Frozen specification (will not change during the forward test)

- Data: ALFRED first-release CPI m/m; Cleveland Fed nowcast as of the day before release.
- Features: core = core_avg3, shelter_avg3, supercore_avg3, coregoods_l1, jetfuel_t;
  headline = head_l1, shelter_avg3, coregoods_l1. Chosen after a feature ablation on the
  backtest sample (post-hoc selection, disclosed).
- Model: expanding-window ridge on the nowcast residual; Student-t (df = 5) probabilities.
- Blend: convex logit blend of Kalshi and model, weights refit each month on prior months
  only, separately for core and headline.
- Code: this commit. Any later change gets a new version number, and forecasts made with
  it are scored separately.

## 3. Forward-test protocol

- Every monthly CPI release from Dec 2026 on, all headline and core m/m threshold
  contracts with spread at or below 10 cents.
- Price snapshot: 4:00 pm ET the day before release. Forecast committed before release.
- Scoring: Brier score and log loss, blend vs raw Kalshi midpoint, by contract and averaged
  by release. Results are reported whether they are good or bad; no release is dropped.
- Evaluation: after 12 releases, report the mean difference with a release-clustered
  bootstrap 95% CI. The blend "beats the market" only if the CI is entirely below zero.

## 4. Backtest baseline (for reference)

88 releases, 598 contracts. Blend vs Kalshi: Brier +0.0000 [-0.0008, +0.0007],
log loss -0.0018 [-0.0056, +0.0016]. No significant edge.
