"""Actual bills (from Green Button 'Billing Data') and what each would have been on the other plans.

For every bill, the hourly readings inside its billing period are priced on all three plans. The
bill's own electricity charge is then swapped for each alternative: the alternative's charge is the
actual one plus the estimated difference between the plans (so small differences between our
estimate and the utility's figure don't leak into the comparison). Delivery and regulatory charges
stay as billed; HST and the Ontario Electricity Rebate are recomputed at the rates the bill used.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .parser import Reading, to_local
from .rates import RateBook, tier_threshold, tou_period, ulo_period

PLANS = ("tou", "ulo", "tiered")
MIN_COVERAGE = 0.9   # share of the billing period's hours we need to compare plans


def _estimate(hours: list[tuple[datetime, float]], rates: RateBook, days: int, mid_local: datetime) -> dict:
    threshold = tier_threshold(mid_local.date()) * days * 12 / 365   # tier 1 allowance, pro-rated to the period
    cost = dict.fromkeys(PLANS, 0.0)
    used = 0.0
    for local, kwh in hours:
        s = rates.at(local.date())
        cost["tou"] += kwh * s.tou[tou_period(local)]
        cost["ulo"] += kwh * s.ulo[ulo_period(local)]
        t1 = min(kwh, max(0.0, threshold - used))
        used += kwh
        cost["tiered"] += t1 * s.tiered["tier1"] + (kwh - t1) * s.tiered["tier2"]
    return cost


def _label_periods(lines: list[dict], rates: RateBook, start: date, end: date) -> list[dict]:
    """When prices change inside a billing period the bill repeats On-Peak etc. once per price.
    Alectra stamps every line with the whole period, so find the dates from the price itself:
    the price schedule that charged that rate, clipped to the billing period."""
    labels = [l["label"] for l in lines if l["kind"] == "electricity"]
    scheds = rates.schedules
    out = []
    for l in lines:
        l = dict(l)
        if l["kind"] == "electricity" and labels.count(l["label"]) > 1 and l.get("rate"):
            for i, s in enumerate(scheds):
                prices = [*s.tou.values(), *s.ulo.values(), *s.tiered.values()]
                if any(abs(p - l["rate"]) < 0.0006 for p in prices):
                    a = max(start, s.effective)
                    b = min(end, scheds[i + 1].effective - timedelta(days=1)) if i + 1 < len(scheds) else end
                    if a <= b:
                        l["dates"] = [a.isoformat(), b.isoformat()]
                    break
        out.append(l)
    return out


def summarize(bills: list[dict], readings: list[Reading], rates: RateBook) -> dict | None:
    if not bills:
        return None
    by_hour = sorted((int(r.start.timestamp()), r.kwh) for r in readings if r.direction == "delivered")
    out = []
    for b in sorted(bills, key=lambda x: x["start"]):
        hours = [(to_local(datetime.fromtimestamp(t, tz=timezone.utc)), k) for t, k in by_hour if b["start"] <= t < b["end"]]
        expected = max(1, (b["end"] - b["start"]) // 3600)
        coverage = len(hours) / expected
        plan = b.get("plan") or "tou"
        start_l = to_local(datetime.fromtimestamp(b["start"], tz=timezone.utc))
        end_l = to_local(datetime.fromtimestamp(b["end"], tz=timezone.utc))
        sub = b["subtotal"] or 0
        hst_rate = b["hst"] / sub if sub else 0.13
        oer_rate = b["oer"] / sub if sub else 0.0
        item = {
            "start": start_l.date().isoformat(), "end": end_l.date().isoformat(), "days": b["days"],
            "kwh": b["kwh"], "plan": plan,
            "lines": _label_periods(b["lines"], rates, start_l.date(), (end_l - timedelta(seconds=1)).date()),
            "electricity": b["electricity"], "delivery": b["delivery"], "regulatory": b["regulatory"],
            "other": b["other"], "subtotal": b["subtotal"], "hst": b["hst"], "oer": b["oer"], "total": b["total"],
            "hst_rate": round(hst_rate, 4), "oer_rate": round(oer_rate, 4),
            "split_prices": len({l["label"] for l in b["lines"] if l["kind"] == "electricity"})
            < len([l for l in b["lines"] if l["kind"] == "electricity"]),
            "amount_due": b.get("amount_due"),
            "other_on_bill": round(b["amount_due"] - b["total"], 2)
            if b.get("amount_due") is not None and b["amount_due"] - b["total"] > 0.5 else None,
            "coverage": round(coverage, 3), "plans": None,
        }
        if coverage >= MIN_COVERAGE:
            mid = start_l + (end_l - start_l) / 2
            est = _estimate(hours, rates, b["days"], mid)
            plans = {}
            for p in PLANS:
                elec = b["electricity"] + (est[p] - est[plan])
                subtotal = sub - b["electricity"] + elec
                total = subtotal * (1 + hst_rate - oer_rate)
                plans[p] = {"electricity": round(elec, 2), "total": round(total, 2),
                            "vs_actual": round(total - b["total"], 2), "estimate": round(est[p], 2)}
            item["plans"] = plans
            item["estimate_error_pct"] = round((est[plan] / b["electricity"] - 1) * 100, 1) if b["electricity"] else None
            item["measured_kwh"] = round(sum(k for _, k in hours), 1)
        out.append(item)
    latest = out[-1]
    return {"bills": out, "plan": latest["plan"]}
