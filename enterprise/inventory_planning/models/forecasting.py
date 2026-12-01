# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Classical, deterministic time-series forecasting for demand planning.

Deliberately transparent, explainable methods that planners trust — no ML,
demand-sensing, or external services. Every function is a pure function of a
history list (oldest -> newest) and returns plain numbers, so the maths can be
unit-tested in complete isolation from the ORM.

Kept dependency-free (stdlib only) on purpose. Model code imports these via the
absolute package path; the module-walker also loads this file directly, but it
defines no Model subclasses so that is harmless.
"""

METHODS = [
    "Moving Average",
    "Weighted Moving Average",
    "Exponential Smoothing",
    "Holt-Winters",
]


def _clamp(value, low, high):
    return max(low, min(high, value))


def moving_average(history, window):
    """Simple moving average of the last `window` periods (flat forecast)."""
    if not history:
        return 0.0
    w = max(1, int(window))
    sample = history[-w:]
    return sum(sample) / len(sample)


def weighted_moving_average(history, window):
    """Linearly weighted moving average — most recent period weighted highest."""
    if not history:
        return 0.0
    w = max(1, int(window))
    sample = history[-w:]
    weights = list(range(1, len(sample) + 1))  # oldest -> 1, newest -> len
    denom = sum(weights)
    return sum(v * wt for v, wt in zip(sample, weights)) / denom


def exponential_smoothing(history, alpha):
    """Single exponential smoothing — returns the smoothed level (flat forecast)."""
    if not history:
        return 0.0
    a = _clamp(float(alpha), 0.0, 1.0)
    level = history[0]
    for value in history[1:]:
        level = a * value + (1 - a) * level
    return level


def holt_winters_additive(history, season_length, alpha, beta, gamma, horizon):
    """Triple exponential smoothing with additive seasonality (Holt-Winters).

    Level + trend + repeating seasonal component. Requires at least two full
    seasons of history for the seasonal estimate to be meaningful; the caller
    (`generate_forecast`) is responsible for falling back to a simpler method
    below that threshold. Returns `horizon` forecast values.
    """
    m = max(1, int(season_length))
    n = len(history)
    a = _clamp(float(alpha), 0.0, 1.0)
    b = _clamp(float(beta), 0.0, 1.0)
    g = _clamp(float(gamma), 0.0, 1.0)

    # Initial level: mean of the first season.
    initial_level = sum(history[:m]) / m
    # Initial trend: average per-period slope between the first two seasons.
    initial_trend = sum(history[m + i] - history[i] for i in range(m)) / (m * m)
    # Initial seasonal components: deviation of season 1 points from the level.
    seasonals = [history[i] - initial_level for i in range(m)]

    level = initial_level
    trend = initial_trend
    for i in range(n):
        value = history[i]
        seasonal = seasonals[i % m]
        last_level = level
        level = a * (value - seasonal) + (1 - a) * (last_level + trend)
        trend = b * (level - last_level) + (1 - b) * trend
        seasonals[i % m] = g * (value - level) + (1 - g) * seasonal

    forecast = []
    for h in range(1, horizon + 1):
        seasonal = seasonals[(n + h - 1) % m]
        forecast.append(level + h * trend + seasonal)
    return forecast


def effective_method(method, history_len, season_length, min_history):
    """Resolve which method actually runs given how much clean history exists.

    New / short-life products have no signal — degrade gracefully rather than
    emit garbage:
      * below `min_history` periods -> Moving Average
      * Holt-Winters below 2x `season_length` periods -> Exponential Smoothing
    """
    eff = method if method in METHODS else "Moving Average"
    if history_len < max(1, int(min_history)):
        return "Moving Average"
    if eff == "Holt-Winters" and history_len < 2 * max(1, int(season_length)):
        return "Exponential Smoothing"
    return eff


def generate_forecast(
    method,
    history,
    horizon,
    *,
    ma_window=3,
    alpha=0.3,
    beta=0.1,
    gamma=0.1,
    season_length=12,
    min_history=4,
):
    """Produce `horizon` forecast values from `history` (oldest -> newest).

    Deterministic and dependency-light. Negative forecasts are clamped to zero
    (demand cannot be negative). Falls back to a simpler method when there is
    not enough history for the requested one (see `effective_method`).
    """
    history = [float(x) for x in (history or [])]
    horizon = max(0, int(horizon))
    if horizon == 0:
        return []
    n = len(history)
    if n == 0:
        return [0.0] * horizon

    eff = effective_method(method, n, season_length, min_history)

    if eff == "Holt-Winters":
        values = holt_winters_additive(history, season_length, alpha, beta, gamma, horizon)
    elif eff == "Exponential Smoothing":
        values = [exponential_smoothing(history, alpha)] * horizon
    elif eff == "Weighted Moving Average":
        values = [weighted_moving_average(history, ma_window)] * horizon
    else:  # Moving Average
        values = [moving_average(history, ma_window)] * horizon

    return [max(0.0, round(v, 6)) for v in values]


# --- Forecast accuracy (cheap, high-trust) --------------------------------


def forecast_error(actuals, forecasts):
    """Forecast error (%): the total miss over every period as a share of total actual demand.

    The weighted absolute percentage error — sum(|actual - forecast|) / sum(actual) — so each
    period counts in proportion to its volume. Averaging each period's own percentage (MAPE)
    had to skip a period that sold nothing (a forecast of 300 against 0 sold counted as no
    error at all) and let one quiet period swamp the rest (7 sold against 42 is a 500% miss).
    With nothing sold at all, any forecast is an entire miss: 100%. Returns None when there
    is nothing to score.
    """
    pairs = list(zip(actuals, forecasts))
    if not pairs:
        return None
    actual_total = sum(a for a, _f in pairs)
    miss = sum(abs(a - f) for a, f in pairs)
    if actual_total > 0:
        return miss / actual_total * 100.0
    return 100.0 if miss > 0 else 0.0


def forecast_bias(actuals, forecasts):
    """Mean forecast error (forecast - actual). Positive => over-forecasting."""
    pairs = list(zip(actuals, forecasts))
    if not pairs:
        return None
    return sum(f - a for a, f in pairs) / len(pairs)
