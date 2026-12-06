"""Automatic downloads from Alectra's Green Button portal, for any account that has it set up.

Each person's portal details (account name, account number, phone), the owner's included,
are stored encrypted (Fernet) in alectra_links; the key is a file on the server
(data/secret.key by default, created by `gb db init`), so a database dump alone
doesn't reveal them. They are never kept in config.toml: details found there from older
versions are moved into the database (`gb db move-alectra`).

Runs:
  gb download --all      daily: everyone with automatic download on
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

from . import auth, dashboards, db, download, parser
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


def save_link(conn, fernet: Fernet, user_id: int, details: dict, *, set_by: str, queue: bool = True) -> None:
    """Save (encrypted) and switch on automatic download; queue=True also asks for a download now."""
    blob = fernet.encrypt(json.dumps(details).encode())
    with conn.cursor() as cur:
        now = datetime.now()
        cur.execute(db.upsert(conn, "alectra_links",
                              ["user_id", "details", "enabled", "set_by", "consent_at", "requested_at", "fail_count"],
                              ["user_id"],
                              {"details": "NEW.details", "enabled": "1", "set_by": "NEW.set_by", "consent_at": "NEW.consent_at",
                               "requested_at": "NEW.requested_at", "fail_count": "0", "last_status": "NULL",
                               "last_message": "NULL"}),
                    (user_id, blob, 1, set_by, now, now if queue else None, 0))


def saved_identity(conn, fernet: Fernet, user_id: int) -> tuple[str, str, str] | None:
    """(account name, account number, phone) saved for a user, or None."""
    with conn.cursor() as cur:
        cur.execute("SELECT details FROM alectra_links WHERE user_id=%s", (user_id,))
        row = cur.fetchone()
    if not row:
        return None
    try:
        d = json.loads(fernet.decrypt(row[0]))
    except InvalidToken:
        raise SetupError("The saved Alectra details can't be decrypted (the server key changed). Enter them again.")
    return d["account_name"], d["account_number"], d["phone"]


CONFIG_KEYS = ("account_name", "account_number", "phone")


def move_config_details(conn, fernet: Fernet, cfg: dict, owner: auth.User | None,
                        config_path: Path | None = None, log=print) -> bool:
    """Older versions kept the owner's Alectra details under [gbportal] in config.toml. Save them
    (encrypted) to the owner's account in the database, unless it already has details, and, given
    config_path, delete them from the file. Returns True if details were saved."""
    gp = cfg.get("gbportal") or {}
    if not any(str(gp.get(k) or "").strip() for k in CONFIG_KEYS):
        return False
    moved = False
    if owner is None:
        log("config.toml has Alectra details under [gbportal], but there's no owner account to save them to "
            "(set `owner` under [web]).")
        return False
    if saved_identity(conn, fernet, owner.id) is None:
        d = clean_details(*(str(gp.get(k) or "") for k in CONFIG_KEYS))
        save_link(conn, fernet, owner.id, d, set_by="user", queue=False)
        log(f"Saved the Alectra details from config.toml to {owner.username}'s account in the database (encrypted).")
        moved = True
    if config_path is not None:
        strip_config_details(config_path)
        log(f"Removed account_name, account_number and phone from [gbportal] in {config_path}.")
    else:
        log("They're stored in the database now: delete account_name, account_number and phone from [gbportal] in "
            "config.toml (or run `gb db move-alectra`).")
    return moved


def strip_config_details(path: Path) -> None:
    """Delete the [gbportal] account_name / account_number / phone lines, leaving the rest of the file as is."""
    lines = path.read_text().splitlines(keepends=True)
    out, table, noted = [], None, False
    for line in lines:
        s = line.strip()
        if s.startswith("[") and not s.startswith("[["):
            table = s.strip("[]").strip()
        elif s.startswith("[["):
            table = s.strip("[]").strip()
        if table == "gbportal" and "=" in s and s.split("=", 1)[0].strip() in CONFIG_KEYS:
            if not noted:
                out.append("# Alectra account details are stored encrypted in the database: set them on the web app's\n"
                           "# Upload page or with `gb users set-alectra NAME`.\n")
                noted = True
            continue
        if table == "gbportal" and s.startswith("#") and "ALECTRA_ACCOUNT_NAME" in s:
            continue  # the old "Exactly as printed on your bill" hint
        out.append(line)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(out))
    os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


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


def link_status(conn, fernet: Fernet | None, user_id: int, *, reveal: bool = False) -> dict:
    """Status of a user's automatic download. Details are masked, except in `prefill` when reveal=True
    (only ever for the user themselves, so the edit form can show what is saved)."""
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
        if reveal:
            out["prefill"] = {k: d[k] for k in ("account_name", "account_number", "phone")}
    else:
        out["unreadable"] = True
    return out


def _fmt(t: datetime | None) -> str | None:
    return db.as_dt(t).strftime("%Y-%m-%d %H:%M") if t else None


# ------------------------------------------------------------------ running downloads

def _start_date(store: Store) -> date:
    span = store.span()
    if span:
        return parser.to_local(span[1]).date() - timedelta(days=OVERLAP_DAYS)
    return date.today() - timedelta(days=INITIAL_DAYS)


def download_into(conn, user: auth.User, identity: tuple[str, str, str], *, cfg: dict, data_dir: Path,
                  keep_files: bool, log=print) -> int:
    """Fetch new data from the portal for one account and merge it into their history."""
    store = Store(conn, user.id)
    start = _start_date(store)
    tag = f"u{user.id}"
    out_dir = data_dir / "downloads" / ("" if keep_files else tag)
    profile = data_dir / "browser-gbportal" / tag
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
        if not keep_files:  # the readings are in the database; don't keep other people's raw files around
            shutil.rmtree(out_dir, ignore_errors=True)
    return total


BILL_STEPS_CHECK = {"input": "#chkBillingData", "selector": "div.rz-chkbox:has(#chkBillingData)"}
NEW_BILL_AFTER_DAYS = 25     # look for a new bill once the latest one is this old
BILL_HISTORY_DAYS = 400      # first time: about a year of bills


def bills_due(store: Store) -> bool:
    end = store.latest_bill_end()
    return end is None or time.time() - end > NEW_BILL_AFTER_DAYS * 86400


def fetch_bills(conn, user: auth.User, identity: tuple[str, str, str], *, cfg: dict, data_dir: Path,
                log=print) -> int:
    """Download 'Billing Data' from the portal (the usage steps with the billing box ticked instead)."""
    store = Store(conn, user.id)
    end = store.latest_bill_end()
    start = (datetime.fromtimestamp(end).date() - timedelta(days=45)) if end else date.today() - timedelta(days=BILL_HISTORY_DAYS)
    gcfg = dict(cfg.get("gbportal", {}))
    steps = [dict(s) for s in (gcfg.get("steps") or download.DEFAULT_GB_STEPS)]
    for s in steps:
        if s["action"] == "check":
            s.update(BILL_STEPS_CHECK)
    gcfg["steps"] = steps
    tag = f"u{user.id}"
    out_dir = data_dir / "downloads" / "billing" / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    n = 0
    try:
        files = download.gbportal_download(data_dir / "browser-gbportal" / tag, out_dir, gcfg,
                                           start=start, end=date.today(), debug_dir=data_dir / "debug" / tag,
                                           identity=identity, log=log)
        for f in files or []:
            n += store.add_bills(parser.parse_bills(f.read_bytes()), f.name, kind="download")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)  # the bills are in the database
    return n


def _record(conn, user_id: int, ok: bool, message: str, *, auto_pause: bool) -> None:
    with conn.cursor() as cur:
        if ok:
            cur.execute("UPDATE alectra_links SET last_status='ok', last_message=%s, last_run_at=NOW(), "
                        "last_success_at=NOW(), fail_count=0, requested_at=NULL WHERE user_id=%s", (message[:500], user_id))
        else:
            cur.execute("UPDATE alectra_links SET last_status='error', last_message=%s, last_run_at=NOW(), "
                        "fail_count=fail_count+1, requested_at=NULL WHERE user_id=%s", (message[:500], user_id))
            if auto_pause:
                cur.execute("UPDATE alectra_links SET enabled=0, last_message=%s WHERE user_id=%s AND fail_count >= %s",
                            ((message[:380] + f" Paused after {MAX_FAILS} failed attempts in a row; check the details "
                              "and turn it back on.")[:500], user_id, MAX_FAILS))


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
        if fernet is not None:  # details left in config.toml by an older version go to the database
            try:
                move_config_details(conn, fernet, cfg, owner, log=log)
            except SetupError as exc:
                log(f"Alectra details in config.toml not moved: {exc}")
        with conn.cursor() as cur:  # a previous run that died midway (we hold the lock, so none is running now)
            cur.execute("UPDATE alectra_links SET last_status='error', last_message='The last download was interrupted.' "
                        "WHERE last_status='running'")
        with conn.cursor() as cur:
            where = "enabled=1" if mode == "all" else "requested_at IS NOT NULL"
            cur.execute(f"SELECT user_id, details FROM alectra_links WHERE {where} ORDER BY user_id")
            links = cur.fetchall()
        jobs: list[tuple[auth.User, tuple]] = []
        if links and fernet is None:
            log("No encryption key file; can't read saved Alectra details. Run `gb db init`.")
            links = []
        for uid, blob in links:
            u = auth.get_user(conn, user_id=uid)
            if u is None or u.blocked:
                if mode == "queued":
                    with conn.cursor() as cur:
                        cur.execute("UPDATE alectra_links SET requested_at=NULL WHERE user_id=%s", (uid,))
                continue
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
            with conn.cursor() as cur:
                cur.execute("UPDATE alectra_links SET last_status='running' WHERE user_id=%s", (u.id,))
            try:  # the owner's raw files are kept in data/downloads; everyone else's are deleted after import
                n = download_into(conn, u, identity, cfg=cfg, data_dir=data_dir,
                                  keep_files=owner is not None and u.id == owner.id, log=log)
                msg = f"Downloaded {n:,} readings." if n else "No new readings."
                if bills_due(Store(conn, u.id)):
                    try:
                        nb = fetch_bills(conn, u, identity, cfg=cfg, data_dir=data_dir, log=log)
                        n += nb
                        if nb:
                            msg += f" {nb} bill{'s' if nb != 1 else ''} updated."
                    except Exception as exc:  # noqa: BLE001 - usage still counts if billing fails
                        log(f"   bills not downloaded: {exc}")
                log(f"   {msg}")
                _record(conn, u.id, True, msg, auto_pause=False)
                if rebuild and n:
                    rebuild(u)
            except Exception as exc:  # noqa: BLE001 - one person's failure mustn't stop the others
                failures += 1
                log(f"   failed: {exc}")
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
