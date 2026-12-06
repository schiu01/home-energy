"""Build the data payload for the web app (data.json).

The browser needs the hour-by-hour data to recompute costs interactively. The
period rules (TOU/ULO hours, holidays, seasons, tier thresholds, price
schedules) live only in rates.py: each day is sent with a 24-character code per
plan saying which period each hour falls in, so the JavaScript only does
arithmetic and can't drift out of step with the Python rules.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta

from .analytics import _hourly
from .parser import Reading, to_local
from .rates import (PERIOD_LABELS, RateBook, is_off_day, tier_threshold, tou_period,
                    ulo_period)

TOU_CODE = {"off_peak": "o", "mid_peak": "m", "on_peak": "p"}
ULO_CODE = {"ultra_low": "u", "weekend_off_peak": "w", "mid_peak": "m", "on_peak": "p"}


def build(analysis: dict, readings: list[Reading], rates: RateBook, *, current_plan: str = "tou",
          last_import: str | None = None) -> dict:
    hourly = _hourly(readings)
    by_day: dict[date, list[float]] = defaultdict(lambda: [0.0] * 24)
    present: dict[date, int] = defaultdict(int)
    for h, kwh in hourly.items():
        by_day[h.date()][h.hour] += kwh
        present[h.date()] += 1

    schedules = rates.schedules
    sched_index = {s.effective: i for i, s in enumerate(schedules)}
    months: list[dict] = []
    month_index: dict[str, int] = {}
    days = []
    for d in sorted(by_day):
        mkey = f"{d.year}-{d.month:02d}"
        if mkey not in month_index:
            month_index[mkey] = len(months)
            months.append({"key": mkey, "dim": calendar.monthrange(d.year, d.month)[1],
                           "threshold": tier_threshold(d)})
        hours = [datetime(d.year, d.month, d.day, h) for h in range(24)]
        days.append({
            "d": d.isoformat(),
            "k": [round(v, 4) for v in by_day[d]],
            "t": "".join(TOU_CODE[tou_period(h)] for h in hours),
            "u": "".join(ULO_CODE[ulo_period(h)] for h in hours),
            "s": sched_index[rates.at(d).effective],
            "m": month_index[mkey],
            "w": 1 if is_off_day(d) else 0,
            "c": 1 if present[d] >= 23 else 0,
        })

    # Reference strips for the hour picker: a typical weekday in the current season.
    today = date.fromisoformat(days[-1]["d"]) if days else date.today()
    ref = today
    while is_off_day(ref):
        ref -= timedelta(days=1)
    ref_hours = [datetime(ref.year, ref.month, ref.day, h) for h in range(24)]

    web_analysis = {k: v for k, v in analysis.items() if k != "heatmap"}
    recent = recent_readings(readings)
    return {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "last_import": last_import,
        "current_plan": current_plan,
        "analysis": web_analysis,
        "period_labels": PERIOD_LABELS,
        "schedules": [{
            "effective": s.effective.isoformat(), "note": s.note, "oer": s.oer,
            "tou": {TOU_CODE[k]: v for k, v in s.tou.items()},
            "ulo": {ULO_CODE[k]: v for k, v in s.ulo.items()},
            "tiered": s.tiered,
        } for s in schedules],
        "months": months,
        "days": days,
        "recent": recent,
        "reference_day": {
            "date": ref.isoformat(), "season": "summer" if 5 <= ref.month <= 10 else "winter",
            "tou": "".join(TOU_CODE[tou_period(h)] for h in ref_hours),
            "ulo": "".join(ULO_CODE[ulo_period(h)] for h in ref_hours),
            "schedule": sched_index[rates.at(ref).effective],
        },
    }


RECENT_HOURS = 72


def recent_readings(readings: list[Reading], hours: int = RECENT_HOURS) -> dict | None:
    """The newest `hours` of readings at the finest detail stored (Alectra's is hourly), for the power-draw chart.

    Each point is [local start "YYYY-MM-DDTHH:MM", length in minutes, kWh].
    """
    fine = [r for r in readings if r.duration <= 3600]
    if not fine:
        return None
    end = max(r.start + timedelta(seconds=r.duration) for r in fine)
    since = end - timedelta(hours=hours)
    pts = sorted((r for r in fine if r.start >= since), key=lambda r: r.start)
    return {"end": to_local(end).strftime("%Y-%m-%dT%H:%M"),
            "interval_minutes": min(r.duration for r in pts) // 60,
            "points": [[to_local(r.start).strftime("%Y-%m-%dT%H:%M"), r.duration // 60, round(r.kwh, 4)] for r in pts]}
