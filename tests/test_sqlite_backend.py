"""The storage layer on SQLite (a temporary file): accounts, sessions, readings, dashboards, settings."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet

from greenbutton import auth, autodownload, dashboards, db
from greenbutton.parser import Reading
from greenbutton.rates import RateBook
from greenbutton.store import Store


def hourly(days: int, start=datetime(2025, 1, 1, 5, tzinfo=timezone.utc), kwh=1.0):
    return [Reading(start + timedelta(hours=h), 3600, kwh + (h % 24) / 24, "delivered") for h in range(days * 24)]


class SqliteBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {"database": {"backend": "sqlite", "path": str(Path(self.tmp.name) / "t.db")}}
        self.conn = db.connect(self.cfg)
        db.init_schema(self.conn)
        db.init_schema(self.conn)  # safe to run twice

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_backend_choice(self):
        self.assertEqual(db.backend({}), "sqlite")
        self.assertEqual(db.backend({"mysql": {"user": "x"}}), "mysql")  # existing configs keep MySQL
        self.assertEqual(db.backend({"database": {"backend": "sqlite"}, "mysql": {"user": "x"}}), "sqlite")
        with self.assertRaises(db.DBError):
            db.backend({"database": {"backend": "oracle"}})
        self.assertEqual(oct(Path(self.cfg["database"]["path"]).stat().st_mode & 0o777), "0o600")

    def test_settings_upsert(self):
        db.set_setting(self.conn, "invite_code", "a")
        db.set_setting(self.conn, "invite_code", "b")
        self.assertEqual(db.get_setting(self.conn, "invite_code"), "b")
        self.assertTrue(auth.check_invite(self.conn, "b"))
        self.assertFalse(auth.check_invite(self.conn, "a"))

    def test_accounts_and_sessions(self):
        u = auth.create_user(self.conn, "Jane", "passw0rd!", is_admin=True)
        self.assertEqual(u.username, "jane")
        with self.assertRaises(auth.AuthError):
            auth.create_user(self.conn, "JANE", "passw0rd!")
        self.assertIsNone(auth.authenticate(self.conn, "jane", "wrong-pw1!"))
        self.assertEqual(auth.authenticate(self.conn, "JANE", "passw0rd!").id, u.id)
        token = auth.create_session(self.conn, u.id)
        self.assertEqual(auth.session_user(self.conn, token).username, "jane")
        auth.set_password(self.conn, u.id, "newpassw0rd!")
        self.assertIsNone(auth.session_user(self.conn, token))  # password change ends sessions
        self.assertEqual(auth.owner(self.conn).id, u.id)
        rows = auth.list_users(self.conn)
        self.assertIsInstance(db.as_dt(rows[0]["created_at"]), datetime)

    def test_readings_upsert_dashboard_and_delete(self):
        u = auth.create_user(self.conn, "jane", "passw0rd!")
        st = Store(self.conn, u.id)
        self.assertEqual(st.add(hourly(40), "a.xml", kind="upload"), 960)
        st.add(hourly(10, kwh=2.0), "b.xml", kind="upload")  # overlapping file replaces values
        self.assertEqual(st.count(), 960)
        self.assertAlmostEqual(st.readings()[0].kwh, 2.0)
        self.assertRegex(st.last_import(), r"^\d{4}-\d\d-\d\d \d\d:\d\d$")
        self.assertEqual(len(st.imports()), 2)
        u = auth.get_user(self.conn, user_id=u.id)
        self.assertEqual(u.data_version, 2)
        steps = []
        blob = dashboards.get(self.conn, u, RateBook(), progress=lambda f, label: steps.append(f))
        self.assertTrue(steps and steps == sorted(steps) and 0 <= steps[0] and steps[-1] <= 1)  # progress only moves forward
        self.assertEqual(dashboards.get(self.conn, u, RateBook()), blob)  # cached
        self.assertEqual(st.delete_all(), 960)
        with self.assertRaises(dashboards.NotEnoughData):
            dashboards.get(self.conn, auth.get_user(self.conn, user_id=u.id), RateBook())

    def test_delete_user_cascades(self):
        u = auth.create_user(self.conn, "jane", "passw0rd!")
        Store(self.conn, u.id).add(hourly(3), "a.xml")
        auth.delete_user(self.conn, u.id)
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM readings")
            self.assertEqual(cur.fetchone()[0], 0)

    def test_alectra_link(self):
        u = auth.create_user(self.conn, "jane", "passw0rd!")
        f = Fernet(Fernet.generate_key())
        d = autodownload.clean_details("JANE  DOE", "123-456-7890", "+1 (905) 555-0123")
        autodownload.save_link(self.conn, f, u.id, d, set_by="user")
        autodownload.save_link(self.conn, f, u.id, d, set_by="admin")  # saving again updates
        s = autodownload.link_status(self.conn, f, u.id)
        self.assertEqual((s["account_name"], s["account_number"], s["phone"]), ("JANE DOE", "••••••7890", "••••••0123"))
        self.assertTrue(s["requested_at"])
        with self.assertRaises(autodownload.SetupError):  # already queued
            autodownload.request_now(self.conn, u.id)
        autodownload._record(self.conn, u.id, False, "bad details", auto_pause=True)
        self.assertEqual(autodownload.link_status(self.conn, f, u.id)["fail_count"], 1)


if __name__ == "__main__":
    unittest.main()
