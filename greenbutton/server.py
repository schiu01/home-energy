"""Multi-user web app: accounts, Green Button XML uploads and per-user dashboards.

Run with `gb serve` (waitress, 127.0.0.1:8740) behind nginx, which forwards
/energy/ here. The page itself (index.html, app.js, app.css) is public; every
/api/ call except login and sign-up needs a session cookie.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from pathlib import Path

from flask import Flask, Response, g, jsonify, request, send_from_directory

from . import auth, autodownload, dashboards, db, parser
from .rates import RateBook
from .store import Store

APP_DIR = Path(__file__).with_name("webapp")
STATIC = {"app.js", "app.css"}
COOKIE = "gb_session"
MAX_FILE_MB = 25
MAX_FILES = 30
MAX_UPLOAD_MB = 100          # one upload request in total (nginx allows the same)
MAX_BODY_BYTES = 64 * 1024   # every other request (JSON forms)
MAX_READINGS_PER_USER = 400_000   # about 15 years of hourly use and solar
MAX_BILLS_PER_USER = 600
UPLOAD_SLOTS = 2             # uploads parsed at the same time (an XML file takes ~10x its size in memory)
TRUSTED_PROXIES = {"127.0.0.1", "::1"}


class RateLimiter:
    """In-memory sliding window: at most `limit` events per `window` seconds per key.
    Keys with no recent events are dropped, so memory stays bounded however many keys are tried."""

    MAX_KEYS = 50_000

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.events: dict[str, deque] = {}
        self.lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque | None:
        q = self.events.get(key)
        if q is not None:
            while q and q[0] < now - self.window:
                q.popleft()
            if not q:
                del self.events[key]
                return None
        return q

    def blocked(self, key: str) -> bool:
        key = key[:200]
        with self.lock:
            q = self._prune(key, time.monotonic())
            return q is not None and len(q) >= self.limit

    def hit(self, key: str) -> None:
        key = key[:200]
        now = time.monotonic()
        with self.lock:
            if len(self.events) >= self.MAX_KEYS:
                for k in list(self.events):
                    self._prune(k, now)
                while len(self.events) >= self.MAX_KEYS:  # still full: forget the oldest keys
                    del self.events[next(iter(self.events))]
            q = self.events.setdefault(key, deque())
            q.append(now)
            if len(q) > self.limit:
                q.popleft()  # only the last `limit` events matter

    def clear(self, key: str) -> None:
        with self.lock:
            self.events.pop(key[:200], None)


def create_app(cfg: dict) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
    rates = RateBook.from_config(cfg.get("prices"))
    web = cfg.get("web") or {}
    build_lock = threading.Lock()
    upload_slots = threading.BoundedSemaphore(UPLOAD_SLOTS)
    login_fail = RateLimiter(int(web.get("login_attempts", 8)), 15 * 60)   # per IP+username
    login_ip = RateLimiter(40, 15 * 60)                                     # per IP, any username
    signups = RateLimiter(5, 60 * 60)                                       # per IP
    uploads = RateLimiter(60, 60 * 60)                                      # files per user
    alectra_saves = RateLimiter(6, 60 * 60)                                 # detail changes per user
    name_checks = RateLimiter(60, 10 * 60)                                  # username checks per IP
    api_ip = RateLimiter(int(web.get("api_requests_per_minute", 300)), 60)  # any API call, per IP
    pw_checks = RateLimiter(10, 15 * 60)                                    # wrong current password, per user
    user_logins = RateLimiter(30, 60 * 60)                                  # successful logins, per user
    root = Path(__file__).resolve().parent.parent
    key_file = autodownload.key_path(cfg, root)

    def fernet():
        return autodownload.load_fernet(key_file)

    with db.connect(cfg) as conn:
        db.init_schema(conn)

    # -------------------------------------------------------------- plumbing
    def conn():
        if "db" not in g:
            g.db = db.connect(cfg)
        return g.db

    @app.teardown_appcontext
    def _close(_exc):
        c = g.pop("db", None)
        if c is not None:
            c.close()

    def client_ip() -> str:
        ip = request.remote_addr or ""
        if ip in TRUSTED_PROXIES:  # behind nginx: trust its X-Real-IP
            ip = request.headers.get("X-Real-IP", ip)
        return ip

    def is_https() -> bool:
        if request.remote_addr in TRUSTED_PROXIES:
            return request.headers.get("X-Forwarded-Proto", request.scheme) == "https"
        return request.scheme == "https"

    def cookie_path() -> str:
        prefix = request.headers.get("X-Forwarded-Prefix", "") if request.remote_addr in TRUSTED_PROXIES else ""
        return (prefix.rstrip("/") or "") + "/"

    def error(msg: str, status: int = 400):
        return jsonify({"error": msg}), status

    def current_user() -> auth.User | None:
        if "user" not in g:
            g.user = auth.session_user(conn(), request.cookies.get(COOKIE))
        return g.user

    def set_session_cookie(resp: Response, token: str) -> Response:
        resp.set_cookie(COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, secure=is_https(),
                        samesite="Lax", path=cookie_path())
        return resp

    @app.before_request
    def _limits():
        """Small bodies except for uploads, and a per-IP cap on API calls."""
        if request.path != "/api/upload":
            request.max_content_length = MAX_BODY_BYTES
            if (request.content_length or 0) > MAX_BODY_BYTES:
                return error("Request too large.", 413)
        if request.path.startswith("/api/"):
            ip = client_ip()
            if api_ip.blocked(ip):
                return error("Too many requests. Wait a minute and try again.", 429)
            api_ip.hit(ip)

    @app.before_request
    def _csrf():
        """State-changing API calls must come from our own page: fetch() adds X-GB, which a
        cross-site form can't, and a browser-sent Origin must match the host."""
        if request.method in ("POST", "PUT", "DELETE"):
            if request.headers.get("X-GB") != "1":
                return error("Missing request header.", 403)
            origin = request.headers.get("Origin")
            if origin and origin.split("://", 1)[-1] != request.host:
                return error("Cross-site request refused.", 403)

    @app.after_request
    def _headers(resp: Response):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'")
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_required(fn):
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return error("Please log in.", 401)
            if u.must_change_password and fn.__name__ not in ("api_password", "api_me", "api_logout"):
                return error("Please choose a new password first.", 403)
            return fn(u, *a, **kw)
        wrapper.__name__ = fn.__name__
        return wrapper

    def admin_required(fn):
        def wrapper(u: auth.User, *a, **kw):
            if not u.is_admin:
                return error("Administrators only.", 403)
            return fn(u, *a, **kw)
        wrapper.__name__ = fn.__name__
        return login_required(wrapper)

    def body() -> dict:
        b = request.get_json(silent=True)
        return b if isinstance(b, dict) else {}

    def check_current_password(u: auth.User, password: str):
        """For password-confirmed actions: None if right, else an error response (rate-limited)."""
        key = str(u.id)
        if pw_checks.blocked(key):
            return error("Too many wrong passwords. Wait 15 minutes and try again.", 429)
        if not auth.authenticate(conn(), u.username, password):
            pw_checks.hit(key)
            return error("Wrong password.", 403)
        pw_checks.clear(key)
        return None

    # -------------------------------------------------------------- page
    @app.get("/")
    def index():
        resp = send_from_directory(APP_DIR, "index.html")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.get("/<name>")
    def static_file(name: str):
        if name not in STATIC:
            return error("Not found.", 404)
        resp = send_from_directory(APP_DIR, name)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # -------------------------------------------------------------- accounts
    @app.get("/api/me")
    def api_me():
        u = current_user()
        site = db.get_site(conn())
        if not u:
            return jsonify({"user": None, "signup": bool(db.get_setting(conn(), "invite_code")), "site": site})
        return jsonify({"user": u.public(), "site": site})

    @app.post("/api/login")
    def api_login():
        b = body()
        name, pw = auth.normalize_username(str(b.get("username", ""))[:64]), str(b.get("password", ""))[:1024]
        ip = client_ip()
        key = f"{ip}|{name}"
        if login_fail.blocked(key) or login_ip.blocked(ip):
            return error("Too many attempts. Wait 15 minutes and try again.", 429)
        u = auth.authenticate(conn(), name, pw) if name and pw else None
        if not u:
            login_fail.hit(key)
            login_ip.hit(ip)
            return error("Wrong username or password.", 401)
        login_fail.clear(key)
        if u.blocked:
            return error("This account has been blocked. Contact the site's administrator.", 403)
        if user_logins.blocked(str(u.id)):
            return error("Too many logins for this account. Try again later.", 429)
        user_logins.hit(str(u.id))
        token = auth.create_session(conn(), u.id)
        return set_session_cookie(jsonify({"user": u.public()}), token)

    @app.post("/api/signup")
    def api_signup():
        b = body()
        ip = client_ip()
        if signups.blocked(ip):
            return error("Too many sign-ups from your network. Try again later.", 429)
        if not auth.check_invite(conn(), str(b.get("invite", ""))):
            signups.hit(ip)
            return error("That invite code isn't valid. Ask the person who shared this site for the current code.", 403)
        try:
            u = auth.create_user(conn(), str(b.get("username", "")), str(b.get("password", "")))
        except auth.AuthError as exc:
            return error(str(exc))
        signups.hit(ip)
        app.logger.info("new account %s from %s", u.username, ip)
        token = auth.create_session(conn(), u.id)
        return set_session_cookie(jsonify({"user": u.public()}), token)

    @app.get("/api/username-available")
    def api_username_available():
        """Sign-up form check. Only while sign-ups are open, and rate-limited per IP to slow down
        anyone trying to list usernames."""
        if not db.get_setting(conn(), "invite_code"):
            return error("Sign-ups are closed.", 403)
        ip = client_ip()
        if name_checks.blocked(ip):
            return error("Too many checks; wait a few minutes.", 429)
        name_checks.hit(ip)
        try:
            name = auth.check_username(request.args.get("name", ""))
        except auth.AuthError as exc:
            return jsonify({"available": False, "valid": False, "message": str(exc)})
        taken = auth.get_user(conn(), username=name) is not None
        return jsonify({"available": not taken, "valid": True, "username": name,
                        "message": "That username is taken." if taken else f"{name} is available."})

    @app.post("/api/logout")
    def api_logout():
        auth.end_session(conn(), request.cookies.get(COOKIE))
        resp = jsonify({"ok": True})
        resp.delete_cookie(COOKIE, path=cookie_path())
        return resp

    @app.post("/api/password")
    @login_required
    def api_password(u: auth.User):
        b = body()
        bad = check_current_password(u, str(b.get("current", ""))[:1024])
        if bad:
            return error("Your current password is wrong.", 403) if bad[1] == 403 else bad
        try:
            auth.set_password(conn(), u.id, str(b.get("new", "")), keep_session=request.cookies.get(COOKIE))
        except auth.AuthError as exc:
            return error(str(exc))
        return jsonify({"ok": True})

    @app.post("/api/plan")
    @login_required
    def api_plan(u: auth.User):
        try:
            auth.set_plan(conn(), u.id, str(body().get("plan", "")))
        except auth.AuthError as exc:
            return error(str(exc))
        return jsonify({"ok": True})

    @app.post("/api/delete-data")
    @login_required
    def api_delete_data(u: auth.User):
        bad = check_current_password(u, str(body().get("password", ""))[:1024])
        if bad:
            return bad
        n = Store(conn(), u.id).delete_all()
        return jsonify({"ok": True, "deleted": n})

    @app.post("/api/delete-account")
    @login_required
    def api_delete_account(u: auth.User):
        bad = check_current_password(u, str(body().get("password", ""))[:1024])
        if bad:
            return bad
        auth.delete_user(conn(), u.id)
        resp = jsonify({"ok": True})
        resp.delete_cookie(COOKIE, path=cookie_path())
        return resp

    # -------------------------------------------------------------- data
    building: dict[int, dict] = {}  # user id -> how far their dashboard build has got, for the loading screen

    @app.get("/api/data")
    @login_required
    def api_data(u: auth.User):
        try:
            blob = dashboards.cached(conn(), u, rates)
            if blob is None:  # rebuild: one at a time keeps memory use predictable; never wait forever
                building[u.id] = {"pct": 0, "step": "Waiting for another dashboard build to finish", "started": time.time()}
                try:
                    if not build_lock.acquire(timeout=60):
                        return error("The server is busy building dashboards. Try again in a minute.", 503)
                    try:
                        def progress(f, label):
                            building[u.id] = {**building[u.id], "pct": round(min(1.0, f) * 100), "step": label}
                        progress(0, "Starting")
                        blob = dashboards.get(conn(), u, rates, progress=progress)
                    finally:
                        build_lock.release()
                finally:
                    building.pop(u.id, None)
        except dashboards.NotEnoughData as exc:
            return jsonify({"empty": True, "message": str(exc)})
        size = str(int.from_bytes(blob[-4:], "little"))  # gzip stores the uncompressed length at its end
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            return Response(blob, mimetype="application/json",
                            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding", "X-GB-Size": size})
        import gzip
        return Response(gzip.decompress(blob), mimetype="application/json", headers={"X-GB-Size": size})

    @app.get("/api/data/progress")
    @login_required
    def api_data_progress(u: auth.User):
        """How far the user's dashboard build has got (polled by the loading screen while /api/data runs)."""
        b = building.get(u.id)
        if not b:
            return jsonify({"building": False})
        return jsonify({"building": True, "pct": b["pct"], "step": b["step"], "elapsed": round(time.time() - b["started"], 1)})

    # -------------------------------------------------------------- automatic download from Alectra
    @app.get("/api/alectra")
    @login_required
    def api_alectra(u: auth.User):
        try:
            f = fernet()
        except autodownload.SetupError:
            return jsonify({"available": False})
        status = autodownload.link_status(conn(), f, u.id, reveal=True)  # the user's own details, to pre-fill
        return jsonify({"available": True, **status})

    @app.post("/api/alectra")
    @login_required
    def api_alectra_save(u: auth.User):
        b = body()
        if b.get("consent") is not True:
            return error("Please confirm that you allow this site to download your usage from Alectra.")
        if alectra_saves.blocked(str(u.id)):
            return error("Too many changes; try again in an hour.", 429)
        try:
            d = autodownload.clean_details(str(b.get("account_name", "")), str(b.get("account_number", "")),
                                           str(b.get("phone", "")))
            autodownload.save_link(conn(), fernet(), u.id, d, set_by="user")
        except autodownload.SetupError as exc:
            return error(str(exc))
        alectra_saves.hit(str(u.id))
        app.logger.info("automatic download set up by %s", u.username)
        return jsonify({"ok": True, **autodownload.link_status(conn(), fernet(), u.id)})

    @app.post("/api/alectra/enabled")
    @login_required
    def api_alectra_enabled(u: auth.User):
        autodownload.set_enabled(conn(), u.id, bool(body().get("enabled")))
        return jsonify({"ok": True})

    @app.post("/api/alectra/run")
    @login_required
    def api_alectra_run(u: auth.User):
        try:
            autodownload.request_now(conn(), u.id)
        except autodownload.SetupError as exc:
            return error(str(exc), 409)
        return jsonify({"ok": True})

    @app.post("/api/alectra/delete")
    @login_required
    def api_alectra_delete(u: auth.User):
        autodownload.delete_link(conn(), u.id)
        return jsonify({"ok": True})

    @app.get("/api/imports")
    @login_required
    def api_imports(u: auth.User):
        st = Store(conn(), u.id)
        span = st.span()
        return jsonify({"imports": st.imports(), "count": st.count(),
                        "first": span[0].isoformat() if span else None, "last": span[1].isoformat() if span else None})

    @app.post("/api/upload")
    @login_required
    def api_upload(u: auth.User):
        files = request.files.getlist("files")
        if not files:
            return error("Choose one or more Green Button XML files.")
        if len(files) > MAX_FILES:
            return error(f"Upload at most {MAX_FILES} files at a time.")
        if not upload_slots.acquire(timeout=30):
            return error("The server is busy reading other uploads. Try again in a minute.", 503)
        try:
            return _upload(u, files)
        finally:
            upload_slots.release()

    def _upload(u: auth.User, files):
        results, total = [], 0
        st = Store(conn(), u.id)
        n_readings, n_bills = st.count(), len(st.bills())
        for f in files:
            name = Path(f.filename or "file.xml").name[:255]
            uploads.hit(str(u.id))
            if uploads.blocked(str(u.id)):
                results.append({"file": name, "error": "Upload limit reached; try again in an hour."})
                continue
            data = f.read(MAX_FILE_MB * 1024 * 1024 + 1)
            if len(data) > MAX_FILE_MB * 1024 * 1024:
                results.append({"file": name, "error": f"Larger than {MAX_FILE_MB} MB."})
                continue
            try:
                readings, bills = parse_upload(data)
            except parser.ParseError as exc:
                results.append({"file": name, "error": str(exc)})
                continue
            except Exception:  # noqa: BLE001 - never show a traceback to the user
                app.logger.exception("parse failed for %s (user %s)", name, u.username)
                results.append({"file": name, "error": "This file couldn't be read as Green Button data."})
                continue
            usable = [r for r in readings if r.direction in ("delivered", "received", "net")]
            if not usable and not bills:
                results.append({"file": name, "error": "No electricity readings or bills found in this file."})
                continue
            if n_readings + len(usable) > MAX_READINGS_PER_USER or n_bills + len(bills) > MAX_BILLS_PER_USER:
                results.append({"file": name, "error": "Your account has reached its storage limit. "
                                "Delete old data on the Account page, or ask the administrator."})
                continue
            n_readings += len(usable)
            n_bills += len(bills)
            res = {"file": name, "readings": 0, "bills": 0}
            if usable:
                res["readings"] = st.add(usable, name, kind="upload", sha256=hashlib.sha256(data).hexdigest())
                starts = [r.start for r in usable]
                res.update(first=parser.to_local(min(starts)).strftime("%Y-%m-%d"),
                           last=parser.to_local(max(starts)).strftime("%Y-%m-%d"))
            if bills:
                res["bills"] = st.add_bills(bills, name, kind="upload")
                res.setdefault("first", parser.to_local(parser.datetime.fromtimestamp(min(b["start"] for b in bills), parser.timezone.utc)).strftime("%Y-%m-%d"))
                res.setdefault("last", parser.to_local(parser.datetime.fromtimestamp(max(b["end"] for b in bills), parser.timezone.utc)).strftime("%Y-%m-%d"))
            total += res["readings"] + res["bills"]
            results.append(res)
        return jsonify({"results": results, "imported": total}), (200 if total or not results else 400)

    # -------------------------------------------------------------- admin
    def _local_date(ts: int | None) -> str | None:
        return parser.to_local(parser.datetime.fromtimestamp(ts, parser.timezone.utc)).strftime("%Y-%m-%d") \
            if ts is not None else None

    def _stamp(t) -> str | None:
        return db.as_dt(t).strftime("%Y-%m-%d %H:%M") if t else None

    @app.get("/api/admin")
    @admin_required
    def api_admin(u: auth.User):
        c = conn()
        try:
            f = fernet()
        except autodownload.SetupError:
            f = None
        users = []
        for r in auth.list_users(c):
            link = autodownload.link_status(c, f, r["id"]) if f else {"configured": False}
            link.pop("prefill", None)
            users.append({
                "id": r["id"], "username": r["username"], "is_admin": r["is_admin"], "blocked": r["blocked"],
                "must_change_password": r["must_change_password"], "current_plan": r["current_plan"],
                "created_at": _stamp(r["created_at"]), "last_login_at": _stamp(r["last_login_at"]),
                "hours": r["hours"], "data_from": _local_date(r["first_reading"]),
                "data_to": _local_date(r["last_reading"]), "bills": r["bills"], "auto": link,
                "is_you": r["id"] == u.id})
        return jsonify({"users": users, "invite_code": db.get_setting(c, "invite_code"), "alectra": f is not None,
                        "site": db.get_site(c), "site_default": db.DEFAULT_SITE})

    @app.post("/api/admin/site")
    @admin_required
    def api_admin_site(u: auth.User):
        b = body()
        try:
            site = db.set_site(conn(), str(b.get("title", ""))[:200], str(b.get("subtitle", ""))[:200])
        except ValueError as exc:
            return error(str(exc))
        app.logger.info("site title changed by %s", u.username)
        return jsonify({"ok": True, "site": site})

    @app.post("/api/admin/invite")
    @admin_required
    def api_admin_invite(u: auth.User):
        b, c = body(), conn()
        action = b.get("action")
        if action == "off":
            with c.cursor() as cur:
                cur.execute("DELETE FROM settings WHERE name='invite_code'")
        elif action in ("new", "set"):
            code = auth.new_invite_code() if action == "new" else str(b.get("code", "")).strip()
            if not (6 <= len(code) <= 64) or any(ch.isspace() for ch in code):
                return error("Use an invite code of 6–64 characters, without spaces.")
            db.set_setting(c, "invite_code", code)
        else:
            return error("Unknown action.")
        app.logger.info("invite code %s by %s", "closed" if action == "off" else "changed", u.username)
        return jsonify({"ok": True, "invite_code": db.get_setting(c, "invite_code")})

    @app.post("/api/admin/users/<int:uid>")
    @admin_required
    def api_admin_user(u: auth.User, uid: int):
        b, c = body(), conn()
        target = auth.get_user(c, user_id=uid)
        if not target:
            return error("No such user.", 404)
        action = str(b.get("action", ""))
        if target.id == u.id and action in ("block", "remove-admin", "delete"):
            return error("You can't do that to your own account here.")
        out: dict = {"ok": True}
        try:
            if action == "reset-password":
                out["password"] = auth.generate_password()
                auth.set_password(c, uid, out["password"], must_change=True)
            elif action in ("block", "unblock"):
                auth.set_blocked(c, uid, action == "block")
            elif action in ("make-admin", "remove-admin"):
                auth.set_admin(c, uid, action == "make-admin")
            elif action == "rename":
                out["username"] = auth.rename_user(c, uid, str(b.get("username", "")))
            elif action == "plan":
                auth.set_plan(c, uid, str(b.get("plan", "")))
            elif action == "alectra-set":
                d = autodownload.clean_details(str(b.get("account_name", "")), str(b.get("account_number", "")),
                                               str(b.get("phone", "")))
                autodownload.save_link(c, fernet(), uid, d, set_by="admin")
            elif action in ("alectra-pause", "alectra-resume"):
                autodownload.set_enabled(c, uid, action == "alectra-resume")
            elif action == "alectra-run":
                autodownload.request_now(c, uid)
            elif action == "alectra-clear":
                autodownload.delete_link(c, uid)
            elif action == "delete-data":
                out["deleted"] = Store(c, uid).delete_all()
            elif action == "delete":
                if str(b.get("confirm", "")) != target.username:
                    return error("Type the username to confirm.")
                auth.delete_user(c, uid)
            else:
                return error("Unknown action.")
        except (auth.AuthError, autodownload.SetupError) as exc:
            return error(str(exc))
        app.logger.info("admin %s: %s on %s", u.username, action, target.username)
        return jsonify(out)

    return app


def parse_upload(data: bytes) -> tuple[list, list]:
    """Parse an uploaded Green Button XML file. DTDs are refused (no entity expansion tricks)."""
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"<"):
        raise parser.ParseError("This isn't an XML file. Download the Green Button file in XML format.")
    try:  # the parser refuses DTDs and out-of-range numbers
        return parser.parse_green_button(data)
    except parser.ParseError:
        raise
    except Exception as exc:  # ElementTree errors
        raise parser.ParseError(f"Not valid Green Button XML ({exc.__class__.__name__}).") from exc


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8740, threads: int = 6) -> None:
    import logging

    from waitress import serve as wserve
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(cfg)
    print(f"Home Energy web app on http://{host}:{port}/")
    # Proxy headers (X-Real-IP, X-Forwarded-Proto/Prefix) are read by the app, and only from 127.0.0.1.
    # Limits so slow or abandoned connections can't pile up (nginx in front buffers and times out too).
    wserve(app, host=host, port=port, threads=threads,
           max_request_body_size=app.config["MAX_CONTENT_LENGTH"], max_request_header_size=64 * 1024,
           connection_limit=200, channel_timeout=60, cleanup_interval=15, asyncore_use_poll=True,
           ident="home-energy")
