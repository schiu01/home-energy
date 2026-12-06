"""Parse Green Button data files into interval readings.

Two formats are supported:

* ESPI XML (the official Green Button format): an Atom feed whose entries hold
  UsagePoint, MeterReading, ReadingType, IntervalBlock and LocalTimeParameters.
* CSV exports: column names vary between utilities, so the columns are
  detected from their headers.

Every reading is returned as a ``Reading`` with a UTC start time, the interval
length in seconds, and the energy in kWh.
"""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

ATOM = "http://www.w3.org/2005/Atom"
ESPI = "http://naesb.org/espi"
NS = {"atom": ATOM, "espi": ESPI}

LOCAL_TZ = ZoneInfo("America/Toronto")

# ESPI unit-of-measure codes (subset).
UOM_WH = 72
UOM_W = 38
# ESPI flowDirection: 1 = forward (delivered to customer), 4 = net, 19 = reverse (exported).
FLOW_FORWARD = 1
FLOW_NET = 4
FLOW_REVERSE = 19
DIRECTIONS = {FLOW_FORWARD: "delivered", FLOW_NET: "net", FLOW_REVERSE: "received"}
# ESPI accumulationBehaviour: 4 = deltaData (energy used in each interval) is what we analyse.
# 1 = bulkQuantity and 3 = cumulative are meter-register (odometer) readings: skip them.
ACCUM_REGISTER = {1, 3}


@dataclass(frozen=True)
class Reading:
    start: datetime  # timezone-aware, UTC
    duration: int  # seconds
    kwh: float
    direction: str = "delivered"  # "delivered", "received" (exported to grid) or "net"
    cost: float | None = None  # dollars, if the utility supplied it


class ParseError(ValueError):
    pass


def parse_file(path: str | Path) -> list[Reading]:
    """Parse an ESPI XML, CSV, or ZIP (containing either) Green Button file."""
    path = Path(path)
    data = path.read_bytes()
    if zipfile.is_zipfile(path):
        readings: list[Reading] = []
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.lower().endswith((".xml", ".csv")):
                    readings.extend(parse_bytes(zf.read(name), name))
        return readings
    return parse_bytes(data, path.name)


def parse_bytes(data: bytes, name: str = "") -> list[Reading]:
    head = data.lstrip()[:200].lower()
    if head.startswith(b"<") or name.lower().endswith(".xml"):
        return parse_espi_xml(data)
    return parse_csv(data.decode("utf-8-sig", errors="replace"))


# --------------------------------------------------------------------------- XML


# Limits for untrusted files (uploads): anything outside them is refused or skipped, so a crafted
# file can't make the parser or the dashboard do unbounded work.
MAX_POW10 = 12                          # powerOfTenMultiplier; real files use -3..3
EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)
MAX_INTERVAL_KWH = 100_000.0
MAX_BILL_DAYS = 100
MAX_MONEY = 1_000_000.0


def _xml(data: bytes) -> ET.Element:
    """Parse XML from an untrusted source. DTDs (and with them entity tricks) are refused outright."""
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data, re.I):
        raise ParseError("XML files with a DOCTYPE or entities aren't accepted.")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ParseError(f"not valid XML: {exc}") from exc


def _int(s: str | None, lo: int, hi: int) -> int | None:
    """A whole number within [lo, hi], or None (short strings only: no huge-number arithmetic)."""
    if s is None or len(s) > 20:
        return None
    try:
        v = int(s)
    except ValueError:
        return None
    return v if lo <= v <= hi else None


def _plausible(start: int, duration: int, kwh: float) -> bool:
    latest = datetime.now(timezone.utc).timestamp() + 2 * 86400
    return (EARLIEST.timestamp() <= start <= latest and 60 <= duration <= 86400
            and math.isfinite(kwh) and abs(kwh) <= MAX_INTERVAL_KWH)


def _text(el: ET.Element | None, path: str, default: str | None = None) -> str | None:
    if el is None:
        return default
    found = el.find(path, NS)
    return found.text.strip() if found is not None and found.text else default


def _links(entry: ET.Element) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for link in entry.findall("atom:link", NS):
        out.setdefault(link.get("rel", ""), []).append(link.get("href", ""))
    return out


def parse_espi_xml(data: bytes, dst_fix: str = "auto") -> list[Reading]:
    """Parse an ESPI feed.

    dst_fix: some providers (Alectra's Green Button portal among them) stamp hourly
    readings using a fixed standard-time offset all year, so during daylight saving
    every reading is stamped one hour late. "auto" checks the hourly data against the
    meter register reads in the same file and corrects it if that's what fits; "on"
    always corrects; "off" never does.
    """
    root = _xml(data)

    # A file may be a full feed or a single entry.
    entries = root.findall("atom:entry", NS) if root.tag == f"{{{ATOM}}}feed" else [root]

    reading_types: dict[str, dict] = {}  # self href -> attributes
    meter_reading_rt: dict[str, str] = {}  # MeterReading self href -> ReadingType href
    blocks: list[tuple[list[str], ET.Element]] = []  # (up hrefs, IntervalBlock element)

    for entry in entries:
        content = entry.find("atom:content", NS)
        if content is None:
            continue
        links = _links(entry)
        self_href = (links.get("self") or [""])[0]
        rt = content.find("espi:ReadingType", NS)
        if rt is not None:
            pow10 = _int(_text(rt, "espi:powerOfTenMultiplier", "0"), -MAX_POW10, MAX_POW10)
            if pow10 is None:
                raise ParseError("the file's powerOfTenMultiplier is out of range")
            reading_types[self_href] = {
                "pow10": pow10,
                "uom": _int(_text(rt, "espi:uom", str(UOM_WH)), 0, 1000),
                "flow": _int(_text(rt, "espi:flowDirection", str(FLOW_FORWARD)), 0, 1000),
                "accumulation": _int(_text(rt, "espi:accumulationBehaviour", "4"), 0, 1000),
            }
        if content.find("espi:MeterReading", NS) is not None:
            related = [h for h in links.get("related", []) if "ReadingType" in h]
            if related:
                meter_reading_rt[self_href] = related[0]
        for block in content.findall("espi:IntervalBlock", NS):
            blocks.append((links.get("up", []) + [self_href], block))

    if not blocks:
        raise ParseError("no IntervalBlock elements found; is this a usage (not billing) file?")

    default_rt = next(iter(reading_types.values())) if len(reading_types) == 1 else {
        "pow10": 0, "uom": UOM_WH, "flow": FLOW_FORWARD, "accumulation": 4}

    def reading_type_for(hrefs: list[str]) -> dict:
        for href in hrefs:
            for mr_href, rt_href in meter_reading_rt.items():
                if mr_href and (href == mr_href or href.startswith(mr_href.rstrip("/") + "/")) and rt_href in reading_types:
                    return reading_types[rt_href]
        return default_rt

    readings: list[Reading] = []
    registers: dict[int, float] = {}  # unix start -> cumulative kWh (forward flow only)
    for hrefs, block in blocks:
        rt = reading_type_for(hrefs)
        if rt["uom"] not in (UOM_WH, 0):
            continue  # skip demand (W), volts, etc.; we only analyse energy
        if rt["accumulation"] in ACCUM_REGISTER:
            # Meter register (odometer) reads: not usage, but useful to check timestamps.
            if rt["flow"] == FLOW_FORWARD:
                for ir in block.findall("espi:IntervalReading", NS):
                    st = _int(_text(ir, "espi:timePeriod/espi:start"), 0, 2 ** 40)
                    val = _int(_text(ir, "espi:value"), -10 ** 18, 10 ** 18)
                    if st is not None and val is not None:
                        registers[st] = val * 10 ** rt["pow10"] / 1000.0
            continue
        direction = DIRECTIONS.get(rt["flow"])
        if direction is None:
            continue
        scale = 10 ** rt["pow10"] / 1000.0  # value * 10^pow10 Wh -> kWh
        for ir in block.findall("espi:IntervalReading", NS):
            start = _int(_text(ir, "espi:timePeriod/espi:start"), 0, 2 ** 40)
            duration = _int(_text(ir, "espi:timePeriod/espi:duration"), 0, 2 ** 40)
            value = _int(_text(ir, "espi:value"), -10 ** 18, 10 ** 18)
            if start is None or not duration or value is None:
                continue  # zero-length readings are register snapshots; out-of-range values are skipped
            kwh = value * scale
            if not _plausible(start, duration, kwh):
                continue
            cost = _int(_text(ir, "espi:cost"), -10 ** 15, 10 ** 15)
            readings.append(Reading(
                start=datetime.fromtimestamp(start, tz=timezone.utc),
                duration=duration,
                kwh=kwh,
                direction=direction,
                # ESPI cost is in hundred-thousandths of the currency unit.
                cost=cost / 100000.0 if cost is not None else None,
            ))
    if dst_fix == "on" or (dst_fix == "auto" and _stamped_without_dst(readings, registers)):
        readings = _apply_dst_fix(readings)
    return readings


def _apply_dst_fix(readings: list[Reading]) -> list[Reading]:
    """Re-stamp readings whose provider used a fixed EST (UTC-5) offset year-round:
    read each stamp as Ontario wall-clock time and convert it properly. Shifts DST-period
    readings one hour earlier; winter readings are unchanged. At the spring-forward change
    two stamps land on the same hour; their energy is added together, so totals still
    match the meter."""
    est = timezone(timedelta(hours=-5))
    merged: dict[tuple, Reading] = {}
    for r in readings:
        wall = r.start.astimezone(est).replace(tzinfo=None)
        start = wall.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)
        key = (start, r.direction)
        if key in merged:
            prev = merged[key]
            cost = None if prev.cost is None and r.cost is None else (prev.cost or 0) + (r.cost or 0)
            merged[key] = Reading(start, prev.duration, prev.kwh + r.kwh, r.direction, cost)
        else:
            merged[key] = Reading(start, r.duration, r.kwh, r.direction, r.cost)
    return sorted(merged.values(), key=lambda r: (r.start, r.direction))


def _stamped_without_dst(readings: list[Reading], registers: dict[int, float]) -> bool:
    """True if, on daylight-saving days, the hourly data matches the meter's register
    reads only after the fixed-offset correction."""
    if len(registers) < 2:
        return False
    hourly = {int(r.start.timestamp()): r.kwh for r in readings if r.direction == "delivered" and r.duration == 3600}
    if not hourly:
        return False
    fixed = {int(r.start.timestamp()): r.kwh for r in _apply_dst_fix(
        [r for r in readings if r.direction == "delivered" and r.duration == 3600])}
    keys = sorted(registers)
    raw_ok = fix_ok = 0
    for a, b in zip(keys, keys[1:]):
        if not to_local(datetime.fromtimestamp(a, timezone.utc)).dst():
            continue  # identical either way outside DST
        want = registers[b] - registers[a]
        hours = range(a, b, 3600)
        for table, bump in ((hourly, "raw"), (fixed, "fix")):
            vals = [table.get(t) for t in hours]
            if None not in vals and abs(sum(vals) - want) <= 0.05:
                if bump == "raw":
                    raw_ok += 1
                else:
                    fix_ok += 1
    return fix_ok >= 3 and fix_ok > 2 * raw_ok


# --------------------------------------------------------------------------- CSV

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
    "%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M", "%Y-%m-%d", "%m/%d/%Y",
)


def _parse_local(value: str) -> datetime:
    value = value.strip().replace("  ", " ")
    # ISO with offset, e.g. 2026-01-01T00:00:00-05:00
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(value, fmt)
            return dt.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    raise ParseError(f"unrecognised date/time: {value!r}")


def _find_col(headers: list[str], *patterns: str) -> int | None:
    for pat in patterns:
        rx = re.compile(pat, re.I)
        for i, h in enumerate(headers):
            if rx.search(h):
                return i
    return None


def parse_csv(text: str) -> list[Reading]:
    lines = text.splitlines()
    # Skip preamble lines (account info etc.) until a header row with a date/time and usage column.
    header_idx = None
    for i, line in enumerate(lines[:50]):
        low = line.lower()
        if re.search(r"date|start|time|period", low) and re.search(r"kwh|usage|consumption|value|quantity", low):
            header_idx = i
            break
    if header_idx is None:
        raise ParseError("could not find a CSV header row with date and usage columns")

    rows = list(csv.reader(io.StringIO("\n".join(lines[header_idx:]))))
    headers = [h.strip() for h in rows[0]]
    c_start = _find_col(headers, r"^start", r"start.*(date|time)", r"interval.*start", r"date.*time", r"^time", r"^date")
    c_end = _find_col(headers, r"^end", r"end.*(date|time)", r"interval.*end")
    c_date = _find_col(headers, r"^date$", r"^day$")
    c_time = _find_col(headers, r"^(start )?time$", r"^hour")
    c_kwh = _find_col(headers, r"kwh", r"usage", r"consumption", r"quantity", r"^value$")
    c_cost = _find_col(headers, r"cost", r"\$", r"charge")
    c_type = _find_col(headers, r"^type$", r"direction", r"flow")
    if c_kwh is None:
        raise ParseError(f"no usage column found in headers {headers}")
    split_dt = c_date is not None and c_time is not None and c_date != c_time

    readings: list[Reading] = []
    for row in rows[1:]:
        if not row or len(row) <= c_kwh or not row[c_kwh].strip():
            continue
        try:
            if split_dt:
                start = _parse_local(f"{row[c_date]} {row[c_time].split('-')[0].strip()}")
            else:
                raw = row[c_start] if c_start is not None else row[0]
                start = _parse_local(re.split(r"\s+(?:to|-)\s+", raw.strip())[0])
            kwh = float(re.sub(r"[^\d.\-eE]", "", row[c_kwh]))
        except (ParseError, ValueError, IndexError):
            continue  # totals/footer rows
        duration = 3600
        if c_end is not None and c_end < len(row) and row[c_end].strip():
            try:
                secs = (_parse_local(row[c_end]) - start).total_seconds()
                duration = max(300, round(secs / 300) * 300)  # "00:00-00:59" style ends -> 3600
            except ParseError:
                pass
        cost = None
        if c_cost is not None and c_cost < len(row) and c_cost != c_kwh:
            try:
                cost = float(re.sub(r"[^\d.\-]", "", row[c_cost]))
            except ValueError:
                pass
        if not _plausible(int(start.timestamp()), duration, kwh):
            continue
        if cost is not None and not math.isfinite(cost):
            cost = None
        direction = "delivered"
        if c_type is not None and c_type < len(row) and re.search(r"gen|export|receiv|reverse", row[c_type], re.I):
            direction = "received"
        readings.append(Reading(start, duration, kwh, direction, cost))

    # If no end column, infer the interval from the spacing of consecutive readings.
    if c_end is None and len(readings) > 2:
        deltas = sorted(int((b.start - a.start).total_seconds())
                        for a, b in zip(readings, readings[1:]) if b.start > a.start)
        if deltas:
            step = deltas[len(deltas) // 2]
            readings = [Reading(r.start, step, r.kwh, r.direction, r.cost) for r in readings]
    if not readings:
        raise ParseError("CSV contained no usable readings")
    return readings


def iter_files(paths: Iterable[str | Path]) -> Iterable[Path]:
    for p in paths:
        p = Path(p)
        if p.is_dir():
            yield from sorted(x for x in p.rglob("*") if x.suffix.lower() in (".xml", ".csv", ".zip"))
        else:
            yield p


def to_local(dt: datetime) -> datetime:
    return dt.astimezone(LOCAL_TZ)


__all__ = ["Reading", "ParseError", "parse_file", "parse_bytes", "parse_espi_xml", "parse_csv",
           "iter_files", "to_local", "LOCAL_TZ", "timedelta"]


# --------------------------------------------------------------------------- bills (UsageSummary)

def _num(el: ET.Element | None, path: str) -> float | None:
    x = el.find(path, NS) if el is not None else None
    if x is None or x.text is None or not x.text.strip():
        return None
    if len(x.text) > 40:
        return None
    try:
        v = float(x.text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _mult(el: ET.Element | None, path: str) -> int | None:
    """A powerOfTenMultiplier: None if absent, ParseError if out of range."""
    v = _num(el, path)
    if v is None:
        return None
    if v != int(v) or abs(v) > MAX_POW10:
        raise ParseError("the file's powerOfTenMultiplier is out of range")
    return int(v)


def _line_kind(note: str, unit_cost: float | None) -> str:
    n = note.lower()
    if "hst" in n or "tax" in n:
        return "hst"
    if "rebate" in n:
        return "oer"
    if "delivery" in n:
        return "delivery"
    if "regulatory" in n:
        return "regulatory"
    if (unit_cost or 0) > 0 or re.search(r"peak|tier|ultra|overnight|electricity \(|commodity", n):
        return "electricity"
    return "other"


def parse_bills(data: bytes) -> list[dict]:
    """Bills from a Green Button 'Billing Data' file (ESPI UsageSummary), one dict per billing period.

    Money lines (uom 80) carry their amount scaled by measurement/powerOfTenMultiplier; the price
    per kWh (unitCost) is in thousandths of a dollar. Checked against Alectra bills: the TOU lines
    times their rates, plus delivery and regulatory, equal 'Total Electricity Charges', and HST and
    the Ontario Electricity Rebate are 13% and the OER rate of that.
    """
    root = _xml(data)
    bills = []
    latest = datetime.now(timezone.utc).timestamp() + 40 * 86400
    for s in root.iter(f"{{{ESPI}}}UsageSummary"):
        if len(bills) >= 600:  # 50 years of monthly bills; more is not a real file
            break
        start = _num(s, "espi:billingPeriod/espi:start")
        duration = _num(s, "espi:billingPeriod/espi:duration")
        if start is None or not duration or not (EARLIEST.timestamp() <= start <= latest) \
                or not (0 < duration <= MAX_BILL_DAYS * 86400):
            continue
        kwh_raw = _num(s, "espi:overallConsumptionLastPeriod/espi:value")
        kwh_mult = _mult(s, "espi:overallConsumptionLastPeriod/espi:powerOfTenMultiplier") or 0
        # Labelled Wh (uom 72), but after the multiplier Alectra's value is kWh (matches the bill's
        # "Usage (unadjusted)" line and the hourly data).
        kwh = round(kwh_raw * 10 ** kwh_mult, 3) if kwh_raw is not None else None
        lines, info = [], {}
        if kwh is not None and abs(kwh) > MAX_INTERVAL_KWH * 10:
            kwh = None
        for d in s.findall("espi:costAdditionalDetailLastPeriod", NS)[:200]:
            note = " ".join((d.findtext("espi:note", "", NS) or "").split())[:120]
            mult = _mult(d, "espi:measurement/espi:powerOfTenMultiplier")
            amount = _num(d, "espi:amount")
            value = _num(d, "espi:measurement/espi:value")
            uom = _num(d, "espi:measurement/espi:uom")
            unit_cost = _num(d, "espi:unitCost")
            if amount is not None:
                dollars = amount * 10 ** (mult if mult is not None else -2)
                if abs(dollars) > MAX_MONEY:
                    continue
                if note.lower() == "amount due":
                    info["amount_due"] = round(dollars, 2)
                    continue
                rate = unit_cost / 1000 if unit_cost and 0 < unit_cost < 10_000 else None
                kind = _line_kind(note, unit_cost)
                ps, pd = _num(d, "espi:itemPeriod/espi:start"), _num(d, "espi:itemPeriod/espi:duration")
                ok_period = ps is not None and pd and EARLIEST.timestamp() <= ps <= latest \
                    and 0 < pd <= MAX_BILL_DAYS * 86400
                lines.append({"label": note, "kind": kind, "amount": round(dollars, 2),
                              "rate": rate, "kwh": round(dollars / rate, 2) if rate else None,
                              "period": [int(ps), int(ps + pd)] if ok_period else None})
            elif value is not None:
                key = note.lower()
                if key == "total electricity charges" and abs(value * 10 ** (mult or 0)) <= MAX_MONEY:
                    info["stated_subtotal"] = round(value * 10 ** (mult or 0), 2)
                elif key in ("bill date", "due date") and uom == 27 and EARLIEST.timestamp() <= value <= latest:
                    info[key.replace(" ", "_")] = int(value)
        if not lines:
            continue
        tot = lambda k: round(sum(l["amount"] for l in lines if l["kind"] == k), 2)  # noqa: E731
        electricity, delivery, regulatory, other = tot("electricity"), tot("delivery"), tot("regulatory"), tot("other")
        subtotal = round(electricity + delivery + regulatory + other, 2)
        hst, oer = tot("hst"), tot("oer")
        names = " ".join(l["label"].lower() for l in lines if l["kind"] == "electricity")
        plan = "ulo" if "ultra" in names or "overnight" in names else "tiered" if "tier" in names else \
            "tou" if "peak" in names else None
        bills.append({
            "start": int(start), "days": round(duration / 86400), "end": int(start + duration), "kwh": kwh,
            "plan": plan, "lines": lines, "electricity": electricity, "delivery": delivery, "regulatory": regulatory,
            "other": other, "subtotal": subtotal, "hst": hst, "oer": oer, "total": round(subtotal + hst - oer, 2),
            "amount_due": info.get("amount_due"), "stated_subtotal": info.get("stated_subtotal"),
            "bill_date": info.get("bill_date"), "due_date": info.get("due_date"),
        })
    return bills


def has_bills(data: bytes) -> bool:
    return b"UsageSummary" in data


def parse_green_button(data: bytes) -> tuple[list[Reading], list[dict]]:
    """Usage readings and/or bills from one ESPI XML file (Usage Data, Billing Data or both)."""
    readings = parse_espi_xml(data) if b"IntervalBlock" in data else []
    bills = parse_bills(data) if has_bills(data) else []
    if not readings and not bills:
        raise ParseError("no usage readings or bills found; download “Electricity Usage Data” or “Billing Data”")
    return readings, bills
