"""Interval readings per user, in MySQL or SQLite. Re-importing overlapping files is safe (upsert).

`SQLiteStore` reads the old single-user data/usage.db, for `gb db migrate-sqlite`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .db import as_dt, upsert
from .parser import Reading

BATCH = 2000


def _dt(ts: int | None) -> datetime | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else None


class Store:
    """Readings and import history of one user."""

    def __init__(self, conn, user_id: int):
        self.db = conn
        self.user_id = user_id

    def close(self) -> None:  # the connection belongs to the caller
        pass

    def add(self, readings: Iterable[Reading], source: str = "", *, kind: str = "import",
            sha256: str | None = None) -> int:
        rows = [(self.user_id, r.direction, int(r.start.timestamp()), r.duration, r.kwh, r.cost) for r in readings]
        if not rows:
            return 0
        sql = upsert(self.db, "readings", ["user_id", "direction", "start_utc", "duration", "kwh", "cost"],
                     ["user_id", "direction", "start_utc"],
                     {"duration": "NEW.duration", "kwh": "NEW.kwh", "cost": "COALESCE(NEW.cost, readings.cost)"})
        self.db.begin()
        try:
            with self.db.cursor() as cur:
                for i in range(0, len(rows), BATCH):
                    cur.executemany(sql, rows[i:i + BATCH])
                starts = [r[2] for r in rows]
                cur.execute("INSERT INTO imports(user_id, source, filename, sha256, n_readings, first_utc, last_utc) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            (self.user_id, kind, Path(source).name[:255] or "(unnamed)", sha256, len(rows),
                             min(starts), max(starts)))
                cur.execute("UPDATE users SET data_version = data_version + 1 WHERE id=%s", (self.user_id,))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return len(rows)

    def add_bills(self, bills: list[dict], source: str = "", *, kind: str = "import") -> int:
        """Store bills (from parser.parse_bills); a bill for the same period replaces the old copy."""
        if not bills:
            return 0
        sql = upsert(self.db, "bills", ["user_id", "period_start", "period_end", "total", "details"],
                     ["user_id", "period_start"],
                     {"period_end": "NEW.period_end", "total": "NEW.total", "details": "NEW.details"})
        self.db.begin()
        try:
            with self.db.cursor() as cur:
                cur.executemany(sql, [(self.user_id, b["start"], b["end"], b["total"], json.dumps(b)) for b in bills])
                cur.execute("INSERT INTO imports(user_id, source, filename, sha256, n_readings, first_utc, last_utc) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            (self.user_id, kind, (Path(source).name[:240] or "(unnamed)") + " (bills)", None, 0,
                             min(b["start"] for b in bills), max(b["end"] for b in bills)))
                cur.execute("UPDATE users SET data_version = data_version + 1 WHERE id=%s", (self.user_id,))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return len(bills)

    def bills(self) -> list[dict]:
        with self.db.cursor() as cur:
            cur.execute("SELECT details FROM bills WHERE user_id=%s ORDER BY period_start", (self.user_id,))
            return [json.loads(r[0]) for r in cur.fetchall()]

    def latest_bill_end(self) -> int | None:
        with self.db.cursor() as cur:
            cur.execute("SELECT MAX(period_end) FROM bills WHERE user_id=%s", (self.user_id,))
            row = cur.fetchone()
        return row[0] if row else None

    def readings(self, direction: str = "delivered", start: datetime | None = None,
                 end: datetime | None = None) -> list[Reading]:
        sql = "SELECT start_utc, duration, kwh, direction, cost FROM readings WHERE user_id=%s AND direction=%s"
        args: list = [self.user_id, direction]
        if start:
            sql += " AND start_utc >= %s"
            args.append(int(start.timestamp()))
        if end:
            sql += " AND start_utc < %s"
            args.append(int(end.timestamp()))
        sql += " ORDER BY start_utc"
        with self.db.cursor() as cur:
            cur.execute(sql, args)
            return [Reading(_dt(s), d, k, dr, c) for s, d, k, dr, c in cur.fetchall()]

    def directions(self) -> dict[str, int]:
        with self.db.cursor() as cur:
            cur.execute("SELECT direction, COUNT(*) FROM readings WHERE user_id=%s GROUP BY direction", (self.user_id,))
            return dict(cur.fetchall())

    def span(self) -> tuple[datetime, datetime] | None:
        with self.db.cursor() as cur:
            cur.execute("SELECT MIN(start_utc), MAX(start_utc + duration) FROM readings WHERE user_id=%s", (self.user_id,))
            row = cur.fetchone()
        if row[0] is None:
            return None
        return _dt(row[0]), _dt(row[1])

    def count(self) -> int:
        with self.db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM readings WHERE user_id=%s", (self.user_id,))
            return cur.fetchone()[0]

    def last_import(self) -> str | None:
        with self.db.cursor() as cur:
            cur.execute("SELECT MAX(imported_at) FROM imports WHERE user_id=%s", (self.user_id,))
            row = cur.fetchone()
        return as_dt(row[0]).strftime("%Y-%m-%d %H:%M") if row and row[0] else None

    def imports(self, limit: int = 50) -> list[dict]:
        with self.db.cursor() as cur:
            cur.execute("SELECT source, filename, n_readings, first_utc, last_utc, imported_at FROM imports "
                        "WHERE user_id=%s ORDER BY imported_at DESC, id DESC LIMIT %s", (self.user_id, limit))
            return [{"source": s, "filename": f, "readings": n,
                     "first": _dt(a).isoformat() if a is not None else None,
                     "last": _dt(b).isoformat() if b is not None else None,
                     "imported_at": as_dt(t).strftime("%Y-%m-%d %H:%M")} for s, f, n, a, b, t in cur.fetchall()]

    def delete_all(self) -> int:
        self.db.begin()
        try:
            with self.db.cursor() as cur:
                n = cur.execute("DELETE FROM readings WHERE user_id=%s", (self.user_id,))
                cur.execute("DELETE FROM imports WHERE user_id=%s", (self.user_id,))
                cur.execute("DELETE FROM bills WHERE user_id=%s", (self.user_id,))
                cur.execute("DELETE FROM reports WHERE user_id=%s", (self.user_id,))
                cur.execute("UPDATE users SET data_version = data_version + 1 WHERE id=%s", (self.user_id,))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return n


class SQLiteStore:
    """Read-only access to the old single-user SQLite database."""

    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)

    def close(self) -> None:
        self.db.close()

    def all_readings(self) -> list[Reading]:
        return [Reading(_dt(s), d, k, dr, c) for s, d, k, dr, c in self.db.execute(
            "SELECT start_utc, duration, kwh, direction, cost FROM readings ORDER BY start_utc, direction")]
