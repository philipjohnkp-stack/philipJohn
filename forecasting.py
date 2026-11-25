"""Deterministic trend and forecast for time-series results (no AI involved)."""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Sequence

MIN_POINTS = 4
HORIZON = 3


def _next_labels(labels: Sequence[str], count: int) -> list[str]:
    last = labels[-1].strip()
    if re.fullmatch(r"\d{4}", last):
        return [str(int(last) + step) for step in range(1, count + 1)]
    month = re.fullmatch(r"(\d{4})-(\d{2})", last)
    if month:
        year, number = int(month[1]), int(month[2])
        result = []
        for _ in range(count):
            number += 1
            if number > 12:
                year, number = year + 1, 1
            result.append(f"{year}-{number:02d}")
        return result
    quarter = re.fullmatch(r"(\d{4})[- ]?Q([1-4])", last, re.IGNORECASE)
    if quarter:
        year, number = int(quarter[1]), int(quarter[2])
        result = []
        for _ in range(count):
            number += 1
            if number > 4:
                year, number = year + 1, 1
            result.append(f"{year}-Q{number}")
        return result
    try:
        dates = [date.fromisoformat(label.strip()[:10]) for label in labels[-2:]]
    except ValueError:
        return [f"Next period {step}" for step in range(1, count + 1)]
    step = (dates[1] - dates[0]).days if len(dates) == 2 and dates[1] > dates[0] else 1
    return [(dates[-1] + timedelta(days=step * index)).isoformat() for index in range(1, count + 1)]


def trend_forecast(chart: dict[str, Any] | None) -> dict[str, Any] | None:
    """Least-squares trend over an ordered time series chart; None when not a usable series."""
    if not chart or chart.get("kind") != "line" or chart.get("note"):
        return None
    labels, values = list(chart["labels"]), [float(value) for value in chart["values"]]
    if len(values) < MIN_POINTS or len(set(labels)) != len(labels) or labels != sorted(labels):
        return None
    count = len(values)
    mean_x, mean_y = (count - 1) / 2, sum(values) / count
    spread = sum((index - mean_x) ** 2 for index in range(count))
    slope = sum((index - mean_x) * (value - mean_y) for index, value in enumerate(values)) / spread
    intercept = mean_y - slope * mean_x
    fitted = [intercept + slope * index for index in range(count)]
    total = sum((value - mean_y) ** 2 for value in values)
    residual = sum((value - fit) ** 2 for value, fit in zip(values, fitted))
    r_squared = 1.0 if total == 0 else max(0.0, 1 - residual / total)
    change = None if values[0] == 0 else (values[-1] - values[0]) / abs(values[0]) * 100
    forecast = [
        {"label": label, "value": round(intercept + slope * (count - 1 + step), 2)}
        for step, label in enumerate(_next_labels(labels, HORIZON), 1)
    ]
    direction = "flat" if abs(slope) < 1e-9 or (mean_y and abs(slope / mean_y) < 0.005) else ("rising" if slope > 0 else "falling")
    return {
        "direction": direction, "slope_per_period": round(slope, 4), "r_squared": round(r_squared, 3),
        "change_percent": None if change is None else round(change, 1), "points": count,
        "first": {"label": labels[0], "value": values[0]}, "last": {"label": labels[-1], "value": values[-1]},
        "forecast": forecast, "method": "Linear least-squares trend over the returned periods",
    }


def trend_sentence(trend: dict[str, Any]) -> str:
    change = "" if trend["change_percent"] is None else f" ({trend['change_percent']:+.1f}% from {trend['first']['label']} to {trend['last']['label']})"
    upcoming = ", ".join(f"{item['label']}: {item['value']:,.2f}".rstrip("0").rstrip(".") for item in trend["forecast"])
    return (
        f"Trend: {trend['direction']}, about {trend['slope_per_period']:+,.2f} per period{change}; "
        f"fit R² {trend['r_squared']:.2f}. If the trend continues: {upcoming}. "
        "This is a simple statistical projection, not a guarantee."
    )


def forecast_check(trend: dict[str, Any]) -> dict[str, str]:
    reliable = trend["points"] >= 6 and trend["r_squared"] >= 0.6
    return {
        "key": "forecast", "name": "Forecast reliability", "status": "pass" if reliable else "warn",
        "detail": f"Linear fit over {trend['points']} periods with R² {trend['r_squared']:.2f}.",
        "recommendation": "" if reliable else
        "Treat the projection as indicative only; add more periods or check for seasonality before relying on it.",
    }
