"""Admin page API, blocking accounts and the schema upgrade, on a temporary SQLite database."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from greenbutton import auth, autodownload, db
from greenbutton.server import create_app

HDR = {"X-GB": "1"}


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        autodownload.ensure_key(d / "secret.key")
        self.cfg = {"database": {"backend": "sqlite", "path": str(d / "t.db")},
                    "web": {"secret_key_file": str(d / "secret.key")}}
        with db.connect(self.cfg) as c:
            db.init_schema(c)
            self.admin = auth.create_user(c, "boss", "passw0rd!", is_admin=True)
            self.friend = auth.create_user(c, "friend", "passw0rd!")
        self.app = create_app(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, name):
        cl = self.app.test_client()
        r = cl.post("/api/login", json={"username": name, "password": "passw0rd!"}, headers=HDR)
        return cl, r

    def act(self, cl, uid, **body):
        return cl.post(f"/api/admin/users/{uid}", json=body, headers=HDR)

    def test_only_admins(self):
        cl, _ = self.login("friend")
        self.assertEqual(cl.get("/api/admin").status_code, 403)
        self.assertEqual(self.act(cl, self.admin.id, action="block").status_code, 403)
        self.assertEqual(cl.post("/api/admin/invite", json={"action": "new"}, headers=HDR).status_code, 403)
        self.assertEqual(self.app.test_client().get("/api/admin").status_code, 401)

    def test_list_and_invite(self):
        cl, _ = self.login("boss")
        r = cl.get("/api/admin").get_json()
        self.assertEqual([u["username"] for u in r["users"]], ["boss", "friend"])
        self.assertIsNone(r["invite_code"])
        code = cl.post("/api/admin/invite", json={"action": "new"}, headers=HDR).get_json()["invite_code"]
        self.assertTrue(code)
        self.assertEqual(cl.post("/api/admin/invite", json={"action": "set", "code": "a b"}, headers=HDR).status_code, 400)
        cl.post("/api/admin/invite", json={"action": "set", "code": "friends-2026"}, headers=HDR)
        self.assertEqual(cl.get("/api/admin").get_json()["invite_code"], "friends-2026")
        cl.post("/api/admin/invite", json={"action": "off"}, headers=HDR)
        self.assertIsNone(cl.get("/api/admin").get_json()["invite_code"])

    def test_site_name(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/me").get_json()["site"], {"title": "Home Energy", "subtitle": "Green Button"})
        fcl, _ = self.login("friend")
        self.assertEqual(fcl.post("/api/admin/site", json={"title": "X"}, headers=HDR).status_code, 403)
        cl, _ = self.login("boss")
        for bad in ({"title": "", "subtitle": ""}, {"title": "x" * 41, "subtitle": ""}, {"title": "ok", "subtitle": "y" * 61}):
            self.assertEqual(cl.post("/api/admin/site", json=bad, headers=HDR).status_code, 400)
        r = cl.post("/api/admin/site", json={"title": "  Smith   Family\x00 Energy ", "subtitle": ""}, headers=HDR)
        self.assertEqual(r.get_json()["site"], {"title": "Smith Family Energy", "subtitle": ""})
        self.assertEqual(anon.get("/api/me").get_json()["site"]["title"], "Smith Family Energy")
        self.assertEqual(cl.get("/api/admin").get_json()["site"]["subtitle"], "")

    def test_block_ends_sessions_and_login(self):
        fcl, _ = self.login("friend")
        self.assertEqual(fcl.get("/api/imports").status_code, 200)
        cl, _ = self.login("boss")
        self.assertEqual(self.act(cl, self.friend.id, action="block").status_code, 200)
        self.assertEqual(fcl.get("/api/imports").status_code, 401)       # logged out
        _, r = self.login("friend")
        self.assertEqual(r.status_code, 403)
        self.assertIn("blocked", r.get_json()["error"])
        self.act(cl, self.friend.id, action="unblock")
        self.assertEqual(self.login("friend")[1].status_code, 200)

    def test_not_on_yourself(self):
        cl, _ = self.login("boss")
        for a in ("block", "remove-admin", "delete"):
            self.assertEqual(self.act(cl, self.admin.id, action=a, confirm="boss").status_code, 400)

    def test_manage_user(self):
        cl, _ = self.login("boss")
        tmp = self.act(cl, self.friend.id, action="reset-password").get_json()["password"]
        r = self.app.test_client().post("/api/login", json={"username": "friend", "password": tmp}, headers=HDR)
        self.assertTrue(r.get_json()["user"]["must_change_password"])
        self.assertEqual(self.act(cl, self.friend.id, action="rename", username="boss").status_code, 400)  # taken
        self.assertEqual(self.act(cl, self.friend.id, action="rename", username="Pal").get_json()["username"], "pal")
        self.act(cl, self.friend.id, action="plan", plan="ulo")
        self.act(cl, self.friend.id, action="alectra-set", account_name="Jane Doe",
                 account_number="1234567890", phone="905-555-0123")
        u = next(x for x in cl.get("/api/admin").get_json()["users"] if x["id"] == self.friend.id)
        self.assertEqual((u["username"], u["current_plan"], u["auto"]["account_number"]), ("pal", "ulo", "••••••7890"))
        self.assertNotIn("prefill", u["auto"])  # admins see masked details only
        self.assertEqual(self.act(cl, self.friend.id, action="delete", confirm="friend").status_code, 400)
        self.assertEqual(self.act(cl, self.friend.id, action="delete", confirm="pal").status_code, 200)
        self.assertEqual(len(cl.get("/api/admin").get_json()["users"]), 1)


class UpgradeTests(unittest.TestCase):
    def test_adds_blocked_column(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "old.db"
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, "
                        "password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, must_change_password "
                        "INTEGER NOT NULL DEFAULT 0, current_plan TEXT NOT NULL DEFAULT 'tou', data_version INTEGER "
                        "NOT NULL DEFAULT 0, created_at DATETIME NOT NULL DEFAULT (datetime('now','localtime')), "
                        "last_login_at DATETIME NULL)")
            old.execute("INSERT INTO users(username, password_hash) VALUES ('old', 'x')")
            old.commit()
            old.close()
            with db.connect({"database": {"backend": "sqlite", "path": str(path)}}) as c:
                db.init_schema(c)
                db.init_schema(c)
                self.assertFalse(auth.get_user(c, username="old").blocked)


if __name__ == "__main__":
    unittest.main()
