"""Build each user's dashboard payload (what the web app draws) and cache it in the database.

The payload is rebuilt only when the user's data changes (users.data_version),
the prices change, or the analysis code changes.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path

from . import analytics, auth, billing, db, webdata
from .rates import RateBook
from .store import Store

_CODE = hashlib.sha256(b"".join(
    (Path(__file__).parent / f).read_bytes()
    for f in ("analytics.py", "webdata.py", "rates.py", "parser.py", "billing.py", "forecast.py"))).hexdigest()[:12]
MIN_HOURS = 48  # less than two days isn't worth analysing


class NotEnoughData(Exception):
    pass


def rates_fingerprint(rates: RateBook) -> str:
    raw = json.dumps([[s.effective.isoformat(), s.tou, s.ulo, s.tiered, s.oer] for s in rates.schedules], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def load_readings(store: Store):
    delivered = store.readings("delivered")
    if not delivered:  # some files only carry a net series (no solar: net == delivered)
        delivered = [r.__class__(r.start, r.duration, max(0.0, r.kwh), "delivered", r.cost) for r in store.readings("net")]
    received = store.readings("received")
    return delivered, received


def build(conn, user: auth.User, rates: RateBook, progress=None) -> dict:
    progress = progress or (lambda f, label: None)
    store = Store(conn, user.id)
    progress(0.02, "Loading your readings")
    delivered, received = load_readings(store)
    if len(delivered) < MIN_HOURS:
        raise NotEnoughData(f"{len(delivered)} hourly readings stored; at least {MIN_HOURS} are needed.")
    progress(0.1, f"Analysing {len(delivered):,} hourly readings")
    a = analytics.analyze(delivered, rates, received, progress=lambda f, label: progress(0.1 + 0.75 * f, label))
    progress(0.86, "Checking your bills")
    a["billing"] = billing.summarize(store.bills(), delivered, rates)
    progress(0.9, "Preparing charts and price schedules")
    payload = webdata.build(a, delivered, rates, current_plan=user.current_plan, last_import=store.last_import())
    payload["user"] = user.username
    return payload


def _fingerprint(user: auth.User, rates: RateBook) -> str:
    return f"{user.data_version}:{rates_fingerprint(rates)}:{_CODE}"


def cached(conn, user: auth.User, rates: RateBook) -> bytes | None:
    """The stored dashboard if it's current, without building anything."""
    with conn.cursor() as cur:
        cur.execute("SELECT payload FROM reports WHERE user_id=%s AND fingerprint=%s", (user.id, _fingerprint(user, rates)))
        row = cur.fetchone()
    return row[0] if row else None


def get(conn, user: auth.User, rates: RateBook, *, force: bool = False, progress=None) -> bytes:
    """gzip-compressed JSON of the user's dashboard; rebuilt when stale."""
    fp = _fingerprint(user, rates)
    if not force:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM reports WHERE user_id=%s AND fingerprint=%s", (user.id, fp))
            row = cur.fetchone()
        if row:
            return row[0]
    payload = build(conn, user, rates, progress)
    if progress:
        progress(0.95, "Saving your dashboard")
    blob = gzip.compress(json.dumps(payload, separators=(",", ":")).encode(), compresslevel=6)
    with conn.cursor() as cur:
        cur.execute(db.upsert(conn, "reports", ["user_id", "fingerprint", "payload", "built_at"], ["user_id"],
                              {"fingerprint": "NEW.fingerprint", "payload": "NEW.payload", "built_at": "NEW.built_at"}),
                    (user.id, fp, blob, datetime.now()))
    return blob
