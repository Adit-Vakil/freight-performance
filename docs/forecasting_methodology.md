# Forecasting methodology

Code: `src/freight/forecast.py`. Tests: `tests/test_forecast.py`. Actual numbers:
[results/forecast_results.md](results/forecast_results.md), generated from `outputs/forecast/`.

## Problem definition

- **Target:** `y[lane, t]` = number of shipments booked on the lane during calendar week `t` (Monday-Sunday),
  counting every booking, including ones later cancelled (`rpt_weekly_demand.booked_shipments_all`).
- **Horizon:** one week ahead.
- **Forecast origin:** the end of week `t-1`. The forecast for week `t` may use observations from weeks
  `<= t-1` and calendar facts about week `t` that are known in advance (week of year, holiday weeks).
- **Granularity:** 20 lanes x 104 complete weeks. The final partial week (Dec 29-31, 2025) is dropped
  (`is_complete_week = 0`), so a 3-day week is never mistaken for a demand collapse.

## Data preparation

1. **Complete lane-week grid.** `rpt_weekly_demand` cross-joins every lane with every week and fills missing
   combinations with 0. `complete_lane_week_grid` re-applies this in pandas as a guard. Missing rows would
   otherwise make `shift(1)` mean "the previous week that had data" rather than "last week", silently
   corrupting lags on sparse lanes. LN10 (short produce season) has many genuine zero weeks.
2. **Features** (`build_features`), computed per lane in week order:

| Feature | Definition | Available at origin because |
|---|---|---|
| lag_1, lag_2 | y at t-1, t-2 | observed weeks |
| lag_52 | y at t-52 | observed weeks |
| roll_mean_4, roll_std_4 | mean / std of y over t-4..t-1 | rolling window applied **after** `shift(1)` |
| roll_mean_12 | mean of y over t-12..t-1 | same |
| woy_sin, woy_cos | ISO week-of-year on the unit circle | calendar, known in advance |
| holiday_week | week contains Thanksgiving, Christmas, New Year's Day or July 4 | calendar, known in advance |
| lane_id | one-hot | static |

Rows need 52 weeks of history (for `lag_52` and the baseline), which leaves 52 evaluable weeks.

## Models

- **Seasonal naive (baseline):** `y_hat[t] = y[t-52]`, the same ISO-aligned week one year earlier.
- **Ridge regression:** `Pipeline(ColumnTransformer(StandardScaler on numeric, OneHotEncoder on lane), Ridge)`.
  Predictions are clipped at 0. Alpha is chosen from `{0.1, 1, 10, 100, 1000}` by rolling-origin validation.

## Evaluation protocol

```
weeks 1-52            history only (lag_52 warm-up)
weeks 53-92           training (40 weeks)   <- rolling-origin CV folds live at the end of this range
weeks 93-104          test (12 weeks)       <- never used for fitting or tuning
```

- **Chronological split:** `chronological_split` holds out the final 12 evaluable weeks. The test asserts that
  the training max week is earlier than the test min week.
- **Rolling-origin validation:** 4 expanding-window folds of 4 weeks each at the end of the training period.
  Each fold fits on all earlier training weeks and forecasts its 4 weeks one step ahead. Mean fold MAE
  selects alpha.
- **Preprocessing fitted on training only:** scaler and encoder are inside the sklearn Pipeline, so they are
  refitted on each fold's training rows. `test_preprocessing_is_fit_on_training_rows_only` corrupts test
  features and checks that the fitted scaler means equal the training means.
- **Sequential one-week-ahead test:** the final model is fitted once on all 40 training weeks and frozen.
  Each test week is forecast from features at its own origin, so the **actual demand of earlier test
  weeks feeds the lag and rolling features of later test weeks**. That is legitimate: by the origin of week
  95, weeks 93-94 have been observed. The model parameters are not refitted on them. (Refitting at each
  origin is a reasonable alternative; it was not evaluated.)
- **Leakage checks:** `test_lag_and_rolling_features_use_only_past_weeks` (y = week index, so every lag is
  checkable exactly) and `test_features_do_not_change_when_the_target_week_changes` (perturbing y[t] leaves
  week t's features unchanged and shows up from week t+1).

## Metrics

Computed over all lane-week forecasts in a split, and per lane:

- **MAE** = mean |y - y_hat| (shipments per lane-week)
- **RMSE** = sqrt(mean (y - y_hat)^2), which penalises large misses
- **WAPE** = sum |y - y_hat| / sum |y|, aggregate and volume-weighted. When the denominator is 0 (a lane with no
  demand in the period) WAPE is reported as `n/a`, never as 0 or infinity. Per-observation MAPE is avoided
  because zero-demand weeks make it undefined.

## Results summary (seed 42; full tables in the generated report)

Test period (12 weeks x 20 lanes = 240 forecasts): ridge MAE 5.82 / RMSE 7.57 / WAPE 23.9% vs seasonal naive
MAE 6.44 / RMSE 8.49 / WAPE 26.5%. Ridge has the lower MAE on 14 lanes. **Seasonal naive wins on 6 lanes**
(LN01, LN10, LN14, LN17, LN18, LN19). The clearest loss is LN10, the highly seasonal produce lane, which had only
2 shipments in the 12 test weeks. Ridge predicts small positive values every week (it shares lag coefficients
across lanes and only has a lane intercept), while last year's zeros are almost exactly right. LN17's
concentrated fall peak is another case where a year-ago value beats a pooled linear model.

What would plausibly help (not implemented): per-lane or per-profile models, a Poisson/Tweedie loss for
counts, lane x week-of-year interactions, and prediction intervals.

## Why this does not show real-world performance

- The demand process is a hand-written formula (seasonal curves, linear trend, lognormal shocks). A model with
  lags and week-of-year terms is fitting a known, stationary structure.
- Real freight demand has customer wins and losses, contract cycles, rate shocks, weather events, network
  changes and data-quality incidents, none of which are simulated.
- One 12-week test window (Q4 of one year) is a single sample. Another seed or window could reverse the
  per-lane results.
- No forecast monitoring, retraining policy or uncertainty quantification has been evaluated.

The project demonstrates the **method**: correct target definition, grid completion, leakage-safe features,
chronological validation and an honest baseline comparison. It does not show that ridge regression forecasts
freight well.
