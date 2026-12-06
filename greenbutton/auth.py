"""User accounts and login sessions.

Passwords are hashed with scrypt (stdlib). Session cookies hold a random token;
only its SHA-256 is stored, so a database leak doesn't hand out live sessions.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import as_dt

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
SESSION_DAYS = 30
MAX_SESSIONS = 20   # per user; logging in again ends the oldest
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
MIN_PASSWORD = 8
PASSWORD_RULE = f"at least {MIN_PASSWORD} characters, including a number and a symbol"
PLANS = ("tou", "ulo", "tiered")


class AuthError(ValueError):
    """A message that can be shown to the user."""


@dataclass
class User:
    id: int
    username: str
    is_admin: bool
    must_change_password: bool
    current_plan: str
    data_version: int
    blocked: bool = False

    def public(self) -> dict:
        return {"username": self.username, "is_admin": self.is_admin,
                "must_change_password": self.must_change_password, "current_plan": self.current_plan}


# ------------------------------------------------------------------ passwords

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, want = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                            maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


_DUMMY_HASH = None


def _dummy_verify(password: str) -> None:
    """Spend the same time as a real check, so unknown usernames can't be detected by timing."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_hex(8))
    verify_password(password, _DUMMY_HASH)


def normalize_username(name: str) -> str:
    return (name or "").strip().lower()


def check_username(name: str) -> str:
    name = normalize_username(name)
    if not USERNAME_RE.match(name):
        raise AuthError("Usernames are 3–32 characters: letters, numbers, dot, dash or underscore, "
                        "starting with a letter or number.")
    return name


def check_password(password: str, username: str = "") -> None:
    password = password or ""
    if len(password) < MIN_PASSWORD or not re.search(r"\d", password) or not re.search(r"[^A-Za-z0-9\s]", password):
        raise AuthError(f"Use a password of {PASSWORD_RULE} (e.g. ! ? # $ % -).")
    if len(password) > 256:
        raise AuthError("That password is too long (256 characters at most).")
    if username and password.lower() == username.lower():
        raise AuthError("Your password can't be the same as your username.")


def generate_password() -> str:
    """Temporary password that meets the rules: letters, a digit and a symbol."""
    words = [secrets.token_urlsafe(4) for _ in range(3)]
    return "-".join(words) + str(secrets.randbelow(90) + 10)


# ------------------------------------------------------------------ users

_USER_COLS = "id, username, is_admin, must_change_password, current_plan, data_version, blocked"


def _user(row) -> User | None:
    if not row:
        return None
    return User(row[0], row[1], bool(row[2]), bool(row[3]), row[4], row[5], bool(row[6]))


def get_user(conn, *, user_id: int | None = None, username: str | None = None) -> User | None:
    with conn.cursor() as cur:
        if user_id is not None:
            cur.execute(f"SELECT {_USER_COLS} FROM users WHERE id=%s", (user_id,))
        else:
            cur.execute(f"SELECT {_USER_COLS} FROM users WHERE username=%s", (normalize_username(username),))
        return _user(cur.fetchone())


def list_users(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT u.id, u.username, u.is_admin, u.created_at, u.last_login_at, "
                    "(SELECT COUNT(*) FROM readings r WHERE r.user_id=u.id AND r.direction='delivered'), "
                    "(SELECT MAX(start_utc) FROM readings r WHERE r.user_id=u.id), "
                    "(SELECT MIN(start_utc) FROM readings r WHERE r.user_id=u.id), "
                    "(SELECT COUNT(*) FROM bills b WHERE b.user_id=u.id), "
                    "u.blocked, u.must_change_password, u.current_plan FROM users u ORDER BY u.id")
        return [{"id": i, "username": n, "is_admin": bool(a), "created_at": c, "last_login_at": l,
                 "hours": h, "last_reading": t, "first_reading": f, "bills": nb, "blocked": bool(bl),
                 "must_change_password": bool(mc), "current_plan": pl}
                for i, n, a, c, l, h, t, f, nb, bl, mc, pl in cur.fetchall()]


def create_user(conn, username: str, password: str, *, is_admin: bool = False,
                must_change_password: bool = False) -> User:
    username = check_username(username)
    check_password(password, username)
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
        if cur.fetchone():
            raise AuthError("That username is taken.")
        cur.execute("INSERT INTO users(username, password_hash, is_admin, must_change_password) VALUES (%s,%s,%s,%s)",
                    (username, hash_password(password), int(is_admin), int(must_change_password)))
        uid = cur.lastrowid
    return get_user(conn, user_id=uid)


def authenticate(conn, username: str, password: str) -> User | None:
    if len(password or "") > 1024 or len(username or "") > 64:
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT id, password_hash FROM users WHERE username=%s", (normalize_username(username),))
        row = cur.fetchone()
    if not row:
        _dummy_verify(password or "")
        return None
    if not verify_password(password or "", row[1]):
        return None
    u = get_user(conn, user_id=row[0])
    if u.blocked:  # right password, but the account is blocked: the caller says so
        return u
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET last_login_at=NOW() WHERE id=%s", (row[0],))
    return get_user(conn, user_id=row[0])


def set_password(conn, user_id: int, password: str, *, must_change: bool = False, keep_session: str | None = None) -> None:
    """Change a password and end the user's other sessions."""
    u = get_user(conn, user_id=user_id)
    check_password(password, u.username if u else "")
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET password_hash=%s, must_change_password=%s WHERE id=%s",
                    (hash_password(password), int(must_change), user_id))
        if keep_session:
            cur.execute("DELETE FROM sessions WHERE user_id=%s AND token_hash<>%s", (user_id, _token_hash(keep_session)))
        else:
            cur.execute("DELETE FROM sessions WHERE user_id=%s", (user_id,))


def set_plan(conn, user_id: int, plan: str) -> None:
    if plan not in PLANS:
        raise AuthError("Unknown plan.")
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET current_plan=%s WHERE id=%s", (plan, user_id))


def set_admin(conn, user_id: int, is_admin: bool) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET is_admin=%s WHERE id=%s", (int(is_admin), user_id))


def set_blocked(conn, user_id: int, blocked: bool) -> None:
    """A blocked account can't log in (its sessions end now) and isn't downloaded for. Its data stays."""
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET blocked=%s WHERE id=%s", (int(blocked), user_id))
        if blocked:
            cur.execute("DELETE FROM sessions WHERE user_id=%s", (user_id,))


def rename_user(conn, user_id: int, new_name: str) -> str:
    name = check_username(new_name)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE username=%s", (name,))
        row = cur.fetchone()
        if row and row[0] != user_id:
            raise AuthError("That username is taken.")
        cur.execute("UPDATE users SET username=%s WHERE id=%s", (name, user_id))
    return name


def delete_user(conn, user_id: int) -> None:
    with conn.cursor() as cur:  # readings, imports, sessions and reports go with it (ON DELETE CASCADE)
        cur.execute("DELETE FROM users WHERE id=%s", (user_id,))


def owner(conn, configured: str | None = None) -> User | None:
    """The account that `gb download` and other CLI commands use: [web] owner, else the only admin."""
    if configured:
        return get_user(conn, username=configured)
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_USER_COLS} FROM users WHERE is_admin=1 AND blocked=0 ORDER BY id")
        rows = cur.fetchall()
    return _user(rows[0]) if len(rows) == 1 else None


# ------------------------------------------------------------------ sessions

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (%s,%s,%s)",
                    (_token_hash(token), user_id, datetime.now() + timedelta(days=SESSION_DAYS)))
        cur.execute("DELETE FROM sessions WHERE expires_at < NOW()")
        cur.execute("SELECT token_hash FROM sessions WHERE user_id=%s ORDER BY created_at DESC, last_seen_at DESC",
                    (user_id,))
        old = [r[0] for r in cur.fetchall()[MAX_SESSIONS:]]
        for th in old:
            cur.execute("DELETE FROM sessions WHERE token_hash=%s", (th,))
    return token


def session_user(conn, token: str | None) -> User | None:
    if not token or len(token) > 100:
        return None
    th = _token_hash(token)
    with conn.cursor() as cur:
        cur.execute("SELECT user_id, last_seen_at FROM sessions WHERE token_hash=%s AND expires_at > NOW()", (th,))
        row = cur.fetchone()
        if not row:
            return None
        if as_dt(row[1]) < datetime.now() - timedelta(hours=1):  # sliding expiry, refreshed at most hourly
            cur.execute("UPDATE sessions SET last_seen_at=NOW(), expires_at=%s WHERE token_hash=%s",
                        (datetime.now() + timedelta(days=SESSION_DAYS), th))
    u = get_user(conn, user_id=row[0])
    return None if u is None or u.blocked else u


def end_session(conn, token: str | None) -> None:
    if token:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE token_hash=%s", (_token_hash(token),))


# ------------------------------------------------------------------ invite code

def check_invite(conn, code: str) -> bool:
    from .db import get_setting
    want = get_setting(conn, "invite_code")
    return bool(want) and hmac.compare_digest((code or "").strip().encode(), want.encode())


def new_invite_code() -> str:
    return secrets.token_urlsafe(9)
