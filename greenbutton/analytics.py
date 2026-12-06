"""Usage analytics over interval readings.

`analyze()` returns a plain dict (JSON-serialisable) used by both the console
summary and the HTML report.
"""

from __future__ import annotations

import calendar
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from .parser import Reading, to_local
from .rates import (PERIOD_LABELS, TOU_PERIODS, ULO_PERIODS, RateBook, is_off_day,
                    tier_threshold, tou_period, ulo_period)

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SEASONS = ["winter", "spring", "summer", "fall"]
SEASON_LABELS = {"winter": "Winter", "spring": "Spring", "summer": "Summer", "fall": "Fall"}
SEASON_MONTHS = {"winter": "Dec–Feb", "spring": "Mar–May", "summer": "Jun–Aug", "fall": "Sep–Nov"}


def season_of(d: date) -> str:
    """Calendar (meteorological) season. Not the same as the TOU price seasons (May–Oct summer)."""
    return {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
            6: "summer", 7: "summer", 8: "summer"}.get(d.month, "fall")


def season_key(d: date) -> tuple[int, str]:
    """(year, season); a winter belongs to the year of its December."""
    s = season_of(d)
    return (d.year - 1 if s == "winter" and d.month < 12 else d.year, s)


def season_label(year: int, season: str) -> str:
    return f"Winter {year}–{str(year + 1)[2:]}" if season == "winter" else f"{SEASON_LABELS[season]} {year}"


def season_days(year: int, season: str) -> int:
    start = {"winter": date(year, 12, 1), "spring": date(year, 3, 1), "summer": date(year, 6, 1), "fall": date(year, 9, 1)}[season]
    end = {"winter": date(year + 1, 3, 1), "spring": date(year, 6, 1), "summer": date(year, 9, 1), "fall": date(year, 12, 1)}[season]
    return (end - start).days


def _hourly(readings: list[Reading]) -> dict[datetime, float]:
    """Sum readings into local-time hour buckets (keyed by naive local hour start)."""
    hours: dict[datetime, float] = defaultdict(float)
    for r in readings:
        if r.duration <= 3600:
            local = to_local(r.start)
            hours[local.replace(minute=0, second=0, microsecond=0, tzinfo=None)] += r.kwh
        else:  # daily or longer readings: spread evenly over hours
            n = r.duration // 3600
            for i in range(n):
                local = to_local(r.start + timedelta(hours=i))
                hours[local.replace(minute=0, second=0, microsecond=0, tzinfo=None)] += r.kwh / n
    return dict(sorted(hours.items()))


def _r(x: float, nd: int = 2) -> float:
    return round(x, nd)


def analyze(readings: list[Reading], rates: RateBook | None = None,
            received: list[Reading] | None = None, progress=None) -> dict:
    """`progress(fraction, label)`, if given, is told how far the analysis has got (0 to 1)."""
    progress = progress or (lambda f, label: None)
    if not readings:
        raise ValueError("no readings to analyse; import or download data first")
    rates = rates or RateBook()
    hourly = _hourly(readings)
    hours = list(hourly)
    first, last = hours[0], hours[-1]

    interval_s = statistics.median(r.duration for r in readings)
    peak = max(readings, key=lambda r: r.kwh * 3600 / r.duration)
    total = sum(hourly.values())

    # ------------------------------------------------------------- daily
    by_day: dict[date, list[float]] = defaultdict(lambda: [0.0] * 24)
    present: dict[date, int] = defaultdict(int)
    for h, kwh in hourly.items():
        by_day[h.date()][h.hour] += kwh
        present[h.date()] += 1
    days = sorted(by_day)
    complete_days = [d for d in days if present[d] >= 23]  # 23 allows DST spring-forward
    daily = [{
        "date": d.isoformat(), "kwh": _r(sum(by_day[d])), "dow": WEEKDAYS[d.weekday()],
        "off_day": is_off_day(d), "complete": d in complete_days,
        "min_hour_kwh": _r(min(by_day[d]), 3), "max_hour_kwh": _r(max(by_day[d]), 3),
    } for d in days]
    # Count gaps in UTC so DST changes don't look like missing or extra hours.
    utc_hours = {int(r.start.timestamp()) // 3600 + i for r in readings for i in range(max(1, r.duration // 3600))}
    missing_hours = max(0, max(utc_hours) - min(utc_hours) + 1 - len(utc_hours))

    # ------------------------------------------------------------- periods & costs per hour
    tou_kwh = dict.fromkeys(TOU_PERIODS, 0.0)
    ulo_kwh = dict.fromkeys(ULO_PERIODS, 0.0)
    months: dict[str, dict] = {}
    for h, kwh in hourly.items():
        d = h.date()
        s = rates.at(d)
        mkey = f"{d.year}-{d.month:02d}"
        m = months.setdefault(mkey, {
            "month": mkey, "kwh": 0.0, "tou_cost": 0.0, "ulo_cost": 0.0, "tiered_cost": 0.0,
            "tou": dict.fromkeys(TOU_PERIODS, 0.0), "ulo": dict.fromkeys(ULO_PERIODS, 0.0), "days": set()})
        tp, up = tou_period(h), ulo_period(h)
        tou_kwh[tp] += kwh
        ulo_kwh[up] += kwh
        m["kwh"] += kwh
        m["tou"][tp] += kwh
        m["ulo"][up] += kwh
        m["days"].add(d)
        m["tou_cost"] += kwh * s.tou[tp]
        m["ulo_cost"] += kwh * s.ulo[up]
        # Tiered: threshold applies per month, pro-rated for partial months below.
        dim = calendar.monthrange(d.year, d.month)[1]
        m.setdefault("threshold_full", tier_threshold(d))
        m.setdefault("dim", dim)

    # Tiered cost: fill tier 1 chronologically up to the (pro-rated) monthly threshold.
    for m in months.values():
        m["threshold"] = m["threshold_full"] * len(m["days"]) / m["dim"]
    tier_used: dict[str, float] = defaultdict(float)
    for h, kwh in hourly.items():
        d = h.date()
        mkey = f"{d.year}-{d.month:02d}"
        m, s = months[mkey], rates.at(d)
        room = max(0.0, m["threshold"] - tier_used[mkey])
        t1 = min(kwh, room)
        tier_used[mkey] += kwh
        m["tiered_cost"] += t1 * s.tiered["tier1"] + (kwh - t1) * s.tiered["tier2"]

    monthly = []
    for m in months.values():
        n = len(m["days"])
        monthly.append({
            "month": m["month"], "kwh": _r(m["kwh"]), "days": n, "partial": n < m["dim"],
            "avg_daily_kwh": _r(m["kwh"] / n), "tou_cost": _r(m["tou_cost"]),
            "ulo_cost": _r(m["ulo_cost"]), "tiered_cost": _r(m["tiered_cost"]),
            "tou_kwh": {k: _r(v) for k, v in m["tou"].items()},
            "ulo_kwh": {k: _r(v) for k, v in m["ulo"].items()},
        })

    plan_totals = {
        "Time-of-Use": _r(sum(m["tou_cost"] for m in monthly)),
        "Ultra-Low Overnight": _r(sum(m["ulo_cost"] for m in monthly)),
        "Tiered": _r(sum(m["tiered_cost"] for m in monthly)),
    }
    cheapest = min(plan_totals, key=plan_totals.get)

    # ULO break-even: how much on-peak (4-9pm weekday) use would need to move to overnight
    # for ULO to beat TOU, using current prices.
    cur = rates.at(last.date())
    ulo_gap = plan_totals["Ultra-Low Overnight"] - plan_totals["Time-of-Use"]
    shift_saving_per_kwh = cur.ulo["on_peak"] - cur.ulo["ultra_low"]
    ulo_shift_needed = max(0.0, ulo_gap / shift_saving_per_kwh) if shift_saving_per_kwh > 0 else None

    # ------------------------------------------------------------- load profile
    prof_wd: list[list[float]] = [[] for _ in range(24)]
    prof_off: list[list[float]] = [[] for _ in range(24)]
    for d in complete_days:
        target = prof_off if is_off_day(d) else prof_wd
        for hr in range(24):
            target[hr].append(by_day[d][hr])
    mean = lambda xs: _r(statistics.fmean(xs), 3) if xs else None  # noqa: E731
    profile = {"weekday": [mean(x) for x in prof_wd], "off_day": [mean(x) for x in prof_off]}

    dow_totals: dict[int, list[float]] = defaultdict(list)
    for d in complete_days:
        dow_totals[d.weekday()].append(sum(by_day[d]))
    by_dow = [{"dow": WEEKDAYS[i], "avg_kwh": mean(dow_totals[i])} for i in range(7)]

    # ------------------------------------------------------------- baseload (always-on)
    daily_min = [min(by_day[d]) for d in complete_days]
    baseload_kw = statistics.median(daily_min) if daily_min else 0.0
    always_on_kwh = baseload_kw * len(hours)
    always_on_share = always_on_kwh / total if total else 0

    # ------------------------------------------------------------- unusual days
    complete_totals = {d: sum(by_day[d]) for d in complete_days}
    unusual = []
    for d, kwh in complete_totals.items():
        window = [v for dd, v in complete_totals.items() if 0 < abs((dd - d).days) <= 14]
        if len(window) >= 7:
            med = statistics.median(window)
            if med > 0 and kwh > 1.5 * med and kwh - med > 3:
                unusual.append({"date": d.isoformat(), "dow": WEEKDAYS[d.weekday()], "kwh": _r(kwh),
                                "typical_kwh": _r(med), "ratio": _r(kwh / med)})
    unusual.sort(key=lambda u: -u["ratio"])
    top_days = sorted(({"date": d.isoformat(), "dow": WEEKDAYS[d.weekday()], "kwh": _r(v)}
                       for d, v in complete_totals.items()), key=lambda x: -x["kwh"])[:10]

    # ------------------------------------------------------------- trends
    def window_sum(end: date, n: int) -> tuple[float, int]:
        ds = [end - timedelta(days=i) for i in range(n)]
        have = [complete_totals[d] for d in ds if d in complete_totals]
        return sum(have), len(have)

    trends = {}
    if complete_days:
        end = complete_days[-1]
        recent, nr = window_sum(end, 30)
        prior, np_ = window_sum(end - timedelta(days=30), 30)
        year_ago, ny = window_sum(end - timedelta(days=365), 30)
        if nr >= 20:
            trends["last_30_avg"] = _r(recent / nr)
            if np_ >= 20:
                trends["prev_30_avg"] = _r(prior / np_)
                trends["vs_prev_pct"] = _r((recent / nr) / (prior / np_) * 100 - 100, 1)
            if ny >= 20:
                trends["year_ago_30_avg"] = _r(year_ago / ny)
                trends["vs_year_ago_pct"] = _r((recent / nr) / (year_ago / ny) * 100 - 100, 1)

    # ------------------------------------------------------------- seasons
    # Cost of each complete day on the user's current plan is taken from the monthly plan costs
    # pro rata by kWh, which keeps the seasonal numbers consistent with the monthly table.
    month_rate = {m["month"]: {p: (m[f"{p}_cost"] / m["kwh"] if m["kwh"] else 0) for p in ("tou", "ulo", "tiered")}
                  for m in monthly}
    inst: dict[tuple[int, str], dict] = {}
    for d in complete_days:
        k = season_key(d)
        rec = inst.setdefault(k, {"days": [], "kwh": 0.0, "cost": dict.fromkeys(("tou", "ulo", "tiered"), 0.0),
                                  "profile": [0.0] * 24, "tou": dict.fromkeys(TOU_PERIODS, 0.0)})
        kwh = complete_totals[d]
        rec["days"].append(d)
        rec["kwh"] += kwh
        rate = month_rate[f"{d.year}-{d.month:02d}"]
        for p in rec["cost"]:
            rec["cost"][p] += kwh * rate[p]
        for h in range(24):
            rec["profile"][h] += by_day[d][h]
            rec["tou"][tou_period(datetime(d.year, d.month, d.day, h))] += by_day[d][h]
    season_list = []
    for (y, sname), rec in sorted(inst.items(), key=lambda kv: min(kv[1]["days"])):  # chronological
        n = len(rec["days"])
        season_list.append({
            "key": f"{y}-{sname}", "season": sname, "year": y, "label": season_label(y, sname),
            "days": n, "season_days": season_days(y, sname), "partial": n < season_days(y, sname) - 2,
            "kwh": _r(rec["kwh"]), "avg_daily_kwh": _r(rec["kwh"] / n),
            "cost": {p: _r(v) for p, v in rec["cost"].items()},
            "cost_per_day": {p: _r(v / n, 3) for p, v in rec["cost"].items()},
            "profile": [_r(v / n, 3) for v in rec["profile"]],
            "tou_share": {p: _r(v / rec["kwh"] * 100, 1) if rec["kwh"] else 0 for p, v in rec["tou"].items()},
            "peak_hour": max(range(24), key=lambda h: rec["profile"][h]),
        })
    # Typical day for each season, across all years (complete days).
    norms = {}
    for sname in SEASONS:
        ds = [d for d in complete_days if season_of(d) == sname]
        if not ds:
            continue
        wd = [d for d in ds if not is_off_day(d)]
        od = [d for d in ds if is_off_day(d)]
        avg = lambda xs: statistics.fmean(complete_totals[d] for d in xs) if xs else None  # noqa: E731
        prof = [statistics.fmean(by_day[d][h] for d in ds) for h in range(24)]
        n_years = len({season_key(d)[0] for d in ds})
        norms[sname] = {
            "season": sname, "label": SEASON_LABELS[sname], "months": SEASON_MONTHS[sname], "days": len(ds),
            "years": n_years, "avg_daily_kwh": _r(avg(ds)), "weekday_kwh": _r(avg(wd)) if wd else None,
            "offday_kwh": _r(avg(od)) if od else None, "profile": [_r(v, 3) for v in prof],
            "peak_hour": max(range(24), key=lambda h: prof[h]),
            "cost_per_day": {p: _r(statistics.fmean(complete_totals[d] * month_rate[f"{d.year}-{d.month:02d}"][p] for d in ds), 3)
                             for p in ("tou", "ulo", "tiered")},
        }
    total_norm = sum(n["avg_daily_kwh"] * season_days(2025, s) for s, n in norms.items()) if len(norms) == 4 else None
    for s_, n in norms.items():
        n["share_of_year_pct"] = _r(n["avg_daily_kwh"] * season_days(2025, s_) / total_norm * 100, 1) if total_norm else None
    for si in season_list:  # same season one year earlier
        prev = next((x for x in season_list if x["season"] == si["season"] and x["year"] == si["year"] - 1), None)
        si["vs_prev_year_pct"] = _r((si["avg_daily_kwh"] / prev["avg_daily_kwh"] - 1) * 100, 1) if prev else None
        norm = norms.get(si["season"])
        si["vs_typical_pct"] = _r((si["avg_daily_kwh"] / norm["avg_daily_kwh"] - 1) * 100, 1) if norm and norm["years"] > 1 else None

    # Recent usage against the typical for the season (weekday/weekend matched, recent days excluded).
    season_compare = None
    if complete_days:
        last = complete_days[-1]
        recent = [d for d in complete_days if (last - d).days < 30]
        rest = [d for d in complete_days if (last - d).days >= 30]
        exp, act = 0.0, 0.0
        ok = True
        for d in recent:
            pool = [x for x in rest if season_of(x) == season_of(d) and is_off_day(x) == is_off_day(d)] or \
                   [x for x in rest if season_of(x) == season_of(d)]
            if not pool:
                ok = False
                break
            exp += statistics.fmean(complete_totals[x] for x in pool)
            act += complete_totals[d]
        if ok and recent:
            names = [SEASON_LABELS[x].lower() for x in SEASONS if any(season_of(d) == x for d in recent)]
            season_compare = {"days": len(recent), "season": season_of(last), "label": " and ".join(names),
                              "actual_daily_kwh": _r(act / len(recent)), "typical_daily_kwh": _r(exp / len(recent)),
                              "diff_pct": _r((act / exp - 1) * 100, 1) if exp else None}

    # ------------------------------------------------------------- heatmap (date x hour)
    heatmap = {"dates": [d.isoformat() for d in days], "values": [[_r(v, 3) for v in by_day[d]] for d in days]}

    actual_cost = [r.cost for r in readings if r.cost is not None]
    progress(0.3, "Projecting this month on each plan")
    projection = project_month(by_day, complete_days, rates)
    forecasts = _forecasts(by_day, complete_days, lambda f, label: progress(0.35 + 0.65 * f, label))
    result = {
        "summary": {
            "start": first.isoformat(), "end": (last + timedelta(hours=1)).isoformat(),
            "days": len(days), "complete_days": len(complete_days), "total_kwh": _r(total),
            "avg_daily_kwh": _r(statistics.fmean(complete_totals.values())) if complete_totals else None,
            "interval_minutes": int(interval_s // 60), "missing_hours": missing_hours,
            "peak_kw": _r(peak.kwh * 3600 / peak.duration),
            "peak_at": to_local(peak.start).strftime("%Y-%m-%d %H:%M"),
            "baseload_kw": _r(baseload_kw, 3), "always_on_kwh": _r(always_on_kwh),
            "always_on_share_pct": _r(always_on_share * 100, 1),
            "utility_cost": _r(sum(actual_cost)) if actual_cost else None,
        },
        "tou_kwh": {k: _r(v) for k, v in tou_kwh.items()},
        "ulo_kwh": {k: _r(v) for k, v in ulo_kwh.items()},
        "period_labels": PERIOD_LABELS,
        "plan_totals": plan_totals, "cheapest_plan": cheapest,
        "ulo_shift_needed_kwh": _r(ulo_shift_needed) if ulo_shift_needed is not None else None,
        "current_prices": {"effective": cur.effective.isoformat(), "tou": cur.tou, "ulo": cur.ulo,
                           "tiered": cur.tiered, "note": cur.note},
        "daily": daily, "monthly": monthly, "profile": profile, "by_dow": by_dow,
        "unusual_days": unusual[:15], "top_days": top_days, "trends": trends, "heatmap": heatmap,
        "seasons": season_list, "season_norms": norms, "season_compare": season_compare,
        "projection": projection,
        "forecasts": forecasts,
    }
    if received:
        rec_h = _hourly(received)
        result["summary"]["exported_kwh"] = _r(sum(rec_h.values()))
    result["insights"] = _insights(result)
    return result


def _forecasts(by_day, complete_days, progress=None):
    from . import forecast  # imports numpy/statsmodels when they're installed
    try:
        return forecast.build(dict(by_day), list(complete_days), progress=progress)
    except Exception:  # noqa: BLE001 - forecasts are extra; never break the dashboard
        return None


# ===================================================================== month-end projection
PLAN_KEYS = ("tou", "ulo", "tiered")
RECENT_DAYS = 21  # recent days that set the current level and hourly shape


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _forecast(by_day: dict, complete: set, cutoff: date, month: date) -> dict | None:
    """Forecast every day of `month` after `cutoff` using only data up to `cutoff`.

    Level: the average of the last RECENT_DAYS complete days, weekdays and weekends/holidays apart.
    Seasonal drift: how usage changed a year earlier between those same dates and the days being
    forecast (clamped, and only when there is enough history). Hourly shape: the recent average day.
    """
    recent = [cutoff - timedelta(days=i) for i in range(RECENT_DAYS)]
    recent = [d for d in recent if d in complete]
    if len(recent) < 10:
        return None
    groups = {False: [d for d in recent if not is_off_day(d)], True: [d for d in recent if is_off_day(d)]}
    level, shape = {}, {}
    for off, ds in groups.items():
        ds = ds or recent  # e.g. no holiday in the window
        tot = [0.0] * 24
        for d in ds:
            for h in range(24):
                tot[h] += by_day[d][h]
        n = len(ds)
        level[off] = sum(tot) / n
        shape[off] = [v / sum(tot) if sum(tot) else 1 / 24 for v in tot]

    dim = calendar.monthrange(month.year, month.month)[1]
    todo = [month + timedelta(days=i) for i in range(dim)]
    todo = [d for d in todo if d > cutoff or d not in complete]  # missing or incomplete days are forecast too
    drift = 1.0
    ly_base = [d - timedelta(days=364) for d in recent]  # 364 keeps the weekday
    ly_target = [d - timedelta(days=364) for d in todo]
    ly_base = [d for d in ly_base if d in complete]
    ly_target = [d for d in ly_target if d in complete]
    if len(ly_base) >= 10 and len(ly_target) >= max(5, len(todo) // 2):
        b = statistics.fmean(sum(by_day[d]) for d in ly_base)
        t = statistics.fmean(sum(by_day[d]) for d in ly_target)
        if b > 0:
            drift = min(1.35, max(0.75, t / b))
    days = {d: [level[is_off_day(d)] * drift * w for w in shape[is_off_day(d)]] for d in todo}
    return {"days": days, "drift": drift, "level": level}


def _price_month(month: date, hourly_days: dict[date, list[float]], rates: RateBook) -> dict:
    """Electricity charge per plan for a whole month of (actual or forecast) hourly kWh."""
    thr = tier_threshold(month)
    cost = dict.fromkeys(PLAN_KEYS, 0.0)
    bill = dict.fromkeys(PLAN_KEYS, 0.0)
    used = 0.0
    for d in sorted(hourly_days):
        s = rates.at(d)
        f = 1.13 - s.oer
        for h, v in enumerate(hourly_days[d]):
            if not v:
                continue
            t = datetime(d.year, d.month, d.day, h)
            t1 = min(v, max(0.0, thr - used))
            used += v
            c = {"tou": v * s.tou[tou_period(t)], "ulo": v * s.ulo[ulo_period(t)],
                 "tiered": t1 * s.tiered["tier1"] + (v - t1) * s.tiered["tier2"]}
            for p in PLAN_KEYS:
                cost[p] += c[p]
                bill[p] += c[p] * f
    return {"cost": cost, "bill": bill}


def project_month(by_day: dict, complete_days: list[date], rates: RateBook) -> dict | None:
    """Projected usage and cost for the month in progress (the month after the last complete day)."""
    if not complete_days:
        return None
    complete = set(complete_days)
    cutoff = complete_days[-1]
    month = _month_start(cutoff + timedelta(days=1))
    dim = calendar.monthrange(month.year, month.month)[1]
    fc = _forecast(by_day, complete, cutoff, month)
    if fc is None:
        return None
    actual = {d: by_day[d] for d in complete if _month_start(d) == month}
    elapsed = (cutoff - month).days + 1 if cutoff >= month else 0

    # SARIMA (monthly seasonal ARIMA, see forecast.py) sets the month's total when there is enough
    # history; the recent-level forecast still spreads it over the days and hours so each plan can be priced.
    from . import forecast
    totals = {d: sum(v) for d, v in by_day.items()}
    method, rate = "recent", None
    if fc["days"]:
        rate = forecast.month_rate("sarima", totals, complete, month)
    if rate is not None:
        rem_recent = sum(sum(v) for v in fc["days"].values())
        if rem_recent > 0:
            k = rate * len(fc["days"]) / rem_recent
            fc["days"] = {d: [v * k for v in hrs] for d, hrs in fc["days"].items()}
            method = "sarima"

    # Backtest: forecast each earlier complete month from the same day of the month, using only the
    # data available then. The spread of those errors gives the projection range.
    ratios, month_errs = [], []
    m = _month_start(complete_days[0])
    while m < month:
        mdim = calendar.monthrange(m.year, m.month)[1]
        mdays = [m + timedelta(days=i) for i in range(mdim)]
        nxt = m + timedelta(days=mdim)
        if all(d in complete for d in mdays):
            cut = m + timedelta(days=elapsed - 1)
            todo = [d for d in mdays if d > cut]
            pred = None
            if method == "sarima":
                r = forecast.month_rate("sarima", totals, complete, m)
                pred = r * len(todo) if r is not None and todo else None
            else:
                bt = _forecast(by_day, complete, cut, m)
                if bt and bt["days"]:
                    pred = sum(sum(v) for v in bt["days"].values())
            if pred:
                act = sum(totals[d] for d in todo)
                known = sum(totals[d] for d in mdays if d not in todo)
                ratios.append(act / pred)
                month_errs.append(abs((known + pred) / (known + act) - 1))
        m = nxt
    if len(ratios) >= 4:
        qs = statistics.quantiles(ratios, n=10)
        lo_r, hi_r = qs[0], qs[-1]
    else:
        lo_r, hi_r = 0.85, 1.15

    full = {**actual, **fc["days"]}
    priced = _price_month(month, full, rates)
    to_date = _price_month(month, actual, rates)
    act_kwh = sum(sum(v) for v in actual.values())
    rem_kwh = sum(sum(v) for v in fc["days"].values())
    proj = act_kwh + rem_kwh

    def scaled(r: float) -> dict:
        out = {}
        for basis in ("cost", "bill"):
            out[basis] = {p: _r(to_date[basis][p] + (priced[basis][p] - to_date[basis][p]) * r) for p in PLAN_KEYS}
        out["kwh"] = _r(act_kwh + rem_kwh * r, 1)
        return out

    def month_total(m0: date) -> dict | None:
        mdim = calendar.monthrange(m0.year, m0.month)[1]
        ds = [m0 + timedelta(days=i) for i in range(mdim)]
        have = [d for d in ds if d in by_day]
        if len(have) < mdim - 1:
            return None
        pr = _price_month(m0, {d: by_day[d] for d in have}, rates)
        return {"month": f"{m0.year}-{m0.month:02d}", "kwh": _r(sum(sum(by_day[d]) for d in have), 1),
                "days": len(have), "cost": {p: _r(v) for p, v in pr["cost"].items()},
                "bill": {p: _r(v) for p, v in pr["bill"].items()},
                "daily": [_r(sum(by_day[d]), 2) if d in by_day else None for d in ds]}

    prev = month_total(_month_start(month - timedelta(days=1)))
    ly = month_total(month.replace(year=month.year - 1))
    daily = []
    for i in range(dim):
        d = month + timedelta(days=i)
        if d in actual:
            daily.append({"date": d.isoformat(), "kwh": _r(sum(actual[d]), 2), "projected": False})
        else:
            daily.append({"date": d.isoformat(), "kwh": _r(sum(fc["days"][d]), 2), "projected": True,
                          "low": _r(sum(fc["days"][d]) * lo_r, 2), "high": _r(sum(fc["days"][d]) * hi_r, 2)})
    return {
        "month": f"{month.year}-{month.month:02d}", "days_in_month": dim, "days_actual": len(actual),
        "through": cutoff.isoformat() if elapsed else None,
        "actual_kwh": _r(act_kwh, 1), "projected_kwh": _r(proj, 1),
        "projected_daily_kwh": _r(proj / dim), "remaining_daily_kwh": _r(rem_kwh / len(fc["days"])) if fc["days"] else None,
        "to_date": {b: {p: _r(v) for p, v in to_date[b].items()} for b in ("cost", "bill")},
        "projected": {b: {p: _r(v) for p, v in priced[b].items()} for b in ("cost", "bill")},
        "low": scaled(lo_r), "high": scaled(hi_r),
        "method": method, "sarima_daily_kwh": _r(rate) if method == "sarima" else None,
        "seasonal_drift_pct": _r((fc["drift"] - 1) * 100, 1),
        "recent_weekday_kwh": _r(fc["level"][False]), "recent_offday_kwh": _r(fc["level"][True]),
        "backtest_months": len(month_errs),
        "backtest_median_error_pct": _r(statistics.median(month_errs) * 100, 1) if month_errs else None,
        "tier_threshold": tier_threshold(month), "oer": rates.at(month).oer,
        "daily": daily, "prev_month": prev, "last_year": ly,
    }


def _insights(a: dict) -> list[str]:
    s, out = a["summary"], []
    totals = a["plan_totals"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    best, second = ranked[0], ranked[1]
    out.append(f"{best[0]} would have been your cheapest price plan for this period: ${best[1]:,.2f} in "
               f"electricity charges, ${second[1] - best[1]:,.2f} less than {second[0]}.")
    if a["cheapest_plan"] != "Ultra-Low Overnight" and a["ulo_shift_needed_kwh"]:
        days = max(1, s["days"])
        out.append(f"Ultra-Low Overnight would beat Time-of-Use if you moved about "
                   f"{a['ulo_shift_needed_kwh'] / days:.1f} kWh per day from weekday 4–9 pm to 11 pm–7 am "
                   f"(e.g. EV charging, laundry, dishwasher).")
    tk = a["tou_kwh"]
    tot = sum(tk.values()) or 1
    out.append(f"{tk['on_peak'] / tot:.0%} of your usage falls in TOU on-peak hours, {tk['mid_peak'] / tot:.0%} in mid-peak "
               f"and {tk['off_peak'] / tot:.0%} in off-peak.")
    out.append(f"Your always-on (baseload) draw is about {s['baseload_kw'] * 1000:,.0f} W, which accounts for "
               f"{s['always_on_share_pct']:.0f}% of your consumption ({s['always_on_kwh']:,.0f} kWh). Fridges, "
               f"freezers, network gear, standby electronics and dehumidifiers are typical contributors.")
    prof = a["profile"]["weekday"]
    if any(v is not None for v in prof):
        peak_hr = max(range(24), key=lambda h: prof[h] or 0)
        out.append(f"On weekdays your usage peaks around {peak_hr:02d}:00–{(peak_hr + 1) % 24:02d}:00 "
                   f"(average {prof[peak_hr]:.2f} kWh in that hour).")
    t = a["trends"]
    if "vs_prev_pct" in t:
        word = "up" if t["vs_prev_pct"] > 0 else "down"
        out.append(f"The last 30 days averaged {t['last_30_avg']:.1f} kWh/day, {word} {abs(t['vs_prev_pct']):.0f}% "
                   f"from the 30 days before.")
    if "vs_year_ago_pct" in t:
        word = "more" if t["vs_year_ago_pct"] > 0 else "less"
        out.append(f"That is {abs(t['vs_year_ago_pct']):.0f}% {word} than the same 30 days a year earlier.")
    norms = {k: n for k, n in (a.get("season_norms") or {}).items() if n["days"] >= 30}  # enough days to judge
    if len(norms) >= 2:
        hi = max(norms.values(), key=lambda n: n["avg_daily_kwh"])
        lo = min(norms.values(), key=lambda n: n["avg_daily_kwh"])
        top = [n for n in norms.values() if n["avg_daily_kwh"] >= hi["avg_daily_kwh"] * 0.97]
        names = " and ".join(n["label"] for n in top)
        out.append(f"{names} {'are your heaviest seasons' if len(top) > 1 else 'is your heaviest season'} at about "
                   f"{hi['avg_daily_kwh']:.1f} kWh/day, {(hi['avg_daily_kwh'] / lo['avg_daily_kwh'] - 1) * 100:.0f}% more than "
                   f"{lo['label'].lower()}, your lightest ({lo['avg_daily_kwh']:.1f} kWh/day).")
    sc = a.get("season_compare")
    if sc and sc["diff_pct"] is not None:
        word = "above" if sc["diff_pct"] > 0 else "below"
        out.append(f"Over the last {sc['days']} days you used {sc['actual_daily_kwh']:.1f} kWh/day, {abs(sc['diff_pct']):.0f}% {word} "
                   f"what's typical for {sc['label']} in your history ({sc['typical_daily_kwh']:.1f} kWh/day, "
                   f"each day compared with the same season and day type).")
    pj = a.get("projection")
    if pj:
        mname = calendar.month_name[int(pj["month"][5:])]
        cmp = []
        for ref, lbl in (("prev_month", "last month"), ("last_year", f"{mname} last year")):
            if pj[ref] and pj[ref]["kwh"]:
                ch = (pj["projected_kwh"] / pj[ref]["kwh"] - 1) * 100
                cmp.append(f"{abs(ch):.0f}% {'more' if ch > 0 else 'less'} than {lbl}")
        so_far = f"{pj['days_actual']} days in, " if pj["days_actual"] else ""
        out.append(f"{mname} is on track for about {pj['projected_kwh']:,.0f} kWh ({so_far}likely "
                   f"{pj['low']['kwh']:,.0f}–{pj['high']['kwh']:,.0f})" + (", " + " and ".join(cmp) if cmp else "") + ".")
    if a["unusual_days"]:
        u = a["unusual_days"][0]
        out.append(f"{len(a['unusual_days'])} day(s) used far more than usual; the biggest was {u['dow']} {u['date']} "
                   f"at {u['kwh']:.1f} kWh, {u['ratio']:.1f}× the typical {u['typical_kwh']:.1f} kWh.")
    if s["missing_hours"]:
        out.append(f"Note: {s['missing_hours']} hour(s) of data are missing in this range.")
    return out
