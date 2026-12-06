"""Denial-of-service and input-validation protections."""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from greenbutton import auth, autodownload, db, parser
from greenbutton.server import MAX_BODY_BYTES, RateLimiter, create_app

HDR = {"X-GB": "1"}


def feed(pow10="0", value="5", start="1700000000", duration="3600", prefix=b""):
    return prefix + (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">'
        f'<entry><content><espi:ReadingType><espi:powerOfTenMultiplier>{pow10}</espi:powerOfTenMultiplier>'
        '</espi:ReadingType></content></entry><entry><content><espi:IntervalBlock><espi:IntervalReading>'
        f'<espi:timePeriod><espi:duration>{duration}</espi:duration><espi:start>{start}</espi:start></espi:timePeriod>'
        f'<espi:value>{value}</espi:value></espi:IntervalReading></espi:IntervalBlock></content></entry></feed>').encode()


def bill(mult="-2", amount="12345", start="1700000000", duration="2592000"):
    return ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi"><entry><content>'
            f'<espi:UsageSummary><espi:billingPeriod><espi:duration>{duration}</espi:duration><espi:start>{start}'
            '</espi:start></espi:billingPeriod><espi:costAdditionalDetailLastPeriod><espi:note>On-Peak</espi:note>'
            f'<espi:amount>{amount}</espi:amount><espi:measurement><espi:powerOfTenMultiplier>{mult}'
            '</espi:powerOfTenMultiplier></espi:measurement></espi:costAdditionalDetailLastPeriod>'
            '</espi:UsageSummary></content></entry></feed>').encode()


class ParserTests(unittest.TestCase):
    def fast(self, data):
        """Parse in a thread and fail if it takes more than a second (the old code hung forever)."""
        out = {}

        def run():
            try:
                out["r"] = parser.parse_green_button(data)
            except parser.ParseError as exc:
                out["e"] = exc
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(1.0)
        self.assertFalse(t.is_alive(), "parser took too long")
        return out

    def test_good_file(self):
        self.assertEqual(len(self.fast(feed())["r"][0]), 1)

    def test_huge_multiplier_refused_quickly(self):
        self.assertIn("e", self.fast(feed(pow10="99999999999")))
        self.assertIn("e", self.fast(bill(mult="99999999999")))

    def test_out_of_range_values_skipped(self):
        for kw in ({"value": "9" * 4000}, {"start": "253402300000"}, {"start": "100"},
                   {"duration": "999999999"}, {"value": "nan"}):
            self.assertIn("e", self.fast(feed(**kw)), kw)  # nothing usable left
        self.assertIn("e", self.fast(bill(amount="inf")))
        self.assertIn("e", self.fast(bill(duration="99999999")))

    def test_doctype_refused_anywhere(self):
        evil = b'<!--' + b'x' * 5000 + b'--><!DOCTYPE f [<!ENTITY a "b">]>'
        self.assertIn("DOCTYPE", str(self.fast(feed(prefix=evil))["e"]))
        self.assertIn("e", self.fast(b'<!doctype feed SYSTEM "file:///etc/passwd">' + feed()))


class RateLimiterTests(unittest.TestCase):
    def test_bounded_memory(self):
        rl = RateLimiter(3, 60)
        old, RateLimiter.MAX_KEYS = RateLimiter.MAX_KEYS, 100
        try:
            for i in range(1000):
                self.assertFalse(rl.blocked(f"k{i}"))  # checking alone stores nothing
                rl.hit(f"k{i}")
            self.assertLessEqual(len(rl.events), 100)
        finally:
            RateLimiter.MAX_KEYS = old
        for _ in range(10):
            rl.hit("x")
        self.assertTrue(rl.blocked("x"))
        self.assertLessEqual(len(rl.events["x"]), 3)

    def test_window(self):
        rl = RateLimiter(2, 0.05)
        rl.hit("a"); rl.hit("a")
        self.assertTrue(rl.blocked("a"))
        time.sleep(0.06)
        self.assertFalse(rl.blocked("a"))
        self.assertNotIn("a", rl.events)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        autodownload.ensure_key(d / "secret.key")
        self.cfg = {"database": {"backend": "sqlite", "path": str(d / "t.db")},
                    "web": {"secret_key_file": str(d / "secret.key"), "api_requests_per_minute": 1000}}
        with db.connect(self.cfg) as c:
            db.init_schema(c)
            auth.create_user(c, "jane", "passw0rd!")
        self.app = create_app(self.cfg)
        self.cl = self.app.test_client()
        self.cl.post("/api/login", json={"username": "jane", "password": "passw0rd!"}, headers=HDR)

    def tearDown(self):
        self.tmp.cleanup()

    def test_body_limits(self):
        big = b'{"plan":"' + b"x" * (MAX_BODY_BYTES + 10) + b'"}'
        r = self.cl.post("/api/plan", data=big, headers={**HDR, "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.cl.post("/api/plan", json=["not", "a", "dict"], headers=HDR).status_code, 400)

    def test_wrong_password_checks_limited(self):
        codes = [self.cl.post("/api/delete-data", json={"password": "wrong1!xx"}, headers=HDR).status_code
                 for _ in range(12)]
        self.assertEqual(codes[:10], [403] * 10)
        self.assertEqual(codes[10:], [429, 429])

    def test_api_rate_limit(self):
        app = create_app({**self.cfg, "web": {**self.cfg["web"], "api_requests_per_minute": 5}})
        cl = app.test_client()
        self.assertEqual([cl.get("/api/me").status_code for _ in range(7)], [200] * 5 + [429, 429])

    def test_crafted_upload(self):
        r = self.cl.post("/api/upload", data={"files": (__import__("io").BytesIO(feed(pow10="99999999999")), "e.xml")},
                         headers=HDR, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertIn("out of range", r.get_json()["results"][0]["error"])

    def test_build_progress(self):
        self.assertEqual(self.cl.get("/api/data/progress").get_json(), {"building": False})
        self.assertEqual(self.app.test_client().get("/api/data/progress").status_code, 401)

    def test_sessions_capped(self):
        with db.connect(self.cfg) as c:
            u = auth.get_user(c, username="jane")
            for _ in range(auth.MAX_SESSIONS + 5):
                auth.create_session(c, u.id)
            with c.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM sessions WHERE user_id=%s", (u.id,))
                self.assertEqual(cur.fetchone()[0], auth.MAX_SESSIONS)


if __name__ == "__main__":
    unittest.main()
