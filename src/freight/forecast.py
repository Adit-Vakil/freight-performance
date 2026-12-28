"""Weekly booked-shipment forecasts by lane: seasonal-naive baseline vs. ridge regression.

Forecast definition (one-week-ahead)
  target   y[lane, t] = shipments booked on the lane during calendar week t (Monday-Sunday)
  origin   end of week t-1. Every feature for week t uses observations from weeks <= t-1 only, plus
           calendar facts about week t that are known in advance (week of year, holiday weeks).
  test     the final `test_weeks` complete weeks. The model is fitted once on the training weeks and frozen.
           Forecasts are produced sequentially: when forecasting test week t, the observed actuals of the earlier
           test weeks are part of the history (they would have been observed by that origin). The model is
           not refitted on them.
Validation: rolling-origin folds inside the training period select the ridge alpha; preprocessing
(scaling, one-hot encoding) is fitted inside a Pipeline on each fold's training rows only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

LAG_FEATURES = ["lag_1", "lag_2", "lag_52", "roll_mean_4", "roll_std_4", "roll_mean_12"]
CALENDAR_FEATURES = ["woy_sin", "woy_cos", "holiday_week"]
NUMERIC_FEATURES = LAG_FEATURES + CALENDAR_FEATURES
CATEGORICAL_FEATURES = ["lane_id"]
MIN_HISTORY_WEEKS = 52  # lag_52 must exist, which also makes the seasonal-naive baseline available


# --------------------------------------------------------------------------- panel preparation
def complete_lane_week_grid(df: pd.DataFrame, lanes: list[str], weeks: list[pd.Timestamp],
                            value_col: str = "y") -> pd.DataFrame:
    """Reindex to every lane x week; missing combinations are genuine zero-demand weeks."""
    idx = pd.MultiIndex.from_product([sorted(lanes), sorted(pd.to_datetime(weeks))], names=["lane_id", "week_start"])
    out = df.set_index(["lane_id", "week_start"])[[value_col]].reindex(idx)
    out[value_col] = out[value_col].fillna(0.0)
    return out.reset_index()


def holiday_week(week_start: pd.Series) -> pd.Series:
    """1 if the Monday-Sunday week contains Thanksgiving, Christmas, New Year's Day or July 4 (known in advance)."""
    def _flag(ws: pd.Timestamp) -> int:
        days = pd.date_range(ws, ws + timedelta(days=6))
        for d in days:
            if (d.month, d.day) in {(12, 25), (1, 1), (7, 4)}:
                return 1
            if d.month == 11 and d.weekday() == 3 and 22 <= d.day <= 28:  # 4th Thursday of November
                return 1
        return 0
    return week_start.map(_flag).astype(int)


def build_features(panel: pd.DataFrame) -> pd.DataFrame:
    """Add lag / shifted-rolling / calendar features. Input: lane_id, week_start, y (complete grid)."""
    df = panel.sort_values(["lane_id", "week_start"]).reset_index(drop=True).copy()
    g = df.groupby("lane_id", sort=False)["y"]
    past = g.shift(1)  # observed by the end of week t-1, i.e. at the forecast origin
    df["lag_1"] = past
    df["lag_2"] = g.shift(2)
    df["lag_52"] = g.shift(52)
    df["roll_mean_4"] = past.groupby(df["lane_id"]).transform(lambda s: s.rolling(4, min_periods=4).mean())
    df["roll_std_4"] = past.groupby(df["lane_id"]).transform(lambda s: s.rolling(4, min_periods=4).std())
    df["roll_mean_12"] = past.groupby(df["lane_id"]).transform(lambda s: s.rolling(12, min_periods=12).mean())
    woy = df["week_start"].dt.isocalendar().week.astype(float)
    df["woy_sin"] = np.sin(2 * np.pi * woy / 52.18)
    df["woy_cos"] = np.cos(2 * np.pi * woy / 52.18)
    df["holiday_week"] = holiday_week(df["week_start"])
    df["seasonal_naive"] = df["lag_52"]
    df["forecast_origin"] = df["week_start"] - pd.Timedelta(days=7)  # Monday of the last fully observed week
    df["history_weeks"] = g.cumcount()
    return df


# --------------------------------------------------------------------------- splits
def chronological_split(weeks: list[pd.Timestamp], test_weeks: int) -> tuple[list, list]:
    """Final `test_weeks` weeks are the test period; everything earlier is training."""
    weeks = sorted(pd.to_datetime(weeks))
    if test_weeks <= 0 or test_weeks >= len(weeks):
        raise ValueError("test_weeks must be between 1 and len(weeks) - 1")
    return weeks[:-test_weeks], weeks[-test_weeks:]


def rolling_origin_folds(train_weeks: list, n_folds: int, fold_weeks: int) -> list[tuple[list, list]]:
    """Expanding-window folds at the end of the training period: (fit_weeks, validation_weeks)."""
    train_weeks = sorted(train_weeks)
    folds = []
    for k in range(n_folds, 0, -1):
        val_end = len(train_weeks) - (k - 1) * fold_weeks
        val_start = val_end - fold_weeks
        if val_start <= 0:
            raise ValueError("not enough training weeks for the requested folds")
        folds.append((train_weeks[:val_start], train_weeks[val_start:val_end]))
    return folds


# --------------------------------------------------------------------------- model + metrics
def make_model(alpha: float) -> Pipeline:
    pre = ColumnTransformer([
        ("num", StandardScaler(), NUMERIC_FEATURES),
        ("lane", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL_FEATURES),
    ])
    return Pipeline([("pre", pre), ("ridge", Ridge(alpha=alpha))])


def fit_predict(train: pd.DataFrame, score: pd.DataFrame, alpha: float) -> tuple[np.ndarray, Pipeline]:
    model = make_model(alpha).fit(train[NUMERIC_FEATURES + CATEGORICAL_FEATURES], train["y"])
    pred = model.predict(score[NUMERIC_FEATURES + CATEGORICAL_FEATURES])
    return np.clip(pred, 0.0, None), model  # demand counts cannot be negative


def metrics(actual, predicted) -> dict:
    """MAE, RMSE and aggregate WAPE = sum|e| / sum|actual| (None when the denominator is 0)."""
    a = np.asarray(actual, dtype=float)
    p = np.asarray(predicted, dtype=float)
    mask = ~np.isnan(p)
    a, p = a[mask], p[mask]
    if len(a) == 0:
        return {"n_forecasts": 0, "mae": None, "rmse": None, "wape": None}
    err = np.abs(a - p)
    denom = np.abs(a).sum()
    return {"n_forecasts": int(len(a)), "mae": float(err.mean()), "rmse": float(np.sqrt(((a - p) ** 2).mean())),
            "wape": float(err.sum() / denom) if denom > 0 else None}


@dataclass
class ForecastResult:
    predictions: pd.DataFrame
    metrics_overall: pd.DataFrame
    metrics_by_lane: pd.DataFrame
    cv_results: pd.DataFrame
    best_alpha: float
    config: dict


def run_forecast(demand: pd.DataFrame, target: str = "booked_shipments_all", test_weeks: int = 12,
                 cv_folds: int = 4, cv_fold_weeks: int = 4, alphas=(0.1, 1.0, 10.0, 100.0, 1000.0)) -> ForecastResult:
    """Full evaluation: grid completion, features, rolling-origin alpha selection, sequential test."""
    complete = demand[demand["is_complete_week"] == 1].copy()
    complete["week_start"] = pd.to_datetime(complete["week_start"])
    lanes = sorted(demand["lane_id"].unique())
    weeks = sorted(complete["week_start"].unique())
    panel = complete_lane_week_grid(complete.rename(columns={target: "y"}), lanes, weeks)
    feats = build_features(panel)
    usable = feats[feats["history_weeks"] >= MIN_HISTORY_WEEKS].dropna(subset=LAG_FEATURES)
    usable_weeks = sorted(usable["week_start"].unique())
    train_weeks, test_wks = chronological_split(usable_weeks, test_weeks)
    train = usable[usable["week_start"].isin(train_weeks)]
    test = usable[usable["week_start"].isin(test_wks)].copy()
    assert train["week_start"].max() < test["week_start"].min()

    # rolling-origin validation inside the training period
    cv_rows, cv_preds = [], []
    folds = rolling_origin_folds(train_weeks, cv_folds, cv_fold_weeks)
    for alpha in alphas:
        for i, (fit_w, val_w) in enumerate(folds, start=1):
            fit_df, val_df = train[train["week_start"].isin(fit_w)], train[train["week_start"].isin(val_w)].copy()
            pred, _ = fit_predict(fit_df, val_df, alpha)
            m = metrics(val_df["y"], pred)
            cv_rows.append({"alpha": alpha, "fold": i, "fit_weeks": len(fit_w), "validation_start": min(val_w),
                            "validation_end": max(val_w), "ridge_mae": m["mae"],
                            "seasonal_naive_mae": metrics(val_df["y"], val_df["seasonal_naive"])["mae"]})
            val_df["ridge"] = pred
            val_df["alpha"] = alpha
            cv_preds.append(val_df)
    cv = pd.DataFrame(cv_rows)
    best_alpha = float(cv.groupby("alpha")["ridge_mae"].mean().idxmin())

    # final model: fit on all training weeks, forecast test weeks sequentially (features use observed history)
    test["ridge"], final_model = fit_predict(train, test, best_alpha)
    test["split"] = "test"
    cv_best = pd.concat(cv_preds)
    cv_best = cv_best[cv_best["alpha"] == best_alpha].assign(split="cv")
    cols = ["lane_id", "week_start", "split", "forecast_origin", "y", "seasonal_naive", "ridge"]
    predictions = pd.concat([cv_best[cols], test[cols]]).rename(columns={"y": "actual"}).reset_index(drop=True)

    overall, by_lane = [], []
    for split in ["cv", "test"]:
        p = predictions[predictions["split"] == split]
        for model in ["seasonal_naive", "ridge"]:
            overall.append({"split": split, "model": model, **metrics(p["actual"], p[model])})
            for lane, lp in p.groupby("lane_id"):
                by_lane.append({"split": split, "lane_id": lane, "model": model, "actual_total": float(lp["actual"].sum()),
                                **metrics(lp["actual"], lp[model])})
    coef_names = final_model.named_steps["pre"].get_feature_names_out()
    config = {
        "target": target,
        "definition": "one-week-ahead; origin = end of week t-1; features use weeks <= t-1 plus known calendar facts",
        "lanes": len(lanes),
        "complete_weeks": len(weeks),
        "first_week": str(min(weeks).date()), "last_week": str(max(weeks).date()),
        "usable_weeks_after_52_week_history": len(usable_weeks),
        "train_weeks": [str(min(train_weeks).date()), str(max(train_weeks).date()), len(train_weeks)],
        "test_weeks": [str(min(test_wks).date()), str(max(test_wks).date()), len(test_wks)],
        "test_protocol": "model fitted once on training weeks; sequential one-week-ahead forecasts over the test "
                         "weeks, where actuals of earlier test weeks enter the lag/rolling features of later ones",
        "cv": {"folds": cv_folds, "fold_weeks": cv_fold_weeks, "alphas": list(alphas)},
        "best_alpha": best_alpha,
        "features_numeric": NUMERIC_FEATURES, "features_categorical": CATEGORICAL_FEATURES,
        "ridge_coefficients": dict(zip(coef_names, map(float, final_model.named_steps["ridge"].coef_), strict=True)),
        "negative_predictions_clipped_to_zero": True,
    }
    return ForecastResult(predictions, pd.DataFrame(overall), pd.DataFrame(by_lane), cv, best_alpha, config)


# --------------------------------------------------------------------------- outputs
def save_outputs(result: ForecastResult, out_dir: Path, run_id: str) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, df in [("predictions", result.predictions), ("metrics_overall", result.metrics_overall),
                     ("metrics_by_lane", result.metrics_by_lane), ("cv_results", result.cv_results)]:
        p = out_dir / f"{name}.csv"
        df.to_csv(p, index=False)
        paths.append(p)
    cfg_path = out_dir / "config.json"
    cfg_path.write_text(json.dumps({"forecast_run_id": run_id, **result.config}, indent=2, default=str))
    paths.append(cfg_path)

    # chart 1: all-lane total, actual vs forecasts, test period shaded
    p = result.predictions
    tot = p.groupby(["week_start", "split"])[["actual", "seasonal_naive", "ridge"]].sum().reset_index()
    fig, ax = plt.subplots(figsize=(11, 4.5))
    ax.plot(tot["week_start"], tot["actual"], color="#191919", lw=2, label="Actual")
    ax.plot(tot["week_start"], tot["seasonal_naive"], color="#f47230", lw=1.5, ls="--", label="Seasonal naive (t-52)")
    ax.plot(tot["week_start"], tot["ridge"], color="#00b894", lw=1.5, label="Ridge regression")
    test_start = p.loc[p["split"] == "test", "week_start"].min()
    ax.axvspan(test_start, p["week_start"].max() + pd.Timedelta(days=6), color="#f2a600", alpha=0.18,
               label="Held-out test (12 weeks)")
    ax.set_title("Weekly booked shipments, all lanes (SYNTHETIC DATA): validation folds + test period")
    ax.set_ylabel("Shipments / week")
    ax.legend(loc="upper left", fontsize=8)
    fig.tight_layout()
    c1 = out_dir / "actual_vs_forecast_total.png"
    fig.savefig(c1, dpi=130)
    plt.close(fig)

    # chart 2: per-lane test MAE, baseline vs ridge
    lane = result.metrics_by_lane[result.metrics_by_lane["split"] == "test"].pivot(index="lane_id", columns="model",
                                                                                     values="mae")
    fig, ax = plt.subplots(figsize=(11, 4.5))
    x = np.arange(len(lane))
    ax.bar(x - 0.2, lane["seasonal_naive"], width=0.4, color="#f47230", label="Seasonal naive")
    ax.bar(x + 0.2, lane["ridge"], width=0.4, color="#00b894", label="Ridge")
    ax.set_xticks(x, lane.index, rotation=45)
    ax.set_ylabel("Test MAE (shipments / week)")
    ax.set_title("Test-period MAE by lane (SYNTHETIC DATA): lower is better")
    ax.legend(fontsize=8)
    fig.tight_layout()
    c2 = out_dir / "test_mae_by_lane.png"
    fig.savefig(c2, dpi=130)
    plt.close(fig)
    return paths + [c1, c2]
