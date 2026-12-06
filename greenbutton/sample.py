"""Generate a synthetic ESPI XML Green Button file, for trying the tools without real data."""

from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta
from pathlib import Path

from .parser import LOCAL_TZ

HEADER = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">
  <id>urn:uuid:sample-feed</id><title>Sample Green Button data (synthetic)</title>
  <entry>
    <id>urn:uuid:up1</id>
    <link rel="self" href="https://example.invalid/espi/1_1/resource/RetailCustomer/1/UsagePoint/1"/>
    <content><espi:UsagePoint><espi:ServiceCategory><espi:kind>0</espi:kind></espi:ServiceCategory></espi:UsagePoint></content>
  </entry>
  <entry>
    <id>urn:uuid:mr1</id>
    <link rel="self" href="https://example.invalid/espi/1_1/resource/RetailCustomer/1/UsagePoint/1/MeterReading/1"/>
    <link rel="related" href="https://example.invalid/espi/1_1/resource/ReadingType/1"/>
    <content><espi:MeterReading/></content>
  </entry>
  <entry>
    <id>urn:uuid:rt1</id>
    <link rel="self" href="https://example.invalid/espi/1_1/resource/ReadingType/1"/>
    <content><espi:ReadingType>
      <espi:accumulationBehaviour>4</espi:accumulationBehaviour><espi:commodity>1</espi:commodity>
      <espi:flowDirection>1</espi:flowDirection><espi:intervalLength>3600</espi:intervalLength>
      <espi:powerOfTenMultiplier>0</espi:powerOfTenMultiplier><espi:uom>72</espi:uom>
    </espi:ReadingType></content>
  </entry>
"""


def generate(out: Path, days: int = 400, end: date | None = None, seed: int = 7) -> Path:
    rnd = random.Random(seed)
    end = end or date.today()
    start_day = end - timedelta(days=days)
    blocks = []
    d = start_day
    while d < end:
        readings = []
        start_local = datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)
        next_local = datetime.combine(d + timedelta(days=1), datetime.min.time(), LOCAL_TZ)
        t0 = int(start_local.timestamp())
        n_hours = int((next_local.timestamp() - t0) // 3600)
        doy = d.timetuple().tm_yday
        heating = max(0.0, math.cos((doy - 15) / 365 * 2 * math.pi))  # winter
        cooling = max(0.0, -math.cos((doy - 15) / 365 * 2 * math.pi)) ** 2  # summer AC
        weekend = d.weekday() >= 5
        big_day = rnd.random() < 0.02
        for i in range(n_hours):
            h = (start_local + timedelta(hours=i)).hour
            kw = 0.32  # baseload
            kw += 0.6 * math.exp(-((h - 7.5) ** 2) / 2) * (0.6 if weekend else 1)
            kw += 1.1 * math.exp(-((h - 18.5) ** 2) / 4)
            if weekend:
                kw += 0.4 * math.exp(-((h - 13) ** 2) / 8)
            kw += heating * 0.5 * (1 if 6 <= h <= 22 else 0.5)
            kw += cooling * 1.8 * math.exp(-((h - 16) ** 2) / 10)
            if h in (0, 1, 2) and rnd.random() < 0.25:
                kw += 6.0 * 0.5  # occasional overnight EV charging
            if big_day and 10 <= h <= 20:
                kw += 1.5
            kw *= rnd.uniform(0.8, 1.2)
            readings.append(f"<espi:IntervalReading><espi:timePeriod><espi:duration>3600</espi:duration>"
                            f"<espi:start>{t0 + i * 3600}</espi:start></espi:timePeriod>"
                            f"<espi:value>{int(kw * 1000)}</espi:value></espi:IntervalReading>")
        blocks.append(
            "  <entry><id>urn:uuid:ib-%s</id>\n"
            '    <link rel="up" href="https://example.invalid/espi/1_1/resource/RetailCustomer/1/UsagePoint/1/MeterReading/1/IntervalBlock"/>\n'
            "    <content><espi:IntervalBlock><espi:interval><espi:duration>%d</espi:duration><espi:start>%d</espi:start></espi:interval>\n%s\n"
            "    </espi:IntervalBlock></content></entry>\n" % (d.isoformat(), n_hours * 3600, t0, "\n".join(readings)))
        d += timedelta(days=1)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(HEADER + "".join(blocks) + "</feed>\n")
    return out
