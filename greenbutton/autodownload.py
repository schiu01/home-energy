"""Automatic downloads from Alectra's Green Button portal, for any account that has it set up.

Each person's portal details (account name, account number, phone) are stored
encrypted (Fernet) in alectra_links; the key is a file on the server
(data/secret.key by default, created by `gb db init`), so a database dump alone
doesn't reveal them.

Runs:
  gb download --all      daily: everyone with automatic download on (plus the owner's config.toml details)
  gb download --queued   every few minutes: only accounts that pressed "Download now"
Each run fetches from a few days before the latest stored reading (or the last ~2 years
the first time) and merges the new readings into that person's history.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from . import auth, dashboards, download, parser
from .store import Store

OVERLAP_DAYS = 3
INITIAL_DAYS = 790          # first download: as far back as the portal allows (~2 years)
MAX_FAILS = 5               # consecutive failed daily runs before automatic download pauses itself
PAUSE_BETWEEN_USERS = 15    # seconds; be gentle with the portal
QUEUE_COOLDOWN_MIN = 10     # "Download now" at most this often


class SetupError(ValueError):
    """A message that can be shown to the user."""


# ------------------------------------------------------------------ encryption key

def key_path(cfg: dict, root: Path) -> Path:
    p = Path((cfg.get("web") or {}).get("secret_key_file") or root / "data" / "secret.key").expanduser()
    return p if p.is_absolute() else root / p


def ensure_key(path: Path) -> bool:
    """Create the key file if missing (owner-only permissions). Returns True if created."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(Fernet.generate_key())
    return True


def load_fernet(path: Path) -> Fernet:
    try:
        return Fernet(path.read_bytes().strip())
    except FileNotFoundError:
        raise SetupError("Automatic download isn't set up on this server yet (no encryption key). "
                         "The administrator needs to run `gb db init`.") from None


# ------------------------------------------------------------------ details

def clean_details(name: str, number: str, phone: str) -> dict:
    name = " ".join((name or "").split())
    number = download._digits(number or "")
    phone = download._digits(phone or "")
    if len(phone) == 11 and phone.startswith("1"):
        phone = phone[1:]
    if not name or len(name) > 100:
        raise SetupError("Enter the account name exactly as it appears on your Alectra bill.")
    if len(number) != 10:
        raise SetupError("The Alectra account number has 10 digits (it's on your bill).")
    if len(phone) != 10:
        raise SetupError("Enter the 10-digit phone number on your Alectra account.")
    return {"account_name": name, "account_number": number, "phone": phone}


def _mask(digits: str, keep: int = 4) -> str:
    return "•" * max(0, len(digits) - keep) + digits[-keep:]


def save_link(conn, fernet: Fernet, user_id: int, details: dict, *, set_by: str) -> None:
    blob = fernet.encrypt(json.dumps(details).encode())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO alectra_links(user_id, details, enabled, set_by, consent_at, requested_at, fail_count, "
                    "last_status, last_message) VALUES (%s,%s,1,%s,NOW(),NOW(),0,NULL,NULL) AS new "
                    "ON DUPLICATE KEY UPDATE details=new.details, enabled=1, set_by=new.set_by, consent_at=NOW(), "
                    "requested_at=NOW(), fail_count=0, last_status=NULL, last_message=NULL",
                    (user_id, blob, set_by))


def delete_link(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM alectra_links WHERE user_id=%s", (user_id,))


def set_enabled(conn, user_id: int, enabled: bool) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE alectra_links SET enabled=%s, fail_count=0 WHERE user_id=%s", (int(enabled), user_id))


def request_now(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT requested_at, last_status, last_run_at FROM alectra_links WHERE user_id=%s", (user_id,))
        row = cur.fetchone()
        if not row:
            raise SetupError("Set up automatic download first.")
        requested, status, last_run = row
        if requested or status == "running":
            raise SetupError("A download is already waiting or running.")
        if last_run and last_run > datetime.now() - timedelta(minutes=QUEUE_COOLDOWN_MIN):
            raise SetupError(f"The last download was less than {QUEUE_COOLDOWN_MIN} minutes ago. Try again shortly.")
        cur.execute("UPDATE alectra_links SET requested_at=NOW() WHERE user_id=%s", (user_id,))


def link_status(conn, fernet: Fernet | None, user_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT details, enabled, set_by, requested_at, last_run_at, last_success_at, last_status, "
                    "last_message, fail_count FROM alectra_links WHERE user_id=%s", (user_id,))
        row = cur.fetchone()
    if not row:
        return {"configured": False}
    details, enabled, set_by, req, run, ok, status, msg, fails = row
    out = {"configured": True, "enabled": bool(enabled), "set_by": set_by,
           "requested_at": _fmt(req), "last_run_at": _fmt(run), "last_success_at": _fmt(ok),
           "last_status": status, "last_message": msg, "fail_count": fails}
    try:
        d = json.loads(fernet.decrypt(details)) if fernet else None
    except InvalidToken:
        d = None
    if d:
        out.update(account_name=d["account_name"], account_number=_mask(d["account_number"]), phone=_mask(d["phone"]))
    else:
        out["unreadable"] = True
    return out


def _fmt(t: datetime | None) -> str | None:
    return t.strftime("%Y-%m-%d %H:%M") if t else None


# ------------------------------------------------------------------ running downloads

def _start_date(store: Store) -> date:
    span = store.span()
    if span:
        return parser.to_local(span[1]).date() - timedelta(days=OVERLAP_DAYS)
    return date.today() - timedelta(days=INITIAL_DAYS)


def download_into(conn, user: auth.User, identity: tuple[str, str, str] | None, *, cfg: dict, data_dir: Path,
                  keep_files: bool, log=print) -> int:
    """Fetch new data from the portal for one account and merge it into their history."""
    store = Store(conn, user.id)
    start = _start_date(store)
    tag = f"u{user.id}"
    out_dir = data_dir / "downloads" / ("" if keep_files else tag)
    profile = data_dir / "browser-gbportal" / ("" if identity is None else tag)
    for d in (out_dir, data_dir / "debug" / tag):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    total = 0
    try:
        files = download.gbportal_download(profile, out_dir, cfg.get("gbportal", {}), start=start, end=date.today(),
                                           debug_dir=data_dir / "debug" / tag, identity=identity, log=log)
        for f in files or []:
            readings = parser.parse_file(f)
            total += store.add(readings, f.name, kind="download")
    finally:
        if not keep_files:  # the readings are in MySQL; don't keep other people's raw files around
            shutil.rmtree(out_dir, ignore_errors=True)
    return total


def _record(conn, user_id: int, ok: bool, message: str, *, auto_pause: bool) -> None:
    with conn.cursor() as cur:
        if ok:
            cur.execute("UPDATE alectra_links SET last_status='ok', last_message=%s, last_run_at=NOW(), "
                        "last_success_at=NOW(), fail_count=0, requested_at=NULL WHERE user_id=%s", (message[:500], user_id))
        else:
            cur.execute("UPDATE alectra_links SET last_status='error', last_message=%s, last_run_at=NOW(), "
                        "fail_count=fail_count+1, requested_at=NULL WHERE user_id=%s", (message[:500], user_id))
            if auto_pause:
                cur.execute("UPDATE alectra_links SET enabled=0, last_message=CONCAT(last_message, %s) "
                            "WHERE user_id=%s AND fail_count >= %s",
                            (f" Paused after {MAX_FAILS} failed attempts in a row; check the details and turn it back on.",
                             user_id, MAX_FAILS))


def _friendly(exc: Exception) -> str:
    msg = str(exc)
    if "rejected the sign-in" in msg:
        return "Alectra didn't accept these details. Check the account name, number and phone against your bill. " + \
               msg.split(":", 1)[-1].strip()[:200]
    if isinstance(exc, download.DownloadError):
        return msg[:400]
    return f"The download didn't complete ({exc.__class__.__name__}). It will be retried."


def run(conn, cfg: dict, *, root: Path, data_dir: Path, mode: str, owner: auth.User | None, rebuild=None,
        log=print) -> int:
    """mode 'all' (daily) or 'queued' (Download now). Returns the number of accounts that failed."""
    lock_path = data_dir / "autodownload.lock"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("Another download run is in progress; skipping.")
        return 0
    try:
        fernet = load_fernet(key_path(cfg, root)) if key_path(cfg, root).exists() else None
        with conn.cursor() as cur:  # a previous run that died midway (we hold the lock, so none is running now)
            cur.execute("UPDATE alectra_links SET last_status='error', last_message='The last download was interrupted.' "
                        "WHERE last_status='running'")
        with conn.cursor() as cur:
            where = "enabled=1" if mode == "all" else "requested_at IS NOT NULL"
            cur.execute(f"SELECT user_id, details FROM alectra_links WHERE {where} ORDER BY user_id")
            links = cur.fetchall()
        jobs: list[tuple[auth.User, tuple | None]] = []
        if mode == "all" and owner and owner.id not in {uid for uid, _ in links}:
            name, number, phone = download._gb_identity(cfg.get("gbportal", {}))
            if name and number and phone:
                jobs.append((owner, None))  # owner: details from config.toml, as before
        if links and fernet is None:
            log("No encryption key file; can't read saved Alectra details. Run `gb db init`.")
            links = []
        for uid, blob in links:
            u = auth.get_user(conn, user_id=uid)
            try:
                d = json.loads(fernet.decrypt(blob))
            except InvalidToken:
                _record(conn, uid, False, "Saved details can't be decrypted (the server key changed). Enter them again.",
                        auto_pause=True)
                continue
            jobs.append((u, (d["account_name"], d["account_number"], d["phone"])))

        failures = 0
        for i, (u, identity) in enumerate(jobs):
            if i:
                time.sleep(PAUSE_BETWEEN_USERS)
            log(f"== {u.username}")
            if identity is not None:
                with conn.cursor() as cur:
                    cur.execute("UPDATE alectra_links SET last_status='running' WHERE user_id=%s", (u.id,))
            try:
                n = download_into(conn, u, identity, cfg=cfg, data_dir=data_dir, keep_files=identity is None, log=log)
                msg = f"Downloaded {n:,} readings." if n else "No new readings."
                log(f"   {msg}")
                if identity is not None:
                    _record(conn, u.id, True, msg, auto_pause=False)
                if rebuild and n:
                    rebuild(u)
            except Exception as exc:  # noqa: BLE001 - one person's failure mustn't stop the others
                failures += 1
                log(f"   failed: {exc}")
                if identity is not None:
                    _record(conn, u.id, False, _friendly(exc), auto_pause=mode == "all")
        if not jobs:
            log("Nothing to download." if mode == "all" else "No downloads waiting.")
        return failures
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def rebuild_dashboard(conn, cfg_rates):
    def _r(u: auth.User):
        try:
            dashboards.get(conn, auth.get_user(conn, user_id=u.id), cfg_rates, force=True)
        except dashboards.NotEnoughData:
            pass
    return _r
