"""Temporal alignment, split boundaries, train-only preprocessing, baseline and metric edge cases."""

import numpy as np
import pandas as pd
import pytest

from freight.forecast import (
    LAG_FEATURES,
    build_features,
    chronological_split,
    complete_lane_week_grid,
    fit_predict,
    metrics,
    rolling_origin_folds,
    run_forecast,
)

WEEKS = list(pd.date_range("2024-01-01", periods=104, freq="W-MON"))


def panel(values_by_lane: dict[str, np.ndarray]) -> pd.DataFrame:
    rows = [{"lane_id": lane, "week_start": w, "y": float(v)} for lane, vals in values_by_lane.items()
            for w, v in zip(WEEKS, vals, strict=True)]
    return pd.DataFrame(rows)


def test_grid_completion_inserts_explicit_zeros():
    sparse = pd.DataFrame({"lane_id": ["A", "A", "B"], "week_start": [WEEKS[0], WEEKS[2], WEEKS[1]], "y": [5, 7, 3]})
    g = complete_lane_week_grid(sparse, ["A", "B"], WEEKS[:3])
    assert len(g) == 6
    assert g.set_index(["lane_id", "week_start"]).loc[("A", WEEKS[1]), "y"] == 0
    assert g["y"].sum() == 15


def test_lag_and_rolling_features_use_only_past_weeks():
    t = np.arange(104, dtype=float)
    f = build_features(panel({"A": t})).set_index("week_start")
    row = f.loc[WEEKS[60]]  # y = 60 at this week
    assert row["lag_1"] == 59 and row["lag_2"] == 58 and row["lag_52"] == 8
    assert row["roll_mean_4"] == pytest.approx(np.mean([56, 57, 58, 59]))  # excludes week 60 itself
    assert row["roll_mean_12"] == pytest.approx(np.mean(range(48, 60)))
    assert row["seasonal_naive"] == 8
    assert row["forecast_origin"] == WEEKS[59]


def test_features_do_not_change_when_the_target_week_changes():
    base = np.random.default_rng(0).poisson(20, 104).astype(float)
    bumped = base.copy()
    bumped[70] += 1000  # perturb only week 70
    f0 = build_features(panel({"A": base})).set_index("week_start")
    f1 = build_features(panel({"A": bumped})).set_index("week_start")
    pd.testing.assert_series_equal(f0.loc[WEEKS[70], LAG_FEATURES], f1.loc[WEEKS[70], LAG_FEATURES])
    assert f1.loc[WEEKS[71], "lag_1"] == bumped[70]  # ...and is visible from the next origin on


def test_lanes_do_not_leak_into_each_other():
    f = build_features(panel({"A": np.zeros(104), "B": np.full(104, 50.0)}))
    first_b = f[f["lane_id"] == "B"].iloc[1]
    assert first_b["lag_1"] == 50  # not lane A's last value


def test_chronological_split_and_rolling_folds():
    train, test = chronological_split(WEEKS[52:], 12)
    assert len(test) == 12 and test[-1] == WEEKS[-1]
    assert max(train) < min(test)
    folds = rolling_origin_folds(train, 4, 4)
    assert len(folds) == 4
    for fit_w, val_w in folds:
        assert max(fit_w) < min(val_w) and len(val_w) == 4
        assert not set(val_w) & set(test)
    assert folds[-1][1][-1] == train[-1]
    with pytest.raises(ValueError):
        chronological_split(WEEKS[:5], 5)


def test_preprocessing_is_fit_on_training_rows_only():
    rng = np.random.default_rng(1)
    f = build_features(panel({"A": rng.poisson(10, 104), "B": rng.poisson(30, 104)})).dropna(subset=LAG_FEATURES)
    train, test = f[f["week_start"] < WEEKS[92]], f[f["week_start"] >= WEEKS[92]].copy()
    test["lag_1"] += 10_000  # would shift the scaler if test rows were used to fit it
    _, model = fit_predict(train, test, alpha=1.0)
    scaler = model.named_steps["pre"].named_transformers_["num"]
    assert scaler.mean_[0] == pytest.approx(train["lag_1"].mean())


def test_metrics_and_zero_denominator():
    m = metrics([10, 0, 5], [8, 1, 5])
    assert m["mae"] == pytest.approx(1.0)
    assert m["rmse"] == pytest.approx(np.sqrt(5 / 3))
    assert m["wape"] == pytest.approx(3 / 15)
    z = metrics([0, 0], [1, 0])
    assert z["wape"] is None and z["mae"] == pytest.approx(0.5)


def test_run_forecast_end_to_end_on_synthetic_panel():
    rng = np.random.default_rng(3)
    season = 20 + 10 * np.sin(2 * np.pi * np.arange(105) / 52)
    rows = []
    for lane in ["A", "B", "C"]:
        for i, w in enumerate(pd.date_range("2024-01-01", periods=105, freq="W-MON")):
            rows.append({"lane_id": lane, "week_start": w, "is_complete_week": int(i < 104),
                         "booked_shipments_all": int(rng.poisson(season[i]))})
    demand = pd.DataFrame(rows)
    demand = demand[~((demand["lane_id"] == "C") & (demand["booked_shipments_all"] < 15))]  # sparse rows -> zeros
    res = run_forecast(demand, test_weeks=12, cv_folds=3, cv_fold_weeks=4, alphas=(1.0, 10.0))
    test = res.predictions[res.predictions["split"] == "test"]
    assert test["week_start"].nunique() == 12 and len(test) == 36
    assert test["week_start"].max() == pd.Timestamp("2024-01-01") + pd.Timedelta(weeks=103)  # partial week dropped
    assert res.predictions[res.predictions["split"] == "cv"]["week_start"].max() < test["week_start"].min()
    assert (test["ridge"] >= 0).all()
    assert set(res.metrics_by_lane["lane_id"]) == {"A", "B", "C"}
    assert res.best_alpha in (1.0, 10.0)
