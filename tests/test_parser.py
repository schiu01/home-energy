"""Regression tests for the ESPI parser, modelled on Alectra's real Green Button export:
hourly delivered + hourly net (same values) + daily register (odometer) reads."""
import unittest

from greenbutton.parser import parse_espi_xml

BASE = "https://example.invalid/espi/1_1/resource/RetailCustomer/1/UsagePoint/1"


def _rt(rid, flow, accum, interval):
    return f"""<entry><link rel="self" href="https://example.invalid/espi/1_1/resource/ReadingType/{rid}"/>
      <content><espi:ReadingType><espi:accumulationBehaviour>{accum}</espi:accumulationBehaviour>
      <espi:flowDirection>{flow}</espi:flowDirection><espi:intervalLength>{interval}</espi:intervalLength>
      <espi:powerOfTenMultiplier>-3</espi:powerOfTenMultiplier><espi:uom>72</espi:uom></espi:ReadingType></content></entry>"""


def _mr(mid, rid):
    return f"""<entry><link rel="self" href="{BASE}/MeterReading/{mid}"/>
      <link rel="related" href="{BASE}/MeterReading/{mid}/IntervalBlock"/>
      <link rel="related" href="https://example.invalid/espi/1_1/resource/ReadingType/{rid}"/>
      <content><espi:MeterReading/></content></entry>"""


def _ib(mid, readings):
    irs = "".join(f"<espi:IntervalReading><espi:timePeriod><espi:duration>{d}</espi:duration><espi:start>{s}</espi:start>"
                  f"</espi:timePeriod><espi:value>{v}</espi:value></espi:IntervalReading>" for s, d, v in readings)
    return f"""<entry><link rel="up" href="{BASE}/MeterReading/{mid}/IntervalBlock"/>
      <content><espi:IntervalBlock>{irs}</espi:IntervalBlock></content></entry>"""


T0 = 1795996800  # 2026-12-01 00:00Z
HOURS = [(T0 + i * 3600, 3600, 1000000 + i * 10000) for i in range(24)]  # 1.00 .. 1.23 kWh
FEED = f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">
  {_rt("S1", 1, 4, 3600)}{_rt("S12", 4, 4, 3600)}{_rt("S123", 1, 1, 86400)}
  {_mr("S1", "S1")}{_ib("S1", HOURS)}
  {_mr("S12", "S12")}{_ib("S12", HOURS)}
  {_mr("S123", "S123")}{_ib("S123", [(T0 + 18000, 0, 35183490000)])}
</feed>""".encode()


class AlectraStyleFeed(unittest.TestCase):
    def setUp(self):
        self.readings = parse_espi_xml(FEED)

    def test_register_reads_are_ignored(self):
        self.assertTrue(all(r.kwh < 100 for r in self.readings), "odometer value leaked into usage")
        self.assertTrue(all(r.duration > 0 for r in self.readings))

    def test_delivered_and_net_kept_apart(self):
        delivered = [r for r in self.readings if r.direction == "delivered"]
        net = [r for r in self.readings if r.direction == "net"]
        self.assertEqual(len(delivered), 24)
        self.assertEqual(len(net), 24)

    def test_scaling_to_kwh(self):
        delivered = sorted((r for r in self.readings if r.direction == "delivered"), key=lambda r: r.start)
        self.assertAlmostEqual(delivered[0].kwh, 1.0)
        self.assertAlmostEqual(sum(r.kwh for r in delivered), sum(1.0 + i * 0.01 for i in range(24)))

    def test_prefix_ids_do_not_collide(self):
        # MeterReading S1 must not claim blocks of S12 / S123 (string-prefix bug).
        self.assertEqual({r.direction for r in self.readings}, {"delivered", "net"})


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- DST stamping (Alectra/Savage)
from datetime import datetime, timezone  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

TOR = ZoneInfo("America/Toronto")


def _feed(days, shift):
    """Hourly data for consecutive local days plus cumulative register reads at true local
    midnights. shift=1 reproduces a provider that stamps with a fixed EST offset."""
    hrs, regs, total = [], {}, 1_000_000_000  # register in 10^-3 Wh units
    for d in days:
        t0 = int(datetime(d.year, d.month, d.day, tzinfo=TOR).timestamp())
        t1 = int(datetime.fromordinal(d.toordinal() + 1).replace(tzinfo=TOR).timestamp())
        regs[t0] = total
        for i in range((t1 - t0) // 3600):
            v = (500000 + i * 100000) * (d.day % 4 + 1)  # every day different, like real data
            hrs.append((t0 + (i + shift) * 3600, 3600, v))
            total += v
        regs[t1] = total
    return f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">
      {_rt("S1", 1, 4, 3600)}{_rt("S2", 1, 1, 86400)}
      {_mr("S1", "S1")}{_ib("S1", hrs)}{_mr("S2", "S2")}{_ib("S2", [(k, 0, v) for k, v in sorted(regs.items())])}</feed>""".encode()


class DstStamping(unittest.TestCase):
    SUMMER = [datetime(2026, 7, d).date() for d in range(6, 11)]
    WINTER = [datetime(2026, 1, d).date() for d in range(6, 11)]

    def test_shifted_summer_data_is_corrected(self):
        rs = parse_espi_xml(_feed(self.SUMMER, shift=1))
        first = min(r.start for r in rs).astimezone(TOR)
        self.assertEqual((first.hour, first.minute), (0, 0), "first reading should be local midnight")

    def test_correct_summer_data_left_alone(self):
        rs = parse_espi_xml(_feed(self.SUMMER, shift=0))
        self.assertEqual(min(r.start for r in rs).astimezone(TOR).hour, 0)

    def test_winter_unaffected(self):
        rs = parse_espi_xml(_feed(self.WINTER, shift=0))
        self.assertEqual(min(r.start for r in rs).astimezone(TOR).hour, 0)
        self.assertEqual(len(rs), 5 * 24)

    def test_forced_off(self):
        rs = parse_espi_xml(_feed(self.SUMMER, shift=1), dst_fix="off")
        self.assertEqual(min(r.start for r in rs).astimezone(TOR).hour, 1)
