"""Alectra details live only in the database: old config.toml details are moved there."""
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from greenbutton import auth, autodownload, db, download

OLD = '''data_dir = "data"
method = "gbportal"

[gbportal]
url = "https://example.invalid/"
# Exactly as printed on your bill. Or use ALECTRA_ACCOUNT_NAME / ALECTRA_ACCOUNT_NUMBER / ALECTRA_PHONE.
account_name = "JANE DOE"
account_number = "123-456-7890"   # 10 digits
phone = "905 555 0123"
# chunk_days = 92

[portal]
phone = "keep me"
'''


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.conn = db.connect({"database": {"backend": "sqlite", "path": str(d / "t.db")}})
        db.init_schema(self.conn)
        self.owner = auth.create_user(self.conn, "jane", "passw0rd!", is_admin=True)
        self.f = Fernet(Fernet.generate_key())
        self.path = d / "config.toml"
        self.path.write_text(OLD)
        self.path.chmod(0o600)
        import tomllib
        self.cfg = tomllib.loads(OLD)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_move_and_strip(self):
        logs = []
        self.assertTrue(autodownload.move_config_details(self.conn, self.f, self.cfg, self.owner, self.path, log=logs.append))
        self.assertEqual(autodownload.saved_identity(self.conn, self.f, self.owner.id), ("JANE DOE", "1234567890", "9055550123"))
        s = self.conn.cursor()
        s.execute("SELECT requested_at, set_by FROM alectra_links")
        self.assertEqual(s.fetchone(), (None, "user"))  # not queued: the daily run picks it up
        text = self.path.read_text()
        for gone in ("JANE DOE", "123-456-7890", "905 555 0123", "ALECTRA_ACCOUNT_NAME"):
            self.assertNotIn(gone, text)
        for kept in ('url = "https://example.invalid/"', "# chunk_days = 92", 'phone = "keep me"', "[portal]"):
            self.assertIn(kept, text)
        self.assertEqual(oct(self.path.stat().st_mode & 0o777), "0o600")
        # already saved: a second run doesn't overwrite what's in the database
        self.assertFalse(autodownload.move_config_details(self.conn, self.f, self.cfg, self.owner, log=logs.append))

    def test_download_needs_saved_details(self):
        with self.assertRaises(download.DownloadError):
            download.gbportal_download(Path(self.tmp.name) / "p", Path(self.tmp.name) / "o", {}, identity=None)


if __name__ == "__main__":
    unittest.main()
