"""Monthly electricity forecasts from several models, each back-tested on your own recent months.

Models (all forecast daily or monthly kWh; months are then totalled):
  recent    Recent level + last year's change: the dashboard's month-in-progress projection
            (average of the last 3 weeks, weekdays and weekends apart, adjusted by how usage moved
            a year earlier). Only for the month in progress.
  snaive    Seasonal naive: the same days last year, scaled by how the last 8 weeks compare with
            the same weeks a year earlier.
  harmonic  Harmonic regression: daily kWh = level + yearly cycle (Fourier terms) + weekend/holiday
            effect, fitted by least squares.
  arima     Regression with ARIMA errors (dynamic harmonic regression): the harmonic model, with an
            ARIMA(2,0,1) process on the day-to-day errors, so recent highs and lows carry forward.
  sarima    Seasonal ARIMA on monthly kWh per day: SARIMA(1,0,0)(0,1,0)[12], i.e. last year's month
            adjusted by how this year has been running.
  holt      Holt-Winters exponential smoothing on monthly kWh per day, multiplicative yearly season
            (needs two full years).

Back-testing: each of the last BACKTEST_MONTHS complete months is forecast using only the data
before it (a one-month-ahead forecast) and compared with what was used. The mean absolute
percentage error (MAPE) ranks the models. To keep dashboard builds quick, the daily ARIMA model is
fitted once on all the data and its parameters reused for the back-test months (the data each
back-test sees still stops at its cutoff).

numpy and statsmodels are optional: without them only the pure-Python models run.
"""

from __future__ import annotations

import calendar
import math
import statistics
import warnings
from datetime import date, timedelta
from typing import Callable

from .rates import is_off_day

BACKTEST_MONTHS = 6
HORIZON_MONTHS = 12
PAST_MONTHS = 12  # past months shown with their one-month-ahead forecasts (the last BACKTEST_MONTHS rank the models)
FOURIER_K = 3          # yearly cycle harmonics
YEAR = 365.25

try:  # optional scientific stack
    import numpy as np
except ImportError:  # pragma: no cover
    np = None
try:
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    from statsmodels.tsa.statespace.sarimax import SARIMAX
except ImportError:  # pragma: no cover
    SARIMAX = ExponentialSmoothing = None

MODELS = [
    {"id": "recent", "name": "Recent level + last year's change", "kind": "daily",
     "about": "The average of your last 3 weeks (weekdays and weekends apart), adjusted by how your usage changed "
              "between the same weeks a year earlier. Simple and quick to react; the Overview projection uses it until Seasonal ARIMA can run. "
              "Only forecasts the month in progress."},
    {"id": "snaive", "name": "Seasonal naive", "kind": "daily",
     "about": "The same days last year, scaled by how your last 8 weeks compare with the same 8 weeks a year "
              "earlier. A strong baseline for usage that repeats every year; needs a year of history."},
    {"id": "harmonic", "name": "Harmonic regression", "kind": "daily",
     "about": "Fits a smooth yearly cycle (sine and cosine terms) and a weekend/holiday effect to your daily usage. "
              "Captures the seasonal shape even with gaps in the data, but not recent changes."},
    {"id": "arima", "name": "ARIMA with yearly cycle", "kind": "daily",
     "about": "Regression with ARIMA(2,0,1) errors: the harmonic regression plus a model of how one day's "
              "deviation carries into the next, so a recent cold or hot spell shifts the near-term forecast. "
              "Also called dynamic harmonic regression. (Its back-test reuses the parameters fitted on all your data.)"},
    {"id": "sarima", "name": "Seasonal ARIMA (monthly)", "kind": "monthly",
     "about": "SARIMA(1,0,0)(0,1,0)[12] on kWh per day by month: last year's month, adjusted by how this year "
              "has been running compared with last year. Classic monthly seasonal model; needs 15+ months."},
    {"id": "holt", "name": "Holt-Winters (monthly)", "kind": "monthly",
     "about": "Exponential smoothing with a multiplicative yearly season on kWh per day by month: recent months "
              "count most. Needs two full years of monthly data."},
]
ENSEMBLE = {"id": "ensemble", "name": "Average of all models", "kind": "combined",
            "about": "The plain average of every other model that forecasts that month. Combining forecasts usually "
                     "cancels out some of each model's errors; its back-test averages the models' back-test forecasts too."}


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _add_months(m: date, n: int) -> date:
    y, mo = divmod(m.month - 1 + n, 12)
    return date(m.year + y, mo + 1, 1)


def _dim(m: date) -> int:
    return calendar.monthrange(m.year, m.month)[1]


def _month_days(m: date) -> list[date]:
    return [m + timedelta(days=i) for i in range(_dim(m))]


# ---------------------------------------------------------------- daily history

def _daily(totals: dict[date, float], start: date, end: date) -> list[tuple[date, float]]:
    """Contiguous daily kWh from start to end; missing days filled from the same kind of day nearby."""
    out = []
    d = start
    while d <= end:
        v = totals.get(d)
        if v is None:
            near = [totals[x] for i in range(1, 15) for x in (d - timedelta(days=i), d + timedelta(days=i))
                    if x in totals and x <= end and is_off_day(x) == is_off_day(d)]
            v = statistics.fmean(near) if near else (statistics.fmean(totals.values()) if totals else 0.0)
        out.append((d, v))
        d += timedelta(days=1)
    return out


def _fourier(days: list[date], t0: date) -> "np.ndarray":
    """Constant, weekend/holiday flag and yearly sine/cosine terms. No linear trend: with only a year
    or two of history a fitted trend extrapolates badly (it made 12-month forecasts 15-25% too high
    and back-tested worse than leaving it out)."""
    t = np.array([(d - t0).days for d in days], dtype=float)
    cols = [np.ones_like(t), np.array([1.0 if is_off_day(d) else 0.0 for d in days])]
    for k in range(1, FOURIER_K + 1):
        doy = np.array([d.timetuple().tm_yday for d in days], dtype=float)
        cols += [np.sin(2 * math.pi * k * doy / YEAR), np.cos(2 * math.pi * k * doy / YEAR)]
    return np.column_stack(cols)


# ---------------------------------------------------------------- models
# Daily models: (history [(date, kWh)], target dates) -> kWh per target date, or None if not possible.

def _recent(hist, targets, *, by_day, complete, **_):
    from .analytics import _forecast  # the dashboard's own projection model
    cutoff = hist[-1][0]
    out = {}
    for m in sorted({_month_start(d) for d in targets}):
        if m != _month_start(cutoff + timedelta(days=1)):
            return None  # only the month in progress
        fc = _forecast(by_day, complete, cutoff, m)
        if fc is None:
            return None
        out.update({d: sum(v) for d, v in fc["days"].items()})
    return [out.get(d, 0.0) for d in targets]


def _snaive(hist, targets, **_):
    h = dict(hist)
    cutoff = hist[-1][0]
    recent = [cutoff - timedelta(days=i) for i in range(56)]
    a = [h.get(d) for d in recent]
    b = [h.get(d - timedelta(days=364)) for d in recent]
    pairs = [(x, y) for x, y in zip(a, b) if x is not None and y is not None]
    if len(pairs) < 40:
        return None
    ratio = min(1.6, max(0.6, sum(x for x, _ in pairs) / max(1e-9, sum(y for _, y in pairs))))
    out = []
    for d in targets:
        back = d - timedelta(days=364)
        while back > cutoff:
            back -= timedelta(days=364)
        if back not in h:
            return None
        out.append(h[back] * ratio)
    return out


def _harmonic(hist, targets, **_):
    if np is None or len(hist) < 300:
        return None
    t0 = hist[0][0]
    X, y = _fourier([d for d, _ in hist], t0), np.array([v for _, v in hist])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    return [max(0.0, float(v)) for v in _fourier(targets, t0) @ beta]


def _arima(hist, targets, cache=None, **_):
    if SARIMAX is None or len(hist) < 300:
        return None
    t0 = hist[0][0]
    X = _fourier([d for d, _ in hist], t0)[:, 1:]  # SARIMAX adds the constant (trend="c")
    gap = (targets[0] - hist[-1][0]).days - 1      # days between the history and the first target
    fut_days = [hist[-1][0] + timedelta(days=i + 1) for i in range(gap + len(targets))]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model = SARIMAX(np.array([v for _, v in hist]), exog=X, order=(2, 0, 1), trend="c")
        if cache is not None and "arima" in cache:  # back-test: parameters from the full fit, data only up to the cutoff
            res = model.filter(cache["arima"])
        else:
            res = model.fit(disp=False, maxiter=60)
            if cache is not None:
                cache["arima"] = res.params
        fc = res.forecast(steps=len(fut_days), exog=_fourier(fut_days, t0)[:, 1:])
    return [max(0.0, float(v)) for v in fc[gap:]]


# Monthly models: (monthly history [(month, kWh per day)], target months) -> kWh per day per month.

def _sarima(months, targets):
    if SARIMAX is None or len(months) < 15:
        return None
    y = np.array([v for _, v in months])
    steps = (_month_start(targets[-1]).year - months[-1][0].year) * 12 + targets[-1].month - months[-1][0].month
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = SARIMAX(y, order=(1, 0, 0), seasonal_order=(0, 1, 0, 12), trend="n").fit(disp=False, maxiter=60)
        fc = res.forecast(steps=steps)
    by = {_add_months(months[-1][0], i + 1): float(v) for i, v in enumerate(fc)}
    return [max(0.0, by[m]) for m in targets]


def _holt(months, targets):
    if ExponentialSmoothing is None or len(months) < 24:
        return None
    y = np.array([v for _, v in months])
    steps = (targets[-1].year - months[-1][0].year) * 12 + targets[-1].month - months[-1][0].month
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = ExponentialSmoothing(y, trend=None, seasonal="mul", seasonal_periods=12,
                                   initialization_method="estimated").fit()
        fc = res.forecast(steps)
    by = {_add_months(months[-1][0], i + 1): float(v) for i, v in enumerate(fc)}
    return [max(0.0, by[m]) for m in targets]


DAILY: dict[str, Callable] = {"recent": _recent, "snaive": _snaive, "harmonic": _harmonic, "arima": _arima}
MONTHLY: dict[str, Callable] = {"sarima": _sarima, "holt": _holt}


# ---------------------------------------------------------------- running a model

def _monthly_history(totals: dict[date, float], complete: set, before: date) -> list[tuple[date, float]]:
    """kWh per day for each complete calendar month before `before` (a contiguous run up to it)."""
    out = []
    m = _add_months(before, -1)
    while True:
        days = _month_days(m)
        if not all(d in complete for d in days):
            break
        out.append((m, sum(totals[d] for d in days) / len(days)))
        m = _add_months(m, -1)
    return out[::-1]


def month_rate(mid: str, totals: dict[date, float], complete: set, month: date) -> float | None:
    """kWh per day a monthly model forecasts for `month`, from the complete months before it (None if it can't run)."""
    try:
        hist = _monthly_history(totals, complete, month)
        pred = MONTHLY[mid](hist, [month]) if hist else None
    except Exception:  # noqa: BLE001
        return None
    return pred[0] if pred else None


def _predict_months(mid: str, totals, complete, by_day, cutoff: date, months: list[date], cache=None) -> dict[date, float] | None:
    """kWh for every day after `cutoff` in each of `months`, totalled per month. None if the model can't run."""
    try:
        if mid in DAILY:
            first = min(d for d in totals if d in complete)
            hist = _daily({d: v for d, v in totals.items() if d in complete and d <= cutoff}, first, cutoff)
            targets = [d for m in months for d in _month_days(m) if d > cutoff]
            if not targets:
                return dict.fromkeys(months, 0.0)
            pred = DAILY[mid](hist, targets, by_day=by_day, complete=complete, cache=cache)
            if pred is None:
                return None
            out = dict.fromkeys(months, 0.0)
            for d, v in zip(targets, pred):
                out[_month_start(d)] += v
            return out
        hist = _monthly_history(totals, complete, _month_start(cutoff + timedelta(days=1)))
        pred = MONTHLY[mid](hist, months) if hist else None
        if pred is None:
            return None
        return {m: v * len([d for d in _month_days(m) if d > cutoff]) for m, v in zip(months, pred)}
    except Exception:  # noqa: BLE001 - a model that fails to fit is simply left out
        return None


def build(by_day: dict[date, list[float]], complete_days: list[date], progress=None) -> dict | None:
    """Forecasts for the month in progress and the next HORIZON_MONTHS months, from every model."""
    if len(complete_days) < 60:
        return None
    complete = set(complete_days)
    totals = {d: sum(v) for d, v in by_day.items()}
    cutoff = complete_days[-1]
    current = _month_start(cutoff + timedelta(days=1))
    months = [_add_months(current, i) for i in range(HORIZON_MONTHS + 1)]
    actual_so_far = sum(totals[d] for d in complete if _month_start(d) == current)

    # Back-test: one-month-ahead forecasts of the last complete months, each from the data before it.
    tests = []
    m = _add_months(current, -1)
    while len(tests) < PAST_MONTHS and m > _month_start(complete_days[0]):
        if all(d in complete for d in _month_days(m)):
            tests.append(m)
        m = _add_months(m, -1)
    tests.reverse()

    ranked_months = {t.isoformat()[:7] for t in tests[-BACKTEST_MONTHS:]}
    out_models = []
    cache: dict = {}
    for i, spec in enumerate(MODELS):
        mid = spec["id"]
        if progress:
            progress(i / len(MODELS), f"Forecasting model {i + 1} of {len(MODELS)}: {spec['name']}")
        pred = _predict_months(mid, totals, complete, by_day, cutoff, months if mid != "recent" else [current], cache)
        errors = []
        for tm in tests:
            cut = tm - timedelta(days=1)
            if mid == "recent":  # it forecasts from the same day of the month as today
                cut = min(tm + timedelta(days=max(0, cutoff.day - 1)) - timedelta(days=1), tm + timedelta(days=_dim(tm) - 1))
                if cut < tm:
                    cut = tm - timedelta(days=1)
            p = _predict_months(mid, {d: v for d, v in totals.items() if d <= cut}, {d for d in complete if d <= cut},
                                by_day, cut, [tm], cache)
            if p is None:
                continue
            act = sum(totals[d] for d in _month_days(tm))
            known = sum(totals[d] for d in _month_days(tm) if d <= cut)
            errors.append({"month": tm.isoformat()[:7], "pct": round(((known + p[tm]) / act - 1) * 100, 1),
                           "kwh": round(known + p[tm], 1), "actual": round(act, 1)})
        past = errors
        scored = [e for e in errors if e["month"] in ranked_months]
        errors = [{"month": e["month"], "pct": e["pct"]} for e in scored]
        item = {**{k: spec[k] for k in ("id", "name", "about", "kind")}, "available": pred is not None,
                "backtest": {"n": len(errors), "errors": errors,
                             "mape": round(statistics.fmean(abs(e["pct"]) for e in errors), 1) if errors else None},
                "past": [{"month": e["month"], "kwh": e["kwh"]} for e in past],
                "_actual": [{"month": e["month"], "actual": e["actual"]} for e in past]}
        if pred is not None:
            item["current_kwh"] = round(actual_so_far + pred[current], 1)
            item["months"] = [{"month": m.isoformat()[:7], "kwh": round(pred[m], 1)} for m in months[1:] if m in pred]
        else:
            item["reason"] = _why_not(mid, complete_days)
        out_models.append(item)

    out_models.append(_ensemble(out_models, actual_so_far))

    for m in out_models:
        m.pop("_actual", None)
    ranked = [m for m in out_models if m["available"] and m["backtest"]["mape"] is not None and m["backtest"]["n"] >= 3]
    best = min(ranked, key=lambda m: m["backtest"]["mape"])["id"] if ranked else None

    history = []
    m = _month_start(complete_days[0])
    while m <= current:
        days = _month_days(m)
        have = [d for d in days if d in totals]
        if have:
            history.append({"month": m.isoformat()[:7], "kwh": round(sum(totals[d] for d in have), 1),
                            "days": len(have), "dim": len(days), "complete": all(d in complete for d in days)})
        m = _add_months(m, 1)
    return {"cutoff": cutoff.isoformat(), "current": current.isoformat()[:7], "actual_so_far": round(actual_so_far, 1),
            "days_so_far": len([d for d in complete if _month_start(d) == current]), "dim": _dim(current),
            "models": out_models, "best": best, "history": history,
            "backtest_months": [t.isoformat()[:7] for t in tests[-BACKTEST_MONTHS:]],
            "past_months": [t.isoformat()[:7] for t in tests],
            "scientific": SARIMAX is not None}


def _ensemble(models: list[dict], actual_so_far: float) -> dict:
    """Average, month by month, of every available model's forecast (and of their back-test forecasts)."""
    avail = [m for m in models if m["available"]]
    item = {**{k: ENSEMBLE[k] for k in ("id", "name", "about", "kind")}, "available": len(avail) >= 2}
    if not item["available"]:
        item.update(backtest={"n": 0, "errors": [], "mape": None}, past=[],
                    reason="Needs at least two models with enough history.")
        return item

    def avg(rows_by_model: list[list[dict]]) -> dict[str, float]:
        acc: dict[str, list[float]] = {}
        for rows in rows_by_model:
            for r in rows:
                acc.setdefault(r["month"], []).append(r["kwh"])
        return {k: statistics.fmean(v) for k, v in acc.items() if len(v) >= 2}

    cur = [m["current_kwh"] for m in avail if m.get("current_kwh") is not None]
    item["current_kwh"] = round(statistics.fmean(cur), 1) if cur else None
    fut = avg([m.get("months") or [] for m in avail])
    item["months"] = [{"month": k, "kwh": round(v, 1)} for k, v in sorted(fut.items())]
    past = avg([m.get("past") or [] for m in avail])
    actual = {e["month"]: e["actual"] for m in avail for e in m.get("_actual", [])}
    item["past"] = [{"month": k, "kwh": round(v, 1)} for k, v in sorted(past.items())]
    scored = [k for k in sorted(past) if k in actual and k in {e["month"] for m in avail for e in m["backtest"]["errors"]}]
    errors = [{"month": k, "pct": round((past[k] / actual[k] - 1) * 100, 1)} for k in scored]
    item["backtest"] = {"n": len(errors), "errors": errors,
                        "mape": round(statistics.fmean(abs(e["pct"]) for e in errors), 1) if errors else None}
    return item


def _why_not(mid: str, complete_days: list[date]) -> str:
    if (mid == "harmonic" and np is None) or (mid in ("arima", "sarima", "holt") and SARIMAX is None):
        return "Needs the numpy/statsmodels packages on the server."
    cs = set(complete_days)
    full = len(_monthly_history({d: 0.0 for d in cs}, cs, _month_start(complete_days[-1] + timedelta(days=1))))
    span = (complete_days[-1] - complete_days[0]).days + 1
    have = {"sarima": f"{full} full months", "holt": f"{full} full months"}.get(mid, f"{span} days")
    need = {"snaive": "a year and 2 months", "harmonic": "about 10 months", "arima": "about 10 months",
            "sarima": "15 full months", "holt": "24 full months"}.get(mid)
    return f"Needs {need} of history (you have {have})." if need else "Not enough data yet."
