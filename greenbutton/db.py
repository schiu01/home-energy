"""Database connection and schema: MySQL or SQLite.

Which one is set in config.toml:

    [database]
    backend = "sqlite"            # or "mysql"
    path = "data/home-energy.db"  # SQLite file (relative to the project folder)

    [mysql]                       # only for backend = "mysql"
    host = "127.0.0.1" ...

Without a [database] table, a config with [mysql] uses MySQL (as before) and
anything else uses SQLite. `gb setup` asks and writes this for a new install;
`gb db init` creates the tables (safe to run again).

The rest of the app talks to one interface, the pymysql one: `with conn.cursor()
as cur: cur.execute(sql, args)` with %s placeholders, conn.begin/commit/rollback.
For SQLite a small wrapper provides the same calls. SQL that differs between the
two (upserts, schema) is built here.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pymysql
import pymysql.cursors

SCHEMA_VERSION = 4
ROOT = Path(__file__).resolve().parent.parent

MYSQL_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id                   INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        username             VARCHAR(32)  NOT NULL,
        password_hash        VARCHAR(255) NOT NULL,
        is_admin             TINYINT(1)   NOT NULL DEFAULT 0,
        must_change_password TINYINT(1)   NOT NULL DEFAULT 0,
        blocked              TINYINT(1)   NOT NULL DEFAULT 0,  -- can't log in; skipped by automatic downloads
        current_plan         VARCHAR(8)   NOT NULL DEFAULT 'tou',
        data_version         INT UNSIGNED NOT NULL DEFAULT 0,  -- bumped on every import/delete
        created_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_login_at        DATETIME     NULL,
        UNIQUE KEY uq_users_username (username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash   CHAR(64)     NOT NULL PRIMARY KEY,   -- sha256 of the cookie value
        user_id      INT UNSIGNED NOT NULL,
        created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at   DATETIME     NOT NULL,
        KEY ix_sessions_user (user_id),
        KEY ix_sessions_expires (expires_at),
        CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=ascii""",
    """CREATE TABLE IF NOT EXISTS readings (
        user_id   INT UNSIGNED NOT NULL,
        direction ENUM('delivered','received','net') NOT NULL,
        start_utc BIGINT       NOT NULL,                -- unix seconds
        duration  INT          NOT NULL,                -- seconds
        kwh       DOUBLE       NOT NULL,
        cost      DOUBLE       NULL,
        PRIMARY KEY (user_id, direction, start_utc),
        CONSTRAINT fk_readings_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS bills (
        user_id      INT UNSIGNED NOT NULL,
        period_start BIGINT       NOT NULL,              -- unix seconds
        period_end   BIGINT       NOT NULL,
        total        DOUBLE       NOT NULL,              -- this period's electricity charges incl. HST, less OER
        details      MEDIUMTEXT   NOT NULL,              -- JSON: line items, subtotals, amount due
        updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, period_start),
        CONSTRAINT fk_bills_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS imports (
        id          INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        user_id     INT UNSIGNED NOT NULL,
        source      ENUM('upload','download','import','migration') NOT NULL,
        filename    VARCHAR(255) NOT NULL,
        sha256      CHAR(64)     NULL,
        n_readings  INT          NOT NULL,
        first_utc   BIGINT       NULL,
        last_utc    BIGINT       NULL,
        imported_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY ix_imports_user (user_id, imported_at),
        CONSTRAINT fk_imports_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS reports (
        user_id     INT UNSIGNED NOT NULL PRIMARY KEY,
        fingerprint VARCHAR(128) NOT NULL,             -- data version + prices + code version
        payload     MEDIUMBLOB   NOT NULL,             -- gzip-compressed dashboard JSON
        built_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT fk_reports_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS alectra_links (
        user_id         INT UNSIGNED NOT NULL PRIMARY KEY,
        details         BLOB         NOT NULL,             -- encrypted {account_name, account_number, phone}
        enabled         TINYINT(1)   NOT NULL DEFAULT 1,
        set_by          ENUM('user','admin') NOT NULL,
        consent_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
        requested_at    DATETIME     NULL,                 -- "Download now" waiting for the queue job
        last_run_at     DATETIME     NULL,
        last_success_at DATETIME     NULL,
        last_status     VARCHAR(16)  NULL,                 -- running, ok, error
        last_message    VARCHAR(500) NULL,
        fail_count      INT          NOT NULL DEFAULT 0,
        updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        CONSTRAINT fk_alectra_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS settings (
        name  VARCHAR(64) NOT NULL PRIMARY KEY,
        value TEXT        NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]



_NOW = "(datetime('now','localtime'))"
SQLITE_SCHEMA = [
    f"""CREATE TABLE IF NOT EXISTS users (
        id                   INTEGER PRIMARY KEY AUTOINCREMENT,
        username             TEXT     NOT NULL UNIQUE COLLATE NOCASE,
        password_hash        TEXT     NOT NULL,
        is_admin             INTEGER  NOT NULL DEFAULT 0,
        must_change_password INTEGER  NOT NULL DEFAULT 0,
        blocked              INTEGER  NOT NULL DEFAULT 0,
        current_plan         TEXT     NOT NULL DEFAULT 'tou',
        data_version         INTEGER  NOT NULL DEFAULT 0,
        created_at           DATETIME NOT NULL DEFAULT {_NOW},
        last_login_at        DATETIME NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS sessions (
        token_hash   TEXT     NOT NULL PRIMARY KEY,
        user_id      INTEGER  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at   DATETIME NOT NULL DEFAULT {_NOW},
        last_seen_at DATETIME NOT NULL DEFAULT {_NOW},
        expires_at   DATETIME NOT NULL
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_sessions_expires ON sessions(expires_at)",
    """CREATE TABLE IF NOT EXISTS readings (
        user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        direction TEXT    NOT NULL CHECK (direction IN ('delivered','received','net')),
        start_utc INTEGER NOT NULL,
        duration  INTEGER NOT NULL,
        kwh       REAL    NOT NULL,
        cost      REAL    NULL,
        PRIMARY KEY (user_id, direction, start_utc)
    ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS bills (
        user_id      INTEGER  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        period_start INTEGER  NOT NULL,
        period_end   INTEGER  NOT NULL,
        total        REAL     NOT NULL,
        details      TEXT     NOT NULL,
        updated_at   DATETIME NOT NULL DEFAULT {_NOW},
        PRIMARY KEY (user_id, period_start)
    ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS imports (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER  NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        source      TEXT     NOT NULL CHECK (source IN ('upload','download','import','migration')),
        filename    TEXT     NOT NULL,
        sha256      TEXT     NULL,
        n_readings  INTEGER  NOT NULL,
        first_utc   INTEGER  NULL,
        last_utc    INTEGER  NULL,
        imported_at DATETIME NOT NULL DEFAULT {_NOW}
    )""",
    "CREATE INDEX IF NOT EXISTS ix_imports_user ON imports(user_id, imported_at)",
    f"""CREATE TABLE IF NOT EXISTS reports (
        user_id     INTEGER  NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        fingerprint TEXT     NOT NULL,
        payload     BLOB     NOT NULL,
        built_at    DATETIME NOT NULL DEFAULT {_NOW}
    )""",
    f"""CREATE TABLE IF NOT EXISTS alectra_links (
        user_id         INTEGER  NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        details         BLOB     NOT NULL,
        enabled         INTEGER  NOT NULL DEFAULT 1,
        set_by          TEXT     NOT NULL CHECK (set_by IN ('user','admin')),
        consent_at      DATETIME NOT NULL DEFAULT {_NOW},
        requested_at    DATETIME NULL,
        last_run_at     DATETIME NULL,
        last_success_at DATETIME NULL,
        last_status     TEXT     NULL,
        last_message    TEXT     NULL,
        fail_count      INTEGER  NOT NULL DEFAULT 0,
        updated_at      DATETIME NOT NULL DEFAULT {_NOW}
    )""",
    """CREATE TRIGGER IF NOT EXISTS tr_alectra_updated AFTER UPDATE ON alectra_links
       WHEN NEW.updated_at = OLD.updated_at
       BEGIN UPDATE alectra_links SET updated_at = datetime('now','localtime') WHERE user_id = NEW.user_id; END""",
    """CREATE TABLE IF NOT EXISTS settings (
        name  TEXT NOT NULL PRIMARY KEY,
        value TEXT NOT NULL
    )""",
]


class DBError(RuntimeError):
    pass


# ------------------------------------------------------------------ settings

def backend(cfg: dict) -> str:
    d = cfg.get("database") or {}
    if d.get("backend"):
        b = str(d["backend"]).lower()
        if b not in ("mysql", "sqlite"):
            raise DBError(f"[database] backend must be \"mysql\" or \"sqlite\", not {b!r}")
        return b
    return "mysql" if cfg.get("mysql") else "sqlite"


def sqlite_path(cfg: dict) -> Path:
    p = Path((cfg.get("database") or {}).get("path") or "data/home-energy.db").expanduser()
    return p if p.is_absolute() else ROOT / p


def settings_from(cfg: dict) -> dict:
    m = dict(cfg.get("mysql") or {})
    return {
        "host": m.get("host", "127.0.0.1"),
        "port": int(m.get("port", 3306)),
        "user": m.get("user", "home_energy"),
        "password": os.environ.get("GB_MYSQL_PASSWORD", m.get("password", "")),
        "database": m.get("database", "homeenergy"),
    }


def describe(cfg: dict) -> str:
    if backend(cfg) == "sqlite":
        return f"sqlite {sqlite_path(cfg)}"
    s = settings_from(cfg)
    return f"mysql {s['user']}@{s['host']}:{s['port']}/{s['database']}"


# ------------------------------------------------------------------ SQLite wrapper

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


sqlite3.register_adapter(datetime, lambda d: d.strftime("%Y-%m-%d %H:%M:%S"))
sqlite3.register_converter("DATETIME", lambda b: datetime.fromisoformat(b.decode()))


class _SqliteCursor:
    def __init__(self, cur: sqlite3.Cursor):
        self._c = cur

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._c.close()

    @staticmethod
    def _sql(sql: str) -> str:
        return sql.replace("%s", "?")

    def execute(self, sql: str, args=()) -> int:
        self._c.execute(self._sql(sql), tuple(args or ()))
        return self._c.rowcount

    def executemany(self, sql: str, rows) -> int:
        self._c.executemany(self._sql(sql), rows)
        return self._c.rowcount

    def fetchone(self):
        return self._c.fetchone()

    def fetchall(self):
        return self._c.fetchall()

    @property
    def lastrowid(self):
        return self._c.lastrowid


class SqliteConnection:
    """Just enough of the pymysql Connection interface for this app, on SQLite."""
    dialect = "sqlite"

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        self._db = sqlite3.connect(path, timeout=30, isolation_level=None, detect_types=sqlite3.PARSE_DECLTYPES)
        if new:
            os.chmod(path, 0o600)  # usage data and password hashes
        self._db.create_function("NOW", 0, _now)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA busy_timeout = 30000")
        self._db.execute("PRAGMA journal_mode = WAL")   # the web app reads while downloads write
        self._db.execute("PRAGMA synchronous = NORMAL")

    def cursor(self) -> _SqliteCursor:
        return _SqliteCursor(self._db.cursor())

    def begin(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        if self._db.in_transaction:
            self._db.execute("COMMIT")

    def rollback(self) -> None:
        if self._db.in_transaction:
            self._db.execute("ROLLBACK")

    def close(self) -> None:
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ------------------------------------------------------------------ connect, schema, helpers

def connect(cfg: dict):
    if backend(cfg) == "sqlite":
        path = sqlite_path(cfg)
        try:
            return SqliteConnection(path)
        except (sqlite3.Error, OSError) as exc:
            raise DBError(f"can't open the SQLite database {path}: {exc}") from exc
    s = settings_from(cfg)
    try:
        conn = pymysql.connect(host=s["host"], port=s["port"], user=s["user"], password=s["password"],
                               database=s["database"], charset="utf8mb4", autocommit=True,
                               cursorclass=pymysql.cursors.Cursor, connect_timeout=10)
    except pymysql.MySQLError as exc:
        raise DBError(f"can't connect to MySQL {s['user']}@{s['host']}:{s['port']}/{s['database']}: {exc}") from exc
    conn.dialect = "mysql"
    return conn


def upsert(conn, table: str, cols: list[str], keys: list[str], updates: dict[str, str]) -> str:
    """INSERT ... that updates the existing row on a key clash. In `updates`, NEW.col is the
    value being inserted and table.col the existing one; both work on MySQL and SQLite."""
    ins = f"INSERT INTO {table}({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
    if getattr(conn, "dialect", "mysql") == "sqlite":
        sets = ", ".join(f"{c}={e.replace('NEW.', 'excluded.')}" for c, e in updates.items())
        return ins + f"ON CONFLICT({', '.join(keys)}) DO UPDATE SET {sets}"
    sets = ", ".join(f"{c}={e.replace('NEW.', 'new.')}" for c, e in updates.items())
    return ins + f"AS new ON DUPLICATE KEY UPDATE {sets}"


def as_dt(v) -> datetime | None:
    """Datetime from a DATETIME value (SQLite hands back text for computed values like MAX())."""
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(v.decode() if isinstance(v, bytes) else str(v))


def _columns(conn, table: str) -> set[str]:
    with conn.cursor() as cur:
        if getattr(conn, "dialect", "mysql") == "sqlite":
            cur.execute(f"PRAGMA table_info({table})")
            return {r[1] for r in cur.fetchall()}
        cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                    (table,))
        return {r[0] for r in cur.fetchall()}


# Columns added after a table was first released: (table, column, MySQL type, SQLite type).
_ADDED_COLUMNS = [
    ("users", "blocked", "TINYINT(1) NOT NULL DEFAULT 0 AFTER must_change_password", "INTEGER NOT NULL DEFAULT 0"),
]


def init_schema(conn) -> None:
    """Create missing tables and add columns that newer versions need. Safe to run any number of times."""
    sqlite = getattr(conn, "dialect", "mysql") == "sqlite"
    with conn.cursor() as cur:
        for stmt in (SQLITE_SCHEMA if sqlite else MYSQL_SCHEMA):
            cur.execute(stmt)
    for table, col, mysql_type, sqlite_type in _ADDED_COLUMNS:
        if col not in _columns(conn, table):
            with conn.cursor() as cur:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sqlite_type if sqlite else mysql_type}")
    set_setting(conn, "schema_version", str(SCHEMA_VERSION))


DEFAULT_SITE = {"title": "Home Energy", "subtitle": "Green Button"}
SITE_LIMITS = {"title": (1, 40), "subtitle": (0, 60)}


def clean_site_text(field: str, value: str) -> str:
    """Site title/subtitle: single line, no control characters, within SITE_LIMITS."""
    v = " ".join("".join(ch for ch in str(value or "") if ch.isprintable()).split())
    lo, hi = SITE_LIMITS[field]
    if not lo <= len(v) <= hi:
        raise ValueError(f"The {field} must be {lo}–{hi} characters." if lo else f"The {field} can be at most {hi} characters.")
    return v


def get_site(conn) -> dict:
    """The site's title and subtitle (shown in the header and the browser tab)."""
    out = dict(DEFAULT_SITE)
    for k in out:
        v = get_setting(conn, f"site_{k}")
        if v is not None:
            out[k] = v
    return out


def set_site(conn, title: str, subtitle: str) -> dict:
    t, s = clean_site_text("title", title), clean_site_text("subtitle", subtitle)
    set_setting(conn, "site_title", t)
    set_setting(conn, "site_subtitle", s)
    return {"title": t, "subtitle": s}


def get_setting(conn, name: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM settings WHERE name=%s", (name,))
        row = cur.fetchone()
    return row[0] if row else None


def set_setting(conn, name: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(upsert(conn, "settings", ["name", "value"], ["name"], {"value": "NEW.value"}), (name, value))
