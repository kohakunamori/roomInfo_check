"""Robust consumption analytics for the dashboard.

The forecast intentionally ignores upward meter jumps (recharges), rejects long
sampling gaps, aggregates consumption by day, clips daily outliers using MAD,
and weights recent days more heavily.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import exp, log
from statistics import median
from typing import Iterable


SECONDS_PER_DAY = 86400.0


def predictive_alert_due(forecast: dict | None, *, lead_days: float) -> bool:
    if not forecast or float(lead_days) <= 0:
        return False
    confidence = str(forecast.get("confidence") or "").lower()
    if confidence not in {"medium", "high"}:
        return False
    try:
        days_left = float(forecast.get("days_left"))
    except (TypeError, ValueError):
        return False
    return 0.0 < days_left <= float(lead_days)


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _weighted_mean(values: list[float], weights: list[float]) -> float | None:
    total = sum(weights)
    if not values or total <= 0:
        return None
    return sum(v * w for v, w in zip(values, weights)) / total


def daily_usage_series(
    rows: Iterable[dict],
    *,
    key: str = "electricity",
    min_interval_minutes: float = 5.0,
    max_gap_hours: float = 6.0,
    min_day_coverage_hours: float = 8.0,
    increase_tolerance: float = 0.02,
) -> tuple[list[dict], dict]:
    """Turn irregular remaining-value samples into normalized daily usage.

    Only downward movement is usage. Upward movement beyond the small noise
    tolerance is treated as a recharge/reset boundary and is not charged as
    negative consumption.
    """

    points: list[tuple[datetime, float]] = []
    for row in rows:
        ts = _parse_ts(row.get("ts"))
        value = _float(row.get(key))
        if ts is not None and value is not None:
            points.append((ts, value))
    points.sort(key=lambda item: item[0])

    buckets: dict[str, dict] = {}
    recharge_segments = 0
    ignored_gaps = 0
    valid_intervals = 0

    for (prev_ts, prev_value), (cur_ts, cur_value) in zip(points, points[1:]):
        hours = (cur_ts - prev_ts).total_seconds() / 3600.0
        if hours < min_interval_minutes / 60.0 or hours > max_gap_hours:
            ignored_gaps += 1
            continue

        decline = prev_value - cur_value
        if decline < -increase_tolerance:
            recharge_segments += 1
            continue

        day = cur_ts.date().isoformat()
        bucket = buckets.setdefault(
            day,
            {"date": day, "usage": 0.0, "coverage_hours": 0.0, "intervals": 0},
        )
        bucket["coverage_hours"] += hours
        bucket["intervals"] += 1
        # Tiny upward fluctuations are noise, not negative use.
        bucket["usage"] += max(0.0, decline)
        valid_intervals += 1

    days: list[dict] = []
    for day in sorted(buckets):
        bucket = buckets[day]
        coverage = bucket["coverage_hours"]
        if coverage < min_day_coverage_hours:
            continue
        rate = bucket["usage"] * 24.0 / coverage if coverage > 0 else 0.0
        days.append(
            {
                **bucket,
                "rate": rate,
            }
        )

    return days, {
        "point_count": len(points),
        "valid_intervals": valid_intervals,
        "recharge_segments": recharge_segments,
        "ignored_gaps": ignored_gaps,
        "coverage_hours": sum(day["coverage_hours"] for day in days),
    }


def _robust_daily_rate(days: list[dict], *, half_life_days: float = 5.0) -> tuple[float | None, dict]:
    if not days:
        return None, {"median": None, "mad": None, "clipped_days": 0}

    rates = [max(0.0, float(day["rate"])) for day in days]
    center = median(rates)
    deviations = [abs(rate - center) for rate in rates]
    mad = median(deviations)
    robust_sigma = 1.4826 * mad

    if robust_sigma > 1e-9:
        low = max(0.0, center - 3.5 * robust_sigma)
        high = center + 3.5 * robust_sigma
    else:
        # MAD can be zero with quantized meters. Keep a generous ceiling so a
        # single corrupted day still cannot dominate the forecast.
        low = 0.0
        high = max(center * 3.0, center + 1.0, 1.0)

    clipped = [min(max(rate, low), high) for rate in rates]
    latest = max(datetime.fromisoformat(day["date"]) for day in days)
    weights = []
    for day in days:
        current = datetime.fromisoformat(day["date"])
        age_days = max(0.0, (latest - current).total_seconds() / SECONDS_PER_DAY)
        weights.append(exp(-log(2.0) * age_days / max(half_life_days, 0.5)))

    estimate = _weighted_mean(clipped, weights)
    return estimate, {
        "median": center,
        "mad": mad,
        "robust_sigma": robust_sigma,
        "clipped_days": sum(abs(a - b) > 1e-9 for a, b in zip(rates, clipped)),
    }


def backtest_daily_usage(
    rows: Iterable[dict],
    *,
    key: str = "electricity",
    candidate_half_lives: tuple[float, ...] = (2.0, 3.0, 5.0, 7.0, 10.0, 14.0),
    min_train_days: int = 3,
) -> dict:
    """Walk-forward one-day usage backtest used to calibrate recency weighting.

    The target is next-day normalized consumption rather than a literal
    depletion date. Dorm balances are recharged repeatedly, so next-day usage
    gives many more independent validation points and directly measures the
    daily rate that drives the depletion forecast.
    """

    rows = list(rows)
    days, _ = daily_usage_series(rows, key=key)
    min_train_days = max(2, int(min_train_days))
    candidates = []

    for half_life in candidate_half_lives:
        half_life = max(0.5, float(half_life))
        abs_errors: list[float] = []
        pct_errors: list[float] = []
        for idx in range(min_train_days, len(days)):
            predicted, _ = _robust_daily_rate(
                days[:idx], half_life_days=half_life
            )
            actual = max(0.0, float(days[idx]["rate"]))
            if predicted is None:
                continue
            error = abs(predicted - actual)
            abs_errors.append(error)
            # Avoid meaningless percentage error on nearly-zero consumption.
            if actual > 0.10:
                pct_errors.append(error / actual)

        if abs_errors:
            candidates.append(
                {
                    "half_life_days": half_life,
                    "evaluated_days": len(abs_errors),
                    "mae": sum(abs_errors) / len(abs_errors),
                    "mape": (
                        100.0 * sum(pct_errors) / len(pct_errors)
                        if pct_errors
                        else None
                    ),
                }
            )

    eligible = [item for item in candidates if item["evaluated_days"] >= 3]
    best = None
    if eligible:
        minimum_mae = min(item["mae"] for item in eligible)
        # Do not overfit to floating-point/noise-sized improvements. If several
        # candidates are effectively equivalent, prefer the stable 5-day prior.
        equivalent_margin = max(0.01, minimum_mae * 0.05)
        near_best = [
            item
            for item in eligible
            if item["mae"] <= minimum_mae + equivalent_margin
        ]
        best = min(
            near_best,
            key=lambda item: (
                abs(item["half_life_days"] - 5.0),
                item["mae"],
            ),
        )
    return {
        "method": "walk_forward_next_day_rate_v1",
        "daily_points": len(days),
        "evaluated_days": best["evaluated_days"] if best else 0,
        "best_half_life_days": best["half_life_days"] if best else None,
        "mae": best["mae"] if best else None,
        "mape": best["mape"] if best else None,
        "candidates": candidates,
    }


def forecast_availability(
    rows: Iterable[dict],
    *,
    key: str = "electricity",
    target_value: float = 0.0,
    candidate_half_lives: tuple[float, ...] = (2.0, 3.0, 5.0, 7.0, 10.0, 14.0),
    auto_calibrate: bool = True,
) -> dict:
    """Estimate remaining days from recent robust daily consumption."""

    rows = list(rows)
    days, diagnostics = daily_usage_series(rows, key=key)
    backtest = backtest_daily_usage(
        rows,
        key=key,
        candidate_half_lives=candidate_half_lives,
    )
    half_life_days = 5.0
    if auto_calibrate and backtest.get("best_half_life_days") is not None:
        half_life_days = float(backtest["best_half_life_days"])

    points = []
    for row in rows:
        ts = _parse_ts(row.get("ts"))
        value = _float(row.get(key))
        if ts is not None and value is not None:
            points.append((ts, value))
    points.sort(key=lambda item: item[0])

    latest_ts = points[-1][0] if points else None
    current = points[-1][1] if points else None
    rate, robust = _robust_daily_rate(days, half_life_days=half_life_days)

    # Sparse-history fallback: use all trustworthy intervals rather than
    # returning a wildly unstable first/last slope.
    if (rate is None or len(days) < 2) and len(points) >= 2:
        usage = 0.0
        coverage_hours = 0.0
        for (prev_ts, prev_value), (cur_ts, cur_value) in zip(points, points[1:]):
            hours = (cur_ts - prev_ts).total_seconds() / 3600.0
            if hours < 5.0 / 60.0 or hours > 6.0:
                continue
            decline = prev_value - cur_value
            if decline < -0.02:
                continue
            usage += max(0.0, decline)
            coverage_hours += hours
        if coverage_hours >= 6.0:
            rate = usage * 24.0 / coverage_hours

    valid_days = len(days)
    coverage_hours = float(diagnostics["coverage_hours"])
    variability = None
    if rate is not None and rate > 1e-9 and robust.get("robust_sigma") is not None:
        variability = float(robust["robust_sigma"]) / rate

    if valid_days >= 5 and coverage_hours >= 96 and (variability is None or variability <= 0.45):
        confidence = "high"
    elif valid_days >= 3 and coverage_hours >= 48:
        confidence = "medium"
    else:
        confidence = "low"

    days_left = None
    range_low = None
    range_high = None
    depletion_ts = None

    target_value = float(target_value)
    available = (
        max(0.0, current - target_value)
        if current is not None
        else None
    )

    if current is not None and current <= target_value:
        days_left = 0.0
        range_low = 0.0
        range_high = 0.0
        depletion_ts = latest_ts
    elif available is not None and rate is not None and rate > 1e-6:
        days_left = available / rate
        rel = max(0.12, min(0.60, variability if variability is not None else 0.35))
        if valid_days < 3:
            rel = min(0.75, rel + 0.25)
        elif valid_days < 5:
            rel = min(0.70, rel + 0.12)
        low_rate = max(rate * (1.0 - rel), rate * 0.20)
        high_rate = rate * (1.0 + rel)
        range_low = available / high_rate
        range_high = available / low_rate
        if latest_ts is not None:
            depletion_ts = latest_ts + timedelta(days=days_left)

    return {
        "model": "robust_daily_v2_calibrated",
        "rate_per_day": rate,
        "rate_kwh_per_day": rate,
        "days_left": days_left,
        "days_range": {"low": range_low, "high": range_high},
        "depletion_ts": depletion_ts.isoformat() if depletion_ts else None,
        "confidence": confidence,
        "valid_days": valid_days,
        "target_value": target_value,
        "selected_half_life_days": half_life_days,
        "backtest": backtest,
        "latest_value": current,
        "latest_electricity": current,
        "latest_ts": latest_ts.isoformat() if latest_ts else None,
        "diagnostics": {**diagnostics, **robust},
    }
