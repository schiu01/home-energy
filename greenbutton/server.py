"""Multi-user web app: accounts, Green Button XML uploads and per-user dashboards.

Run with `gb serve` (waitress, 127.0.0.1:8740) behind nginx, which forwards
/energy/ here. The page itself (index.html, app.js, app.css) is public; every
/api/ call except login and sign-up needs a session cookie.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import defaultdict, deque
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
TRUSTED_PROXIES = {"127.0.0.1", "::1"}


class RateLimiter:
    """In-memory sliding window: at most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.events: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.events[key]
            while q and q[0] < now - self.window:
                q.popleft()
            return len(q) >= self.limit

    def hit(self, key: str) -> None:
        with self.lock:
            self.events[key].append(time.monotonic())

    def clear(self, key: str) -> None:
        with self.lock:
            self.events.pop(key, None)


def create_app(cfg: dict) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = (MAX_FILE_MB * MAX_FILES + 1) * 1024 * 1024
    rates = RateBook.from_config(cfg.get("prices"))
    web = cfg.get("web") or {}
    build_lock = threading.Lock()
    login_fail = RateLimiter(int(web.get("login_attempts", 8)), 15 * 60)   # per IP+username
    login_ip = RateLimiter(40, 15 * 60)                                     # per IP, any username
    signups = RateLimiter(5, 60 * 60)                                       # per IP
    uploads = RateLimiter(60, 60 * 60)                                      # files per user
    alectra_saves = RateLimiter(6, 60 * 60)                                 # detail changes per user
    name_checks = RateLimiter(60, 10 * 60)                                  # username checks per IP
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

    def body() -> dict:
        return request.get_json(silent=True) or {}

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
        if not u:
            return jsonify({"user": None, "signup": bool(db.get_setting(conn(), "invite_code"))})
        return jsonify({"user": u.public()})

    @app.post("/api/login")
    def api_login():
        b = body()
        name, pw = auth.normalize_username(str(b.get("username", ""))), str(b.get("password", ""))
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
        if not auth.authenticate(conn(), u.username, str(b.get("current", ""))):
            return error("Your current password is wrong.", 403)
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
        if not auth.authenticate(conn(), u.username, str(body().get("password", ""))):
            return error("Wrong password.", 403)
        n = Store(conn(), u.id).delete_all()
        return jsonify({"ok": True, "deleted": n})

    @app.post("/api/delete-account")
    @login_required
    def api_delete_account(u: auth.User):
        if not auth.authenticate(conn(), u.username, str(body().get("password", ""))):
            return error("Wrong password.", 403)
        auth.delete_user(conn(), u.id)
        resp = jsonify({"ok": True})
        resp.delete_cookie(COOKIE, path=cookie_path())
        return resp

    # -------------------------------------------------------------- data
    @app.get("/api/data")
    @login_required
    def api_data(u: auth.User):
        try:
            with build_lock:  # one rebuild at a time keeps memory use predictable
                blob = dashboards.get(conn(), u, rates)
        except dashboards.NotEnoughData as exc:
            return jsonify({"empty": True, "message": str(exc)})
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            return Response(blob, mimetype="application/json", headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        import gzip
        return Response(gzip.decompress(blob), mimetype="application/json")

    # -------------------------------------------------------------- automatic download from Alectra
    @app.get("/api/alectra")
    @login_required
    def api_alectra(u: auth.User):
        try:
            f = fernet()
        except autodownload.SetupError:
            return jsonify({"available": False})
        return jsonify({"available": True, **autodownload.link_status(conn(), f, u.id)})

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
        results, total = [], 0
        st = Store(conn(), u.id)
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
                readings = parse_upload(data)
            except parser.ParseError as exc:
                results.append({"file": name, "error": str(exc)})
                continue
            except Exception:  # noqa: BLE001 - never show a traceback to the user
                app.logger.exception("parse failed for %s (user %s)", name, u.username)
                results.append({"file": name, "error": "This file couldn't be read as Green Button data."})
                continue
            usable = [r for r in readings if r.direction in ("delivered", "received", "net")]
            if not usable:
                results.append({"file": name, "error": "No electricity interval readings found in this file."})
                continue
            n = st.add(usable, name, kind="upload", sha256=hashlib.sha256(data).hexdigest())
            total += n
            starts = [r.start for r in usable]
            results.append({"file": name, "readings": n,
                            "first": parser.to_local(min(starts)).strftime("%Y-%m-%d"),
                            "last": parser.to_local(max(starts)).strftime("%Y-%m-%d")})
        return jsonify({"results": results, "imported": total}), (200 if total or not results else 400)

    return app


def parse_upload(data: bytes) -> list:
    """Parse an uploaded Green Button XML file. DTDs are refused (no entity expansion tricks)."""
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"<"):
        raise parser.ParseError("This isn't an XML file. Download the Green Button file in XML format.")
    if b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        raise parser.ParseError("XML files with a DOCTYPE aren't accepted.")
    try:
        return parser.parse_espi_xml(data)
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
    wserve(app, host=host, port=port, threads=threads,
           max_request_body_size=app.config["MAX_CONTENT_LENGTH"], ident="home-energy")
