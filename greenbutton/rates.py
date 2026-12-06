"""Ontario Regulated Price Plan (RPP) electricity prices and period rules.

Only the *commodity* (electricity) charge is modelled: that is the part that
differs between Time-of-Use, Ultra-Low Overnight and Tiered plans. Delivery,
regulatory charges, HST and the Ontario Electricity Rebate are the same
whichever plan you pick, so they don't change which plan is cheapest.

HST (13%) and the Ontario Electricity Rebate (OER) *scale* any change in the
electricity charge, so the web app can also show an estimated bill impact:
change x (1.13 - OER).

Prices are in dollars per kWh. Each schedule applies from its effective date
until the next one. Add or correct schedules in config.toml under [[prices]];
check https://www.oeb.ca/choice-and-protection/electricity-rates for the
official numbers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache


@dataclass(frozen=True)
class PriceSchedule:
    effective: date
    tou: dict[str, float]  # off_peak, mid_peak, on_peak
    ulo: dict[str, float]  # ultra_low, weekend_off_peak, mid_peak, on_peak
    tiered: dict[str, float]  # tier1, tier2
    note: str = ""
    oer: float = 0.0  # Ontario Electricity Rebate, fraction of the pre-HST bill


DEFAULT_SCHEDULES: list[PriceSchedule] = [
    PriceSchedule(date(2024, 11, 1),
                  tou={"off_peak": 0.076, "mid_peak": 0.122, "on_peak": 0.158},
                  ulo={"ultra_low": 0.028, "weekend_off_peak": 0.076, "mid_peak": 0.122, "on_peak": 0.284},
                  tiered={"tier1": 0.093, "tier2": 0.110},
                  note="OEB, Nov 1 2024", oer=0.131),
    PriceSchedule(date(2025, 11, 1),
                  tou={"off_peak": 0.098, "mid_peak": 0.157, "on_peak": 0.203},
                  ulo={"ultra_low": 0.039, "weekend_off_peak": 0.098, "mid_peak": 0.157, "on_peak": 0.391},
                  tiered={"tier1": 0.120, "tier2": 0.142},
                  note="OEB, Nov 1 2025", oer=0.235),
    PriceSchedule(date(2026, 11, 1),
                  tou={"off_peak": 0.091, "mid_peak": 0.146, "on_peak": 0.189},
                  ulo={"ultra_low": 0.037, "weekend_off_peak": 0.091, "mid_peak": 0.146, "on_peak": 0.377},
                  tiered={"tier1": 0.112, "tier2": 0.132},
                  note="Nov 1 2026, as published by Hydro One; verify against OEB", oer=0.157),
]

TOU_PERIODS = ["off_peak", "mid_peak", "on_peak"]
ULO_PERIODS = ["ultra_low", "weekend_off_peak", "mid_peak", "on_peak"]
PERIOD_LABELS = {
    "off_peak": "Off-peak", "mid_peak": "Mid-peak", "on_peak": "On-peak",
    "ultra_low": "Ultra-low overnight", "weekend_off_peak": "Weekend off-peak",
}


@dataclass
class RateBook:
    schedules: list[PriceSchedule] = field(default_factory=lambda: list(DEFAULT_SCHEDULES))

    def __post_init__(self) -> None:
        self.schedules.sort(key=lambda s: s.effective)

    def at(self, d: date) -> PriceSchedule:
        current = self.schedules[0]
        for s in self.schedules:
            if s.effective <= d:
                current = s
        return current

    @classmethod
    def from_config(cls, entries: list[dict] | None) -> "RateBook":
        if not entries:
            return cls()
        by_date = {s.effective: s for s in DEFAULT_SCHEDULES}
        for e in entries:
            eff = e["effective"] if isinstance(e["effective"], date) else date.fromisoformat(str(e["effective"]))
            by_date[eff] = PriceSchedule(eff, dict(e["tou"]), dict(e["ulo"]), dict(e["tiered"]),
                                         e.get("note", "config"), float(e.get("oer", 0.0)))
        return cls(list(by_date.values()))


# ---------------------------------------------------------------- holidays

def _easter(year: int) -> date:
    # Anonymous Gregorian algorithm.
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


@lru_cache(maxsize=None)
def ontario_rpp_holidays(year: int) -> frozenset[date]:
    """Holidays on which TOU/ULO weekday periods don't apply (OEB list).

    When a fixed-date holiday falls on a weekend, the next weekday is observed.
    """
    fixed = [date(year, 1, 1), date(year, 7, 1), date(year, 12, 25), date(year, 12, 26)]
    days: set[date] = set()
    for d in fixed:
        while d.weekday() >= 5 or d in days:
            d += timedelta(days=1)
        days.add(d)
    victoria = date(year, 5, 24)
    victoria -= timedelta(days=victoria.weekday())  # Monday on or before May 24
    days |= {
        _nth_weekday(year, 2, 0, 3),  # Family Day
        _easter(year) - timedelta(days=2),  # Good Friday
        victoria,
        _nth_weekday(year, 8, 0, 1),  # Civic Holiday
        _nth_weekday(year, 9, 0, 1),  # Labour Day
        _nth_weekday(year, 10, 0, 2),  # Thanksgiving
    }
    return frozenset(days)


def is_off_day(d: date) -> bool:
    return d.weekday() >= 5 or d in ontario_rpp_holidays(d.year)


def is_summer(d: date) -> bool:
    return 5 <= d.month <= 10


# ---------------------------------------------------------------- periods

def tou_period(local: datetime) -> str:
    """TOU period for the hour starting at `local` (Ontario local time)."""
    h, d = local.hour, local.date()
    if is_off_day(d) or h < 7 or h >= 19:
        return "off_peak"
    morning_evening = 7 <= h < 11 or 17 <= h < 19
    if is_summer(d):
        return "mid_peak" if morning_evening else "on_peak"
    return "on_peak" if morning_evening else "mid_peak"


def ulo_period(local: datetime) -> str:
    h, d = local.hour, local.date()
    if h >= 23 or h < 7:
        return "ultra_low"
    if is_off_day(d):
        return "weekend_off_peak"
    return "on_peak" if 16 <= h < 21 else "mid_peak"


def tier_threshold(d: date) -> float:
    """Monthly kWh at which tier 2 starts for residential customers."""
    return 600.0 if is_summer(d) else 1000.0
