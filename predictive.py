"""Predictive analytics engine: feature engineering and selection, regression, classification, clustering,
RFM segmentation, anomaly detection, and time-series forecasting, with evaluation and explainability.

The default engine uses pandas/scikit-learn/statsmodels; optional SHAP and PyTorch backends are loaded lazily.
Models are deterministic (fixed seed) and bounded (row, feature, class, epoch and trial limits) for safe shared
container execution.
"""
from __future__ import annotations

import math
import os
import re
import importlib
import warnings
from typing import Any, Optional, Sequence

# Keep optional SHAP/PyTorch jobs bounded and compatible with restricted worker containers.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.base import clone
from sklearn.ensemble import (
    HistGradientBoostingClassifier, HistGradientBoostingRegressor, IsolationForest,
    RandomForestClassifier, RandomForestRegressor,
)
from sklearn.feature_selection import mutual_info_classif, mutual_info_regression
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.metrics import (
    accuracy_score, confusion_matrix, f1_score, mean_absolute_error, mean_squared_error, precision_score,
    r2_score, recall_score, roc_auc_score, silhouette_score,
)
from sklearn.model_selection import KFold, StratifiedKFold, cross_val_score, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier

from privacy import private_column
from sql_assistant import AssistantError

SEED = 42
MAX_TRAIN_ROWS = 20_000
SELECTION_ROWS = 4_000
MAX_FEATURES = 40
MAX_LEVELS = 20
MAX_CLASSES = 20
SHAP_BACKGROUND_ROWS = 50
SHAP_GLOBAL_ROWS = 100
SHAP_SCORE_ROWS = 100
MIN_ROWS = 30
PERIOD_NAMES = {"D": "day", "W": "week", "M": "month", "Q": "quarter"}
TASKS = ("regression", "classification", "clustering", "segmentation", "anomaly", "forecast")
ID_LIKE_NAME = re.compile(r"(^|_)(id|uuid|guid|key)$", re.IGNORECASE)
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December")
DATE_PARTS = ("year", "quarter", "month", "dayofweek", "dayofyear", "days_since_start")


# ------------------------------------------------------------------------------------------------ helpers
def jsonable(value: Any) -> Any:
    """Plain Python values only: numpy scalars to int/float, NaN/inf to None, timestamps to ISO text."""
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, np.ndarray, pd.Index)):
        return [jsonable(item) for item in value]
    if isinstance(value, pd.Series):
        return [jsonable(item) for item in value.tolist()]
    if isinstance(value, (pd.Timestamp,)):
        return None if pd.isna(value) else value.date().isoformat()
    if value is pd.NaT or value is None:
        return None
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    return value if isinstance(value, str) else str(value)


def rounded(value: Any, digits: int = 4) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def sample_rows(frame: pd.DataFrame, limit: int = MAX_TRAIN_ROWS) -> tuple[pd.DataFrame, bool]:
    if len(frame) <= limit:
        return frame, False
    return frame.sample(n=limit, random_state=SEED), True


def regression_metrics(actual: Sequence[float], predicted: Sequence[float]) -> dict[str, Optional[float]]:
    y, p = np.asarray(actual, dtype=float), np.asarray(predicted, dtype=float)
    nonzero = y != 0
    mape = float(np.mean(np.abs((y[nonzero] - p[nonzero]) / y[nonzero])) * 100) if nonzero.any() else None
    return {
        "rmse": rounded(math.sqrt(mean_squared_error(y, p))), "mae": rounded(mean_absolute_error(y, p)),
        "mape": rounded(mape), "r2": rounded(r2_score(y, p)) if len(y) > 1 else None,
    }


# ------------------------------------------------------------------------------------------------ features
def _date_part(dates: pd.Series, part: str, start: pd.Timestamp) -> pd.Series:
    if part == "year":
        return dates.dt.year
    if part == "quarter":
        return dates.dt.quarter
    if part == "month":
        return dates.dt.month
    if part == "dayofweek":
        return dates.dt.dayofweek
    if part == "dayofyear":
        return dates.dt.dayofyear
    return (dates - start).dt.days


class FeatureSpec:
    """Learns how to turn a table into numbers (and replays it on new rows).

    Numeric columns are kept (missing values filled with the training median); dates become calendar parts and
    a days-since-start trend; low-cardinality text becomes one-hot columns with rare levels grouped as
    "__other__". Identifier-like, mostly-missing, constant, personal-data and very high-cardinality columns are
    left out and reported, so the report shows exactly what the model saw.
    """

    def __init__(self, max_levels: int = MAX_LEVELS):
        self.max_levels = max_levels
        self.numeric: list[str] = []
        self.dates: dict[str, dict[str, Any]] = {}
        self.cats: dict[str, list[str]] = {}
        self.medians: dict[str, float] = {}
        self.report: dict[str, list[Any]] = {"dropped": [], "protected": [], "engineered": [], "used": []}
        self.input_columns: list[str] = []
        self.origin: dict[str, str] = {}

    def fit(self, frame: pd.DataFrame, exclude: Sequence[str] = (), skip_dates: bool = False) -> "FeatureSpec":
        rows = len(frame)
        for column in frame.columns:
            if column in exclude:
                continue
            series = frame[column]
            if skip_dates and pd.api.types.is_datetime64_any_dtype(series):
                self.report["dropped"].append([column, "date (time axis, not used to group rows)"])
                continue
            if private_column(column):
                self.report["protected"].append(column)
                continue
            if series.isna().mean() > 0.6:
                self.report["dropped"].append([column, "mostly missing"])
                continue
            if pd.api.types.is_datetime64_any_dtype(series):
                start = series.min()
                parts = [part for part in DATE_PARTS if _date_part(series.dropna(), part, start).nunique() > 1]
                if not parts:
                    self.report["dropped"].append([column, "constant date"])
                    continue
                self.dates[column] = {"start": start, "parts": parts}
                for part in parts:
                    self.medians[f"{column}__{part}"] = float(_date_part(series.dropna(), part, start).median())
                self.report["engineered"].append([column, "calendar parts: " + ", ".join(parts)])
            elif pd.api.types.is_bool_dtype(series) or pd.api.types.is_numeric_dtype(series):
                numbers = pd.to_numeric(series, errors="coerce")
                if numbers.nunique() <= 1:
                    self.report["dropped"].append([column, "constant"])
                    continue
                integer = bool((numbers.dropna() % 1 == 0).all())
                if rows > 50 and integer and numbers.nunique() > 0.98 * numbers.notna().sum():
                    self.report["dropped"].append([column, "identifier-like (all values unique)"])
                    continue
                self.numeric.append(column)
                self.medians[column] = float(numbers.median())
            else:
                text = series.astype("string")
                unique = text.nunique()
                if unique <= 1:
                    self.report["dropped"].append([column, "constant"])
                    continue
                if ID_LIKE_NAME.search(column) or (rows > 50 and unique > 0.5 * rows):
                    self.report["dropped"].append([column, "identifier-like text"])
                    continue
                counts = text.fillna("__missing__").value_counts()
                levels = [str(level) for level in counts.index[: self.max_levels]]
                self.cats[column] = levels
                self.report["engineered"].append([column, f"one-hot: {len(levels)} level(s)" +
                                                  (", rare levels grouped" if unique > len(levels) else "")])
        self.input_columns = [*self.numeric, *self.dates, *self.cats]
        self.origin = {name: self._source(name) for name in self.feature_names()}
        self.report["used"] = list(self.input_columns)
        return self

    def _source(self, feature: str) -> str:
        for column in self.dates:
            if feature.startswith(column + "__"):
                return column
        return feature.split("=")[0] if "=" in feature and feature.split("=")[0] in self.cats else feature

    def feature_names(self) -> list[str]:
        names = list(self.numeric)
        for column, info in self.dates.items():
            names += [f"{column}__{part}" for part in info["parts"]]
        for column, levels in self.cats.items():
            names += [f"{column}={level}" for level in levels] + [f"{column}=__other__"]
        return names

    def transform(self, frame: pd.DataFrame) -> pd.DataFrame:
        out: dict[str, pd.Series] = {}
        blank = pd.Series(np.nan, index=frame.index)
        for column in self.numeric:
            values = pd.to_numeric(frame[column], errors="coerce") if column in frame else blank
            out[column] = values.astype(float).fillna(self.medians[column])
        for column, info in self.dates.items():
            dates = pd.to_datetime(frame[column], errors="coerce") if column in frame else pd.Series(pd.NaT, index=frame.index)
            for part in info["parts"]:
                values = _date_part(dates, part, info["start"]).astype(float)
                out[f"{column}__{part}"] = values.fillna(self.medians[f"{column}__{part}"])
        for column, levels in self.cats.items():
            text = frame[column].astype("string").fillna("__missing__") if column in frame else pd.Series("__missing__", index=frame.index)
            for level in levels:
                out[f"{column}={level}"] = (text == level).astype(float)
            out[f"{column}=__other__"] = (~text.isin(levels)).astype(float)
        return pd.DataFrame(out, index=frame.index)


def select_features(X: pd.DataFrame, y: pd.Series, task: str, limit: int = MAX_FEATURES) -> tuple[list[str], dict[str, int]]:
    """Drop constant columns, drop near-duplicates (|r| > 0.98), then keep the most informative `limit` columns."""
    notes = {"constant": 0, "correlated": 0, "low_signal": 0}
    columns = [c for c in X.columns if X[c].nunique() > 1]
    notes["constant"] = X.shape[1] - len(columns)
    if len(columns) > 1:
        correlation = X[columns].corr().abs().fillna(0).to_numpy()
        keep: list[int] = []
        for index in range(len(columns)):
            if all(correlation[index, other] <= 0.98 for other in keep):
                keep.append(index)
        notes["correlated"] = len(columns) - len(keep)
        columns = [columns[i] for i in keep]
    if len(columns) > limit:
        subset = X[columns].sample(n=min(len(X), 5000), random_state=SEED)
        target = y.loc[subset.index]
        score = (mutual_info_regression if task == "regression" else mutual_info_classif)(subset, target, random_state=SEED)
        ranked = [columns[i] for i in np.argsort(score)[::-1][:limit]]
        notes["low_signal"] = len(columns) - len(ranked)
        columns = [c for c in X.columns if c in ranked]
    return columns, notes


def grouped_importance(names: Sequence[str], values: Sequence[float], origin: dict[str, str], top: int = 15) -> list[dict[str, Any]]:
    """Sum permutation importances of one-hot / date-part columns back to the original column."""
    totals: dict[str, float] = {}
    for name, value in zip(names, values):
        source = origin.get(name, name)
        totals[source] = totals.get(source, 0.0) + max(float(value), 0.0)
    scale = sum(totals.values()) or 1.0
    ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)[:top]
    return [{"feature": name, "importance": rounded(value), "share": rounded(value / scale)} for name, value in ranked]


def _load_shap() -> Optional[Any]:
    """Import SHAP only when explicitly enabled; imports can allocate native worker pools."""
    if os.environ.get("ML_SHAP_ENABLED", "").lower() not in {"1", "true", "yes", "on"}:
        return None
    try:
        return importlib.import_module("shap")
    except Exception:
        return None


def _shap_output(model: Any, task: str):
    if task == "regression" or not hasattr(model, "predict_proba"):
        return model.predict
    return model.predict_proba


def _shap_explainer(shap_module: Any, model: Any, background: pd.DataFrame, task: str) -> Any:
    # TreeExplainer is cheap and exact for direct tree ensembles. Pipelines and unsupported
    # estimators use the model-agnostic explainer with the smallest practical background.
    if not isinstance(model, Pipeline) and model.__class__.__name__ in {
        "RandomForestClassifier", "RandomForestRegressor",
        "HistGradientBoostingClassifier", "HistGradientBoostingRegressor",
    }:
        try:
            return shap_module.TreeExplainer(model, data=background)
        except Exception:
            pass
    return shap_module.Explainer(_shap_output(model, task), masker=background, algorithm="permutation")


def _shap_values(explanation: Any, feature_count: int, row_count: int) -> np.ndarray:
    raw = getattr(explanation, "values", explanation)
    if isinstance(raw, (list, tuple)):
        arrays = [np.asarray(item, dtype=float) for item in raw]
        values = np.stack(arrays, axis=-1)
    else:
        values = np.asarray(raw, dtype=float)
    if values.ndim == 1:
        values = values.reshape(row_count, feature_count) if row_count * feature_count == values.size else values.reshape(1, -1)
    if values.ndim != 2:
        if values.ndim == 3 and values.shape[1] != feature_count and values.shape[2] == feature_count:
            values = np.transpose(values, (0, 2, 1))
        if values.ndim != 3 or values.shape[:2] != (row_count, feature_count):
            raise ValueError("Unsupported SHAP value shape")
    return values


def _shap_base_values(explanation: Any, row_count: int, classes: int) -> np.ndarray:
    raw = np.asarray(getattr(explanation, "base_values", 0.0), dtype=float)
    if raw.ndim == 0:
        return np.full((row_count, classes or 1), raw.item())
    if raw.ndim == 1:
        if raw.size == classes or classes == 0:
            return np.resize(raw, (row_count, max(classes, 1)))
        return np.resize(raw[:, None], (row_count, max(classes, 1)))
    return np.resize(raw, (row_count, max(classes, 1)))


def _row_shap_explanations(
    explanation: Any, X: pd.DataFrame, origin: dict[str, str], model: Any, task: str,
    classes: Sequence[str], positive_class: Optional[str], top: int = 10,
) -> list[dict[str, Any]]:
    values = _shap_values(explanation, len(X.columns), len(X))
    class_count = len(classes) if task == "classification" else 0
    bases = _shap_base_values(explanation, len(X), class_count)
    predicted = model.predict(X)
    output: list[dict[str, Any]] = []
    model_classes = [str(item) for item in getattr(model, "classes_", classes)]
    for row in range(len(X)):
        class_index = 0
        label: Optional[str] = None
        if task == "classification":
            label = str(predicted[row])
            class_index = model_classes.index(label) if label in model_classes else 0
        matrix = values[row] if values.ndim == 2 else values[row, :, class_index]
        totals: dict[str, float] = {}
        for name, contribution in zip(X.columns, matrix):
            source = origin.get(str(name), str(name))
            totals[source] = totals.get(source, 0.0) + float(contribution)
        ranked = sorted(totals.items(), key=lambda item: abs(item[1]), reverse=True)[:top]
        item = {
            "features": [{"feature": name, "contribution": rounded(value)} for name, value in ranked],
            "base_value": rounded(bases[row, min(class_index, bases.shape[1] - 1)]),
        }
        if label is not None:
            item["class"] = label
        output.append(item)
    return output


def _compute_shap(
    model: Any, background: pd.DataFrame, rows: pd.DataFrame, task: str, spec: FeatureSpec,
    classes: Sequence[str], positive_class: Optional[str],
) -> tuple[Optional[list[dict[str, Any]]], Optional[list[dict[str, Any]]], str]:
    shap_module = _load_shap()
    if shap_module is None:
        return None, None, "unavailable"
    random_state = np.random.get_state()
    try:
        np.random.seed(SEED)
        explainer = _shap_explainer(shap_module, model, background, task)
        kwargs = {"max_evals": max(50, min(500, 2 * len(rows.columns) + 1))}
        try:
            explanation = explainer(rows, **kwargs)
        except TypeError:
            explanation = explainer(rows)
        values = _shap_values(explanation, len(rows.columns), len(rows))
        magnitudes = np.abs(values)
        if magnitudes.ndim == 3:
            magnitudes = magnitudes.mean(axis=2)
        importance = grouped_importance(rows.columns, magnitudes.mean(axis=0), spec.origin)
        local = _row_shap_explanations(explanation, rows, spec.origin, model, task, classes, positive_class)
        return importance, local, "available"
    except Exception:
        return None, None, "unsupported"
    finally:
        np.random.set_state(random_state)


# ------------------------------------------------------------------------------------------------ supervised
def _candidates(task: str, classes: int = 2, tune: bool = False) -> list[tuple[str, Any]]:
    small = classes > 5  # many classes multiply the cost of every tree
    if task == "regression":
        candidates = [
            ("Ridge regression", Pipeline([("scale", StandardScaler()), ("model", Ridge(alpha=1.0))])),
            ("Random forest", RandomForestRegressor(n_estimators=80, max_depth=10, min_samples_leaf=3, n_jobs=1, random_state=SEED)),
            ("Gradient boosting", HistGradientBoostingRegressor(max_iter=120, random_state=SEED)),
        ]
        if tune:
            candidates.extend([
                ("Ridge regression (alpha 10)", Pipeline([("scale", StandardScaler()), ("model", Ridge(alpha=10.0))])),
                ("Random forest (shallow)", RandomForestRegressor(n_estimators=100, max_depth=6, min_samples_leaf=5, n_jobs=1, random_state=SEED)),
                ("Gradient boosting (regularised)", HistGradientBoostingRegressor(max_iter=160, learning_rate=0.06, l2_regularization=2.0, random_state=SEED)),
            ])
        return candidates
    candidates = [
        ("Logistic regression", Pipeline([("scale", StandardScaler()), ("model", LogisticRegression(max_iter=400, class_weight="balanced"))])),
        ("Decision tree", DecisionTreeClassifier(max_depth=8, min_samples_leaf=3, class_weight="balanced", random_state=SEED)),
        ("Random forest", RandomForestClassifier(n_estimators=40 if small else 80, max_depth=8 if small else 10, min_samples_leaf=3, class_weight="balanced_subsample", n_jobs=1, random_state=SEED)),
        ("Gradient boosting", HistGradientBoostingClassifier(max_iter=40 if small else 120, random_state=SEED)),
    ]
    if tune:
        candidates.extend([
            ("Logistic regression (C 0.2)", Pipeline([("scale", StandardScaler()), ("model", LogisticRegression(C=0.2, max_iter=400, class_weight="balanced"))])),
            ("Random forest (shallow)", RandomForestClassifier(n_estimators=100, max_depth=5, min_samples_leaf=5, class_weight="balanced_subsample", n_jobs=1, random_state=SEED)),
            ("Gradient boosting (regularised)", HistGradientBoostingClassifier(max_iter=160, learning_rate=0.06, l2_regularization=2.0, random_state=SEED)),
        ])
    return candidates


def suggest_task(frame: pd.DataFrame, target: str) -> str:
    series = frame[target].dropna()
    numeric = pd.to_numeric(series, errors="coerce")
    if numeric.notna().mean() > 0.9 and numeric.nunique() > 12:
        return "regression"
    return "classification"


def _prepare_target(frame: pd.DataFrame, target: str, task: str) -> tuple[pd.DataFrame, pd.Series, list[str]]:
    if target not in frame.columns:
        raise AssistantError("Choose a target column from this file.")
    warnings_: list[str] = []
    present = frame[target].notna() & frame[target].astype("string").str.strip().ne("").fillna(False)
    data = frame[present]
    removed = len(frame) - len(data)
    if removed:
        warnings_.append(f"{removed} row(s) with a missing target were excluded.")
    if task == "regression":
        y = pd.to_numeric(data[target], errors="coerce")
        data, y = data[y.notna()], y[y.notna()]
        if y.nunique() < 3:
            raise AssistantError(f"“{target}” has too few distinct numbers for regression. Try classification.")
        if abs(float(y.skew())) > 3:
            warnings_.append(f"“{target}” is very skewed (a few huge values), so errors such as RMSE and MAPE are dominated by outliers. Consider filtering outliers or modelling a log of it.")
        return data, y.astype(float), warnings_
    y = data[target].astype("string").str.strip()
    counts = y.value_counts()
    if len(counts) > MAX_CLASSES:
        raise AssistantError(f"“{target}” has {len(counts)} distinct values; classification supports up to {MAX_CLASSES}. Try regression or another target.")
    small = counts[counts < 10].index
    if len(small):
        warnings_.append(f"{len(small)} rare class(es) with fewer than 10 rows were left out: {', '.join(map(str, small[:5]))}.")
    keep = y.isin(counts[counts >= 10].index)
    data, y = data[keep], y[keep]
    if y.nunique() < 2:
        raise AssistantError(f"“{target}” needs at least two classes with 10 or more rows each.")
    return data, y.astype(str), warnings_


def classification_metrics(y_test: pd.Series, predicted: np.ndarray, model: Any, X_test: pd.DataFrame,
                           classes: list[str], positive: Optional[str]) -> dict[str, Any]:
    binary = len(classes) == 2
    average = "binary" if binary else "weighted"
    kwargs = {"pos_label": positive} if binary else {}
    metrics: dict[str, Any] = {
        "accuracy": rounded(accuracy_score(y_test, predicted)),
        "precision": rounded(precision_score(y_test, predicted, average=average, zero_division=0, **kwargs)),
        "recall": rounded(recall_score(y_test, predicted, average=average, zero_division=0, **kwargs)),
        "f1": rounded(f1_score(y_test, predicted, average=average, zero_division=0, **kwargs)),
        "roc_auc": None,
    }
    proba = model.predict_proba(X_test)
    if binary:
        metrics["roc_auc"] = rounded(roc_auc_score(y_test == positive, proba[:, list(model.classes_).index(positive)]))
    elif set(y_test.unique()) == set(classes):
        metrics["roc_auc"] = rounded(roc_auc_score(y_test, proba, multi_class="ovr", average="macro", labels=list(model.classes_)))
    metrics["averaging"] = f"binary (positive class: {positive})" if binary else "weighted across classes"
    return metrics


def classification_eda(frame: pd.DataFrame, target: str) -> dict[str, Any]:
    """Bounded descriptive summaries; no individual feature values are returned."""
    numeric = [str(c) for c in frame.select_dtypes(include="number").columns
               if c != target and not private_column(str(c)) and not ID_LIKE_NAME.search(str(c))][:12]
    stats = []
    for column in numeric:
        values = pd.to_numeric(frame[column], errors="coerce").dropna()
        if values.empty:
            continue
        q1, q3 = values.quantile([0.25, 0.75])
        iqr = q3 - q1
        outliers = int(((values < q1 - 1.5 * iqr) | (values > q3 + 1.5 * iqr)).sum()) if iqr else 0
        stats.append([column, int(values.count()), rounded(values.mean()), rounded(values.std()),
                      rounded(values.min()), rounded(values.median()), rounded(values.max()), outliers])
    corr = frame[numeric].corr() if numeric else pd.DataFrame()
    return {
        "statistics": {"columns": ["Column", "Count", "Mean", "Std dev", "Min", "Median", "Max", "IQR outliers"],
                       "rows": jsonable(stats)},
        "correlation": {"labels": numeric, "matrix": jsonable(corr.to_numpy().tolist())},
        "note": "Up to 12 numeric columns; outliers use the 1.5×IQR rule and are not removed automatically. Correlation is descriptive, not causal.",
    }


def train_supervised(frame: pd.DataFrame, target: str, task: str, exclude: Sequence[str] = (), tune: bool = False,
                     three_model_workflow: bool = False) -> dict[str, Any]:
    """Train regression/classification candidates, pick the best by cross-validation, evaluate on a held-out test set."""
    if task not in {"regression", "classification"}:
        raise AssistantError("Unknown supervised task.")
    data, y, notes = _prepare_target(frame, target, task)
    if len(data) < MIN_ROWS:
        raise AssistantError(f"At least {MIN_ROWS} rows with a value for “{target}” are needed; found {len(data)}.")
    data, sampled = sample_rows(data)
    y = y.loc[data.index]
    stratify = y if task == "classification" and y.value_counts().min() >= 2 else None
    train_data, test_data, y_train, y_test = train_test_split(
        data, y, test_size=0.2, random_state=SEED, stratify=stratify
    )
    spec = FeatureSpec().fit(train_data, exclude=[target, *exclude])
    if not spec.feature_names():
        raise AssistantError("No usable input columns were found after removing identifiers, constants and personal data.")
    X_all = spec.transform(train_data)
    selected, selection = select_features(X_all, y_train if task == "regression" else pd.Series(pd.factorize(y_train)[0], index=y_train.index), task)
    if not selected:
        raise AssistantError("The input columns carry no signal to learn from.")
    X_train = X_all[selected]
    X_test = spec.transform(test_data)[selected]

    scoring = "neg_root_mean_squared_error" if task == "regression" else "f1_weighted"
    folds = (KFold if task == "regression" else StratifiedKFold)(n_splits=3, shuffle=True, random_state=SEED)
    pick = X_train.sample(n=min(len(X_train), SELECTION_ROWS), random_state=SEED)
    compared, best, best_score = [], None, -math.inf
    classes = sorted(y.unique()) if task == "classification" else []
    positive = y.value_counts().idxmin() if len(classes) == 2 else None
    candidates = _candidates(task, y.nunique(), tune=tune)
    if three_model_workflow:
        candidates = [(name, estimator) for name, estimator in candidates
                      if name in {"Logistic regression", "Decision tree", "Random forest"}]
    for name, estimator in candidates:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if task == "classification":
                    cv_data, cv_y = train_data.loc[pick.index], y_train.loc[pick.index]
                    scores = []
                    for train_indices, validation_indices in folds.split(cv_data, cv_y):
                        fold_train, fold_test = cv_data.iloc[train_indices], cv_data.iloc[validation_indices]
                        fold_y = cv_y.iloc[train_indices]
                        fold_spec = FeatureSpec().fit(fold_train, exclude=[target, *exclude])
                        fold_X = fold_spec.transform(fold_train)
                        fold_selected, _ = select_features(
                            fold_X, pd.Series(pd.factorize(fold_y)[0], index=fold_y.index), task
                        )
                        if not fold_selected:
                            raise ValueError("No usable input columns in a cross-validation fold")
                        fold_model = clone(estimator).fit(fold_X[fold_selected], fold_y)
                        fold_predicted = fold_model.predict(fold_spec.transform(fold_test)[fold_selected])
                        scores.append(f1_score(cv_y.iloc[validation_indices], fold_predicted,
                                               average="weighted", zero_division=0))
                    score = float(np.mean(scores))
                else:
                    score = float(np.mean(cross_val_score(estimator, pick, y_train.loc[pick.index], cv=folds, scoring=scoring)))
        except Exception as error:  # a failing candidate must not stop the others
            if three_model_workflow:
                raise AssistantError(f"{name} could not be trained ({type(error).__name__}). Check the dataset and target.") from error
            notes.append(f"{name} could not be trained ({type(error).__name__}).")
            continue
        compared.append({"model": name, "cv_score": rounded(-score if task == "regression" else score),
                         "metric": "RMSE (lower is better)" if task == "regression" else "weighted F1"})
        if task == "classification":
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    estimator.fit(X_train, y_train)
                candidate_predictions = estimator.predict(X_test)
                compared[-1].update(classification_metrics(y_test, candidate_predictions, estimator, X_test, classes, positive))
            except (ValueError, AttributeError) as error:
                raise AssistantError(f"{name} could not be evaluated ({type(error).__name__}). Check the dataset and target.") from error
            compared[-1]["confusion_matrix"] = {
                "labels": classes, "matrix": confusion_matrix(y_test, candidate_predictions, labels=classes).tolist()
            }
        if score > best_score:
            best, best_score = (name, estimator), score
    if best is None:
        raise AssistantError("No model could be trained on this data.")
    name, model = best
    if task == "regression":
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model.fit(X_train, y_train)
    predicted = model.predict(X_test)

    result: dict[str, Any] = {"task": task, "target": target, "model": name, "candidates": compared,
                              "rows_used": int(len(data)), "train_rows": int(len(X_train)), "test_rows": int(len(X_test)),
                              "sampled": sampled, "warnings": notes}
    if task == "regression":
        result["metrics"] = regression_metrics(y_test, predicted)
        table = pd.DataFrame({"actual": y_test.to_numpy(), "predicted": predicted})
        table["error"] = table["predicted"] - table["actual"]
        result["table"] = {"columns": ["actual", "predicted", "error"], "rows": jsonable(table.head(500).round(4).to_numpy().tolist())}
        scoring_name = "neg_root_mean_squared_error"
    else:
        metrics = classification_metrics(y_test, predicted, model, X_test, classes, positive)
        result["metrics"] = metrics
        result["classes"] = classes
        result["positive_class"] = positive
        result["confusion_matrix"] = {"labels": classes, "matrix": confusion_matrix(y_test, predicted, labels=classes).tolist()}
        result["class_balance"] = {str(k): int(v) for k, v in y.value_counts().items()}
        table = pd.DataFrame({"actual": y_test.to_numpy(), "predicted": predicted})
        table["correct"] = (table["actual"] == table["predicted"]).map({True: "yes", False: "no"})
        probabilities = model.predict_proba(X_test)
        for index, label in enumerate(model.classes_):
            table[f"probability: {label}"] = probabilities[:, index].round(4)
        result["table"] = {"columns": list(table.columns), "rows": jsonable(table.head(500).to_numpy().tolist())}
        result["eda"] = classification_eda(data, target)
        if positive is not None:
            notes.append(f"The less frequent class ({positive}) is treated as positive for binary precision, recall and F1; confirm that it is the intended outcome.")
        notes.append("Initial upload cleaning and label standardisation use the full dataset before the split; independently validate results to assess any resulting bias.")
        notes.append("This is a row-level split, not a patient-level or temporal split; repeated patients may appear in both sets.")
        notes.append("Models are selected by weighted F1 on training cross-validation, with preprocessing and feature selection fitted separately within each fold. Test results are held out.")
        notes.append("Associations are not causal or validated clinical risk factors. Do not use these predictions for clinical decisions without independent validation and clinician review.")
        scoring_name = "f1_weighted"

    # Explainability: permutation importance on held-out rows, grouped back to the source columns.
    check = X_test.sample(n=min(len(X_test), 1500), random_state=SEED)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        importance = permutation_importance(model, check, y_test.loc[check.index], n_repeats=3, random_state=SEED, scoring=scoring_name, n_jobs=1)
    result["importance"] = grouped_importance(selected, importance.importances_mean, spec.origin)
    result["importance_method"] = "permutation importance on held-out rows (drop in score when a column is shuffled)"
    shap_background = X_train.sample(n=min(len(X_train), SHAP_BACKGROUND_ROWS), random_state=SEED)
    shap_rows = check.sample(n=min(len(check), SHAP_GLOBAL_ROWS), random_state=SEED)
    shap_importance, shap_examples, shap_status = _compute_shap(
        model, shap_background, shap_rows, task, spec, classes, positive
    )
    explanation: dict[str, Any] = {
        "method": "SHAP" if shap_status == "available" else "permutation importance",
        "status": shap_status,
        "rows_explained": len(shap_examples or []),
        "global_importance": shap_importance,
        "examples": shap_examples,
    }
    if shap_status != "available":
        explanation["fallback"] = "Permutation feature importance remains available."
    result["explanation"] = explanation
    if shap_importance:
        result["shap_importance"] = shap_importance
    result["features"] = {
        "input_columns": spec.input_columns, "model_inputs": len(selected), "candidate_inputs": len(spec.feature_names()),
        "dropped": spec.report["dropped"], "protected": spec.report["protected"], "engineered": spec.report["engineered"],
        "selection": selection,
        "training_input_missing_cells": int(train_data[spec.input_columns].apply(
            lambda series: series.isna() | series.astype("string").str.strip().eq("").fillna(False)
        ).to_numpy().sum()) if spec.input_columns else 0,
        "test_input_missing_cells": int(test_data[spec.input_columns].apply(
            lambda series: series.isna() | series.astype("string").str.strip().eq("").fillna(False)
        ).to_numpy().sum()) if spec.input_columns else 0,
    }
    leaks = []
    for column in selected:
        if column in spec.numeric and task == "regression":
            correlation = abs(np.corrcoef(X_train[column], y_train)[0, 1]) if X_train[column].nunique() > 1 else 0
            if correlation > 0.98:
                leaks.append(column)
    for column in leaks[:3]:
        notes.append(f"“{column}” almost perfectly tracks “{target}”. Check it is not a copy or something known only afterwards (data leakage).")
    bundle = {"spec": spec, "selected": selected, "model": model, "task": task, "target": target,
              "classes": classes, "positive_class": positive, "numeric_ranges": {c: [float(X_train[c].min()), float(X_train[c].max())] for c in spec.numeric if c in X_train}}
    bundle["shap_status"] = shap_status
    if shap_status == "available":
        bundle["shap_background"] = shap_background
    return {"result": result, "bundle": bundle}


def train_deep_supervised(
    frame: pd.DataFrame, target: str, task: str, exclude: Sequence[str] = (), *,
    device: str = "auto", trials: int = 4, epochs: int = 20,
) -> dict[str, Any]:
    """Train bounded PyTorch MLP candidates through the same feature and report pipeline."""
    if task not in {"regression", "classification"}:
        raise AssistantError("Deep tabular learning supports regression and classification.")
    data, y, notes = _prepare_target(frame, target, task)
    if len(data) < MIN_ROWS:
        raise AssistantError(f"At least {MIN_ROWS} rows with a value for “{target}” are needed; found {len(data)}.")
    data, sampled = sample_rows(data)
    y = y.loc[data.index]
    spec = FeatureSpec().fit(data, exclude=[target, *exclude])
    X_all = spec.transform(data)
    selected, selection = select_features(
        X_all, y if task == "regression" else pd.Series(pd.factorize(y)[0], index=y.index), task
    )
    if not selected:
        raise AssistantError("No usable input columns were found after feature selection.")
    X = X_all[selected]
    stratify = y if task == "classification" and y.value_counts().min() >= 2 else None
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=SEED, stratify=stratify
    )
    try:
        from predictive_deep import DeepLearningError, search_torch_tabular
        search = search_torch_tabular(
            X_train, y_train, task=task, device=device, max_trials=trials,
            max_epochs=epochs, max_rows=min(len(X_train), MAX_TRAIN_ROWS),
        )
    except ImportError as error:
        raise AssistantError("The optional PyTorch engine is not installed on this server.") from error
    except DeepLearningError as error:
        raise AssistantError(str(error)) from error
    model = search.best_bundle
    raw_prediction = model.predict(X_test)
    if task == "classification":
        predicted = np.asarray(model.classes)[raw_prediction.argmax(axis=1)]
    else:
        predicted = raw_prediction
    classes = [str(item) for item in (model.classes or [])]
    positive: Optional[str] = None
    result: dict[str, Any] = {
        "task": task, "target": target, "model": f"PyTorch {model.model_type}",
        "device": search.device, "parameters": model.parameters, "candidates": search.candidates,
        "rows_used": int(search.rows_used), "train_rows": int(len(X_train)), "test_rows": int(len(X_test)),
        "sampled": sampled or search.sampled, "warnings": notes,
    }
    if task == "regression":
        result["metrics"] = regression_metrics(y_test, predicted)
        table = pd.DataFrame({"actual": y_test.to_numpy(), "predicted": predicted})
        table["error"] = table["predicted"] - table["actual"]
        result["table"] = {
            "columns": ["actual", "predicted", "error"],
            "rows": jsonable(table.head(500).round(4).to_numpy().tolist()),
        }
    else:
        binary = len(classes) == 2
        positive = str(y.value_counts().idxmin()) if binary else None
        average = "binary" if binary else "weighted"
        kwargs = {"pos_label": positive} if binary else {}
        metrics = {
            "accuracy": rounded(accuracy_score(y_test.astype(str), predicted.astype(str))),
            "precision": rounded(precision_score(y_test.astype(str), predicted.astype(str), average=average, zero_division=0, **kwargs)),
            "recall": rounded(recall_score(y_test.astype(str), predicted.astype(str), average=average, zero_division=0, **kwargs)),
            "f1": rounded(f1_score(y_test.astype(str), predicted.astype(str), average=average, zero_division=0, **kwargs)),
            "roc_auc": None,
        }
        try:
            if binary:
                index = classes.index(positive)
                metrics["roc_auc"] = rounded(roc_auc_score(y_test.astype(str) == positive, raw_prediction[:, index]))
            elif set(y_test.astype(str).unique()) == set(classes):
                metrics["roc_auc"] = rounded(roc_auc_score(
                    y_test.astype(str), raw_prediction, multi_class="ovr",
                    average="macro", labels=classes,
                ))
        except ValueError:
            pass
        metrics["averaging"] = "binary (positive class: %s)" % positive if binary else "weighted across classes"
        result["metrics"] = metrics
        result["classes"] = classes
        result["positive_class"] = positive
        result["confusion_matrix"] = {
            "labels": classes, "matrix": confusion_matrix(y_test.astype(str), predicted.astype(str), labels=classes).tolist()
        }
        result["class_balance"] = {str(k): int(v) for k, v in y.value_counts().items()}
        table = pd.DataFrame({"actual": y_test.astype(str).to_numpy(), "predicted": predicted.astype(str),})
        table["correct"] = (table["actual"] == table["predicted"]).map({True: "yes", False: "no"})
        result["table"] = {
            "columns": ["actual", "predicted", "correct"],
            "rows": jsonable(table.head(500).to_numpy().tolist()),
        }
    result["importance"] = []
    result["importance_method"] = "PyTorch training metadata; SHAP is not yet supported for this model"
    result["explanation"] = {
        "method": None, "status": "unsupported",
        "rows_explained": 0, "global_importance": [], "examples": [],
        "fallback": "Use the model metrics and validation comparison for this PyTorch candidate.",
    }
    result["features"] = {
        "input_columns": spec.input_columns, "model_inputs": len(selected),
        "candidate_inputs": len(spec.feature_names()), "dropped": spec.report["dropped"],
        "protected": spec.report["protected"], "engineered": spec.report["engineered"],
        "selection": selection,
    }
    bundle = {
        "engine": "torch", "spec": spec, "selected": selected, "model": model,
        "task": task, "target": target, "classes": classes, "positive_class": positive,
        "shap_status": "unsupported",
    }
    return {"result": result, "bundle": bundle}


def predict_rows(bundle: dict[str, Any], rows: pd.DataFrame) -> dict[str, Any]:
    """Score new rows with a stored supervised model (columns may be missing; they are filled as in training)."""
    spec: FeatureSpec = bundle["spec"]
    missing = [column for column in spec.input_columns if column not in rows.columns]
    X = spec.transform(rows)[bundle["selected"]]
    model = bundle["model"]
    raw_prediction = model.predict(X)
    if bundle.get("engine") == "torch" and bundle["task"] == "classification":
        prediction = np.asarray(bundle["classes"])[raw_prediction.argmax(axis=1)]
    else:
        prediction = raw_prediction
    out: dict[str, Any] = {"predictions": jsonable(prediction), "missing_columns": missing}
    if bundle.get("engine") == "torch" and bundle["task"] == "classification":
        proba = raw_prediction
        out["classes"] = [str(c) for c in bundle.get("classes", [])]
        out["probabilities"] = [[rounded(v) for v in row] for row in proba]
        out["confidence"] = [rounded(row.max()) for row in proba]
    elif bundle["task"] == "classification" and hasattr(model, "predict_proba"):
        proba = model.predict_proba(X)
        out["classes"] = [str(c) for c in model.classes_]
        out["probabilities"] = [[rounded(v) for v in row] for row in proba]
        out["confidence"] = [rounded(row.max()) for row in proba]
    background = bundle.get("shap_background")
    if background is not None and len(X):
        explain_rows = X.iloc[:SHAP_SCORE_ROWS]
        _, local, status = _compute_shap(
            model, background, explain_rows, bundle["task"], spec,
            bundle.get("classes", []), bundle.get("positive_class"),
        )
        out["explanation"] = {
            "method": "SHAP" if status == "available" else None,
            "status": status,
            "rows_explained": len(local or []),
            "rows_requested": len(X),
            "limited": len(X) > SHAP_SCORE_ROWS,
        }
        out["explanations"] = local
    else:
        out["explanation"] = {
            "method": None, "status": bundle.get("shap_status", "unavailable"),
            "rows_explained": 0, "rows_requested": len(X), "limited": False,
        }
        out["explanations"] = []
    return out


# ------------------------------------------------------------------------------------------------ unsupervised
def _unsupervised_matrix(frame: pd.DataFrame, exclude: Sequence[str] = ()) -> tuple[FeatureSpec, pd.DataFrame]:
    spec = FeatureSpec(max_levels=8).fit(frame, exclude=exclude, skip_dates=True)
    if not spec.feature_names():
        raise AssistantError("No usable columns were found after removing identifiers, constants and personal data.")
    X = spec.transform(frame)
    X = X.loc[:, X.nunique() > 1]
    if X.shape[1] == 0:
        raise AssistantError("The columns do not vary enough to group or compare rows.")
    return spec, X


def run_clustering(frame: pd.DataFrame, k: Optional[int] = None, exclude: Sequence[str] = ()) -> dict[str, Any]:
    data, sampled = sample_rows(frame.dropna(how="all"))
    if len(data) < MIN_ROWS:
        raise AssistantError(f"At least {MIN_ROWS} rows are needed to find groups.")
    spec, X = _unsupervised_matrix(data, exclude)
    scaler = StandardScaler().fit(X)
    Z = scaler.transform(X)
    notes: list[str] = []
    scores: list[dict[str, Any]] = []
    probe = np.random.RandomState(SEED).choice(len(Z), size=min(len(Z), 3000), replace=False)
    best_k, best_score = k, -1.0
    candidates = [k] if k else range(2, min(8, len(Z) // 10) + 1)
    for count in candidates:
        labels = KMeans(n_clusters=count, n_init=5, random_state=SEED).fit_predict(Z)
        score = float(silhouette_score(Z[probe], labels[probe])) if len(set(labels[probe])) > 1 else -1.0
        scores.append({"k": int(count), "silhouette": rounded(score)})
        if k is None and score > best_score:
            best_k, best_score = count, score
    final = KMeans(n_clusters=int(best_k), n_init=10, random_state=SEED).fit(Z)
    labels = final.labels_
    overall = pd.DataFrame(Z, columns=X.columns)
    profile = []
    numeric = [c for c in spec.numeric if c in X.columns]
    for cluster in range(int(best_k)):
        mask = labels == cluster
        zmean = overall[mask].mean()
        top = zmean.abs().sort_values(ascending=False).head(3).index.tolist()
        traits = []
        for name in top:
            source = spec.origin.get(name, name)
            high = zmean[name] > 0
            traits.append(f"{'higher' if high else 'lower'} {name.replace('=', ' = ')}" if "=" in name else f"{'higher' if high else 'lower'} {source}")
        means = {c: rounded(data.loc[data.index[mask], c].mean(), 2) for c in numeric[:6]} if numeric else {}
        profile.append({"cluster": cluster + 1, "size": int(mask.sum()), "share": rounded(mask.mean()), "traits": traits, "means": means})
    order = sorted(profile, key=lambda item: item["size"], reverse=True)
    result = {
        "task": "clustering", "model": "K-means", "k": int(best_k), "silhouette": rounded(best_score if k is None else scores[0]["silhouette"]),
        "k_search": scores, "rows_used": int(len(data)), "sampled": sampled, "segments": order, "warnings": notes,
        "metrics": {"clusters": int(best_k), "silhouette": rounded(best_score if k is None else scores[0]["silhouette"])},
        "features": {"input_columns": spec.input_columns, "dropped": spec.report["dropped"], "protected": spec.report["protected"], "engineered": spec.report["engineered"]},
        "numeric_columns": numeric[:6],
    }
    result["table"] = {"columns": ["cluster", "size", "share", "traits"],
                       "rows": [[s["cluster"], s["size"], s["share"], "; ".join(s["traits"])] for s in order]}
    bundle = {"spec": spec, "columns": list(X.columns), "scaler": scaler, "model": final, "task": "clustering"}
    return {"result": result, "bundle": bundle}


def run_segmentation(frame: pd.DataFrame, customer: str, date_column: str, value_column: str, k: int = 4) -> dict[str, Any]:
    """RFM customer segmentation: recency, frequency and monetary value, grouped with K-means and named by rank."""
    for column in (customer, date_column, value_column):
        if column not in frame.columns:
            raise AssistantError("Choose a customer, date and amount column from this file.")
    data = frame[[customer, date_column, value_column]].copy()
    data[date_column] = pd.to_datetime(data[date_column], errors="coerce")
    data[value_column] = pd.to_numeric(data[value_column], errors="coerce")
    data = data.dropna()
    if data[customer].nunique() < max(20, k * 5):
        raise AssistantError("Too few distinct customers for segmentation (need at least 20).")
    now = data[date_column].max() + pd.Timedelta(days=1)
    rfm = data.groupby(customer).agg(recency=(date_column, lambda s: (now - s.max()).days), frequency=(date_column, "count"),
                                     monetary=(value_column, "sum"))
    if len(rfm) > MAX_TRAIN_ROWS:
        rfm = rfm.sample(n=MAX_TRAIN_ROWS, random_state=SEED)
    transformed = np.column_stack([np.log1p(rfm["recency"]), np.log1p(rfm["frequency"]), np.log1p(rfm["monetary"].clip(lower=0))])
    scaler = StandardScaler().fit(transformed)
    Z = scaler.transform(transformed)
    k = max(2, min(int(k), 8, len(rfm) // 5))
    model = KMeans(n_clusters=k, n_init=10, random_state=SEED).fit(Z)
    rfm["segment_id"] = model.labels_
    rfm["score"] = -Z[:, 0] + Z[:, 1] + Z[:, 2]
    ranking = rfm.groupby("segment_id")["score"].mean().sort_values(ascending=False).index.tolist()
    names = {2: ["Best customers", "Lapsing customers"], 3: ["Best customers", "Core customers", "Lapsing customers"],
             4: ["Champions", "Loyal customers", "At risk", "Lost"]}.get(k, [f"Segment {i + 1}" for i in range(k)])
    label = {segment: names[i] for i, segment in enumerate(ranking)}
    rfm["segment"] = rfm["segment_id"].map(label)
    total = float(rfm["monetary"].sum()) or 1.0
    segments = []
    for segment in [label[s] for s in ranking]:
        part = rfm[rfm["segment"] == segment]
        segments.append({"segment": segment, "customers": int(len(part)), "share": rounded(len(part) / len(rfm)),
                         "avg_recency_days": rounded(part["recency"].mean(), 1), "avg_frequency": rounded(part["frequency"].mean(), 1),
                         "avg_monetary": rounded(part["monetary"].mean(), 2), "revenue_share": rounded(part["monetary"].sum() / total)})
    result = {"task": "segmentation", "model": "RFM + K-means", "k": k, "customer_column": customer, "date_column": date_column,
              "value_column": value_column, "rows_used": int(len(data)), "customers": int(len(rfm)), "segments": segments, "warnings": [],
              "metrics": {"segments": k, "customers": int(len(rfm))},
              "table": {"columns": ["segment", "customers", "share", "avg_recency_days", "avg_frequency", "avg_monetary", "revenue_share"],
                        "rows": [[s["segment"], s["customers"], s["share"], s["avg_recency_days"], s["avg_frequency"], s["avg_monetary"], s["revenue_share"]] for s in segments]}}
    bundle = {"task": "segmentation", "scaler": scaler, "model": model, "label": {int(k_): v for k_, v in label.items()}}
    return {"result": result, "bundle": bundle}


def run_anomaly(
    frame: pd.DataFrame, contamination: float = 0.02, exclude: Sequence[str] = (),
    engine: str = "classic", device: str = "auto", trials: int = 4, epochs: int = 20,
) -> dict[str, Any]:
    if not 0.001 <= contamination <= 0.2:
        raise AssistantError("Expected share of anomalies must be between 0.1% and 20%.")
    data, sampled = sample_rows(frame.dropna(how="all"))
    if len(data) < MIN_ROWS:
        raise AssistantError(f"At least {MIN_ROWS} rows are needed to look for anomalies.")
    spec, X = _unsupervised_matrix(data, exclude)
    deep_result = None
    if engine == "deep":
        try:
            from predictive_deep import DeepLearningError, search_torch_autoencoder_anomaly
            deep_result = search_torch_autoencoder_anomaly(
                X, contamination=contamination, device=device, max_trials=trials,
                max_epochs=epochs, max_rows=MAX_TRAIN_ROWS,
            )
        except ImportError as error:
            raise AssistantError("The optional PyTorch engine is not installed on this server.") from error
        except DeepLearningError as error:
            raise AssistantError(str(error)) from error
        model = deep_result.best_bundle
        score = model.score_samples(X)
        flagged = model.predict(X) == 1
    else:
        model = IsolationForest(n_estimators=150, contamination=contamination, random_state=SEED, n_jobs=1).fit(X)
        score = -model.score_samples(X)
        flagged = model.predict(X) == -1
    numeric = [c for c in spec.numeric if c in X.columns]
    median = X[numeric].median() if numeric else pd.Series(dtype=float)
    spread = (X[numeric].quantile(0.75) - X[numeric].quantile(0.25)).replace(0, np.nan) if numeric else pd.Series(dtype=float)
    shown = [c for c in data.columns if not private_column(c)][:6]
    rows = []
    for position in np.argsort(score)[::-1][:25]:
        index = X.index[position]
        deviations = ((X.loc[index, numeric] - median) / spread).abs().dropna().sort_values(ascending=False) if numeric else pd.Series(dtype=float)
        reason = "; ".join(f"{name}={rounded(data.loc[index, name], 2)} (typical {rounded(median[name], 2)})" for name in deviations.head(2).index) or "unusual combination of values"
        rows.append([jsonable(index), rounded(score[position]), reason] + [jsonable(data.loc[index, c]) for c in shown])
    result = {
        "task": "anomaly", "model": "PyTorch autoencoder" if deep_result else "Isolation forest",
        "rows_used": int(len(data)), "sampled": sampled or bool(deep_result and deep_result.sampled), "warnings": [],
        "anomalies": int(flagged.sum()), "rate": rounded(flagged.mean()), "contamination": contamination,
        "metrics": {"anomalies": int(flagged.sum()), "anomaly_rate": rounded(flagged.mean())},
        "columns_shown": shown, "table": {"columns": ["row", "score", "why_unusual", *shown], "rows": rows},
        "features": {"input_columns": spec.input_columns, "dropped": spec.report["dropped"], "protected": spec.report["protected"], "engineered": spec.report["engineered"]},
    }
    if deep_result:
        result["device"] = deep_result.device
        result["candidates"] = deep_result.candidates
        result["metrics"].update(deep_result.best_bundle.metrics)
    bundle = {
        "spec": spec, "columns": list(X.columns), "model": model, "task": "anomaly",
        "engine": "torch" if deep_result else "classic",
    }
    return {"result": result, "bundle": bundle}


# ------------------------------------------------------------------------------------------------ forecasting
FREQUENCIES = {"D": ("D", 7), "W": ("W", 52), "M": ("MS", 12), "Q": ("QS", 4)}


def infer_frequency(dates: pd.Series) -> str:
    unique = np.sort(dates.dropna().dt.normalize().unique())
    if len(unique) < 3:
        return "M"
    gap = float(np.median(np.diff(unique)) / np.timedelta64(1, "D"))
    return "D" if gap <= 1.5 else "W" if gap <= 10 else "M" if gap <= 45 else "Q"


def _seasonal_regression(train: np.ndarray, steps: int, period: int) -> np.ndarray:
    n = len(train)
    t = np.arange(n)
    columns = [np.ones(n), t]
    if period > 1 and n >= 2 * period:
        columns += [(t % period == p).astype(float) for p in range(1, period)]
    A = np.column_stack(columns)
    beta, *_ = np.linalg.lstsq(A, train, rcond=None)
    future = np.arange(n, n + steps)
    F = [np.ones(steps), future]
    if period > 1 and n >= 2 * period:
        F += [(future % period == p).astype(float) for p in range(1, period)]
    return np.column_stack(F) @ beta


def _forecast_with(name: str, train: np.ndarray, steps: int, period: int) -> np.ndarray:
    from statsmodels.tsa.holtwinters import ExponentialSmoothing

    seasonal = period > 1 and len(train) >= 2 * period
    if name == "Seasonal naive":
        return np.array([train[len(train) - period + (i % period)] for i in range(steps)]) if seasonal else np.repeat(train[-1], steps)
    if name == "Trend + seasonal regression":
        return _seasonal_regression(train, steps, period)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fit = ExponentialSmoothing(
            train, trend="add" if name != "Exponential smoothing (level)" else None, damped_trend=name != "Exponential smoothing (level)",
            seasonal="add" if seasonal else None, seasonal_periods=period if seasonal else None, initialization_method="estimated",
        ).fit()
    return np.asarray(fit.forecast(steps))


def run_forecast(
    frame: pd.DataFrame, date_column: str, value_column: str, horizon: int = 6,
    how: str = "sum", frequency: Optional[str] = None, engine: str = "classic",
    device: str = "auto", trials: int = 4, epochs: int = 20,
    model_types: Sequence[str] = ("mlp", "lstm", "gru", "cnn", "transformer"),
) -> dict[str, Any]:
    if date_column not in frame.columns or value_column not in frame.columns:
        raise AssistantError("Choose a date column and a numeric value column from this file.")
    if how not in {"sum", "mean", "count"}:
        raise AssistantError("Aggregate with sum, mean or count.")
    horizon = max(1, min(int(horizon), 36))
    data = frame[[date_column, value_column]].copy()
    data[date_column] = pd.to_datetime(data[date_column], errors="coerce")
    data[value_column] = pd.to_numeric(data[value_column], errors="coerce")
    data = data.dropna(subset=[date_column])
    data = data[(data[date_column] >= "1990-01-01")]
    if data.empty:
        raise AssistantError("The date column has no readable dates.")
    freq = frequency or infer_frequency(data[date_column])
    unit = PERIOD_NAMES.get(freq, "period")
    if freq not in FREQUENCIES:
        raise AssistantError("Frequency must be D, W, M or Q.")
    alias, period = FREQUENCIES[freq]
    grouped = data.set_index(date_column)[value_column].resample(alias)
    series = grouped.count() if how == "count" else (grouped.sum(min_count=1) if how == "sum" else grouped.mean())
    series = series.astype(float)
    notes: list[str] = []
    last_date = data[date_column].max()
    period_end = series.index[-1] + pd.tseries.frequencies.to_offset(alias) - pd.Timedelta(days=1)
    if len(series) >= 12 and freq in {"W", "M", "Q"} and last_date.normalize() < period_end.normalize():
        notes.append(f"The last {unit} ({series.index[-1].date()}) is incomplete and was left out so it does not look like a drop.")
        series = series.iloc[:-1]
    if how in {"sum", "count"}:
        series = series.fillna(0.0)
    else:
        series = series.interpolate().ffill().bfill()
    if len(series) < 8:
        raise AssistantError(f"Only {len(series)} {unit}(s) of history; at least 8 are needed to forecast.")
    values = series.to_numpy()
    n = len(values)
    backtest = min(horizon, max(3, n // 5))
    train, hold = values[:-backtest], values[-backtest:]
    names = ["Seasonal naive", "Exponential smoothing (level)", "Exponential smoothing (damped trend)", "Trend + seasonal regression"]
    results, errors = [], {}
    deep_result = None
    deep_future = None
    if engine == "deep":
        try:
            from predictive_deep import DeepLearningError, search_torch_sequence_forecaster
            lookback = min(12, max(2, len(train) - 4))
            if lookback < 2:
                raise AssistantError("The series needs more history for a deep forecast.")
            deep_backtest = search_torch_sequence_forecaster(
                train, lookback=lookback, horizon=backtest, model_types=model_types,
                max_trials=trials, max_epochs=epochs, max_rows=min(MAX_TRAIN_ROWS, 10_000),
                device=device,
            )
            predicted = np.asarray(deep_backtest["predictions"])
            deep_name = "PyTorch " + deep_backtest["search"].best_bundle.model_type
            errors[deep_name] = predicted
            results.append({"model": deep_name, **regression_metrics(hold, predicted)})
            results[-1]["architecture_candidates"] = deep_backtest["search"].candidates
            deep_result = search_torch_sequence_forecaster(
                values, lookback=lookback, horizon=horizon,
                model_types=(deep_backtest["search"].best_bundle.model_type,),
                max_trials=trials, max_epochs=epochs, max_rows=min(MAX_TRAIN_ROWS, 10_000),
                device=device,
            )
            deep_future = np.asarray(deep_result["predictions"])
        except ImportError as error:
            raise AssistantError("The optional PyTorch engine is not installed on this server.") from error
        except DeepLearningError as error:
            raise AssistantError(str(error)) from error
    else:
        for name in names:
            try:
                predicted = _forecast_with(name, train, backtest, period)
                errors[name] = predicted
                results.append({"model": name, **regression_metrics(hold, predicted)})
            except Exception as error:
                notes.append(f"{name} could not be fitted ({type(error).__name__}).")
    results = [r for r in results if r["rmse"] is not None]
    if not results:
        raise AssistantError("No forecasting model could be fitted to this series.")
    best = min(results, key=lambda r: r["rmse"])
    future = deep_future if deep_result is not None else _forecast_with(best["model"], values, horizon, period)
    if (series >= 0).all():
        future = np.maximum(future, 0)
    sigma = best["rmse"] or 0.0
    index = pd.date_range(series.index[-1], periods=horizon + 1, freq=alias)[1:]

    seasonal_info: Optional[dict[str, Any]] = None
    trend_strength = None
    components = None
    if period > 1 and n >= 2 * period:
        from statsmodels.tsa.seasonal import seasonal_decompose

        parts = seasonal_decompose(series, model="additive", period=period, extrapolate_trend="freq")
        resid = parts.resid.dropna()
        trend_strength = max(0.0, 1 - resid.var() / (parts.trend.dropna() + resid).var()) if len(resid) > 2 else None
        strength = max(0.0, 1 - resid.var() / (parts.seasonal.loc[resid.index] + resid).var()) if len(resid) > 2 else None
        cycle = parts.seasonal.iloc[:period]
        if freq == "M":
            labels = [MONTH_NAMES[d.month - 1] for d in series.index[:period]]
        elif freq == "D":
            labels = [d.strftime("%A") for d in series.index[:period]]
        else:
            labels = [f"period {i + 1}" for i in range(period)]
        seasonal_info = {"period": period, "strength": rounded(strength), "peak": labels[int(np.argmax(cycle.to_numpy()))],
                         "trough": labels[int(np.argmin(cycle.to_numpy()))], "amplitude": rounded(float(cycle.max() - cycle.min()))}
        components = {"trend": [rounded(v, 2) for v in parts.trend.to_numpy()], "seasonal": [rounded(v, 2) for v in parts.seasonal.to_numpy()]}
    else:
        notes.append(f"Seasonality was not analysed: it needs at least two full cycles ({2 * period} {unit}s); there are {n}.")
    slope = float(np.polyfit(np.arange(n), values, 1)[0])
    mean = float(np.mean(np.abs(values))) or 1.0
    pct = slope / mean * 100
    direction = "rising" if pct > 0.5 else "falling" if pct < -0.5 else "flat"

    window = min(n, len(future), max(3, period if period <= 12 else 6))
    recent = values[-window:]
    change = (float(np.mean(future[:window])) / float(np.mean(recent)) - 1) * 100 if float(np.mean(recent)) else None
    dates = [d.date().isoformat() for d in series.index]
    result = {
        "task": "forecast", "target": value_column, "date_column": date_column, "aggregate": how, "frequency": freq, "period_name": unit, "periods": n,
        "horizon": horizon, "model": best["model"], "candidates": results, "warnings": notes, "rows_used": int(len(data)),
        "metrics": {k: best[k] for k in ("rmse", "mae", "mape", "r2")},
        "backtest": {"periods": int(backtest), "dates": dates[-backtest:], "actual": [rounded(v, 2) for v in hold],
                     "predicted": [rounded(v, 2) for v in errors.get(best["model"], [])]},
        "history": {"dates": dates, "values": [rounded(v, 2) for v in values]},
        "forecast": {"dates": [d.date().isoformat() for d in index], "values": [rounded(v, 2) for v in future],
                     "lower": [rounded(v - 1.96 * sigma, 2) for v in future], "upper": [rounded(v + 1.96 * sigma, 2) for v in future],
                     "interval": "approximate 95% band from the back-test error"},
        "trend": {"direction": direction, "pct_per_period": rounded(pct, 2), "strength": rounded(trend_strength)},
        "seasonality": seasonal_info, "components": components, "expected_change_pct": rounded(change, 1), "change_window": int(window),
    }
    if deep_result is not None:
        result["device"] = deep_result["search"].device
        result["parameters"] = deep_result["search"].best_bundle.parameters
        notes.append("PyTorch architecture search used a recursive sequence forecast.")
    shown = min(n, 24)
    rows = [[dates[n - shown + i], rounded(values[n - shown + i], 2), None, None, None] for i in range(shown)]
    rows += [[result["forecast"]["dates"][i], None, result["forecast"]["values"][i], result["forecast"]["lower"][i], result["forecast"]["upper"][i]] for i in range(horizon)]
    result["table"] = {"columns": ["period", "actual", "forecast", "lower_95", "upper_95"], "rows": rows}
    bundle = {
        "task": "forecast", "model_name": best["model"], "period": period, "frequency": freq,
        "engine": engine, "model": deep_result["search"].best_bundle if deep_result is not None else None,
    }
    return {"result": result, "bundle": bundle}


# ------------------------------------------------------------------------------------------------ inference for stored models
def score_unsupervised(bundle: dict[str, Any], rows: pd.DataFrame) -> dict[str, Any]:
    task = bundle["task"]
    if task == "clustering":
        X = bundle["spec"].transform(rows).reindex(columns=bundle["columns"], fill_value=0.0)
        return {"predictions": [int(c) + 1 for c in bundle["model"].predict(bundle["scaler"].transform(X))]}
    if task == "anomaly":
        X = bundle["spec"].transform(rows).reindex(columns=bundle["columns"], fill_value=0.0)
        model = bundle["model"]
        flagged = model.predict(X) == (1 if bundle.get("engine") == "torch" else -1)
        scores = model.score_samples(X)
        if bundle.get("engine") != "torch":
            scores = -scores
        return {"predictions": ["anomaly" if f else "normal" for f in flagged], "scores": [rounded(s) for s in scores]}
    raise AssistantError("This kind of model does not score new rows. Forecasts and segments are re-run on new data.")


def run_task(frame: pd.DataFrame, params: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one run from validated parameters. Returns {"result": ..., "bundle": ...}."""
    task = params.get("task")
    if task not in TASKS:
        raise AssistantError("Choose a task: regression, classification, clustering, segmentation, anomaly or forecast.")
    exclude = [c for c in params.get("exclude", []) if c in frame.columns]
    if task in {"regression", "classification"}:
        if params.get("engine") == "deep":
            return train_deep_supervised(
                frame, str(params.get("target") or ""), task, exclude,
                device=str(params.get("device") or "auto"), trials=int(params.get("trials") or 4),
                epochs=int(params.get("epochs") or 20),
            )
        return train_supervised(frame, str(params.get("target") or ""), task, exclude, bool(params.get("tune")),
                                bool(params.get("three_model_workflow")))
    if task == "clustering":
        k = params.get("k")
        return run_clustering(frame, int(k) if k else None, exclude)
    if task == "segmentation":
        return run_segmentation(frame, str(params.get("customer_column") or ""), str(params.get("date_column") or ""),
                                str(params.get("value_column") or ""), int(params.get("k") or 4))
    if task == "anomaly":
        return run_anomaly(
            frame, float(params.get("contamination") or 0.02), exclude,
            str(params.get("engine") or "classic"), str(params.get("device") or "auto"),
            int(params.get("trials") or 4), int(params.get("epochs") or 20),
        )
    model_types = params.get("model_types") or ("mlp", "lstm", "gru", "cnn", "transformer")
    return run_forecast(
        frame, str(params.get("date_column") or ""), str(params.get("value_column") or ""),
        int(params.get("horizon") or 6), str(params.get("aggregate") or "sum"),
        params.get("frequency") or None, str(params.get("engine") or "classic"),
        str(params.get("device") or "auto"), int(params.get("trials") or 4),
        int(params.get("epochs") or 20), tuple(model_types),
    )
