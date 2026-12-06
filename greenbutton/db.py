"""MySQL connection and schema.

Settings come from the [mysql] table in config.toml (host, port, user, password,
database); GB_MYSQL_PASSWORD in the environment overrides the password.
`gb db init` creates the tables; it is safe to run again.
"""

from __future__ import annotations

import os

import pymysql
import pymysql.cursors

SCHEMA_VERSION = 2

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id                   INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        username             VARCHAR(32)  NOT NULL,
        password_hash        VARCHAR(255) NOT NULL,
        is_admin             TINYINT(1)   NOT NULL DEFAULT 0,
        must_change_password TINYINT(1)   NOT NULL DEFAULT 0,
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


class DBError(RuntimeError):
    pass


def settings_from(cfg: dict) -> dict:
    m = dict(cfg.get("mysql") or {})
    return {
        "host": m.get("host", "127.0.0.1"),
        "port": int(m.get("port", 3306)),
        "user": m.get("user", "home_energy"),
        "password": os.environ.get("GB_MYSQL_PASSWORD", m.get("password", "")),
        "database": m.get("database", "homeenergy"),
    }


def connect(cfg: dict) -> pymysql.connections.Connection:
    s = settings_from(cfg)
    try:
        return pymysql.connect(host=s["host"], port=s["port"], user=s["user"], password=s["password"],
                               database=s["database"], charset="utf8mb4", autocommit=True,
                               cursorclass=pymysql.cursors.Cursor, connect_timeout=10)
    except pymysql.MySQLError as exc:
        raise DBError(f"can't connect to MySQL {s['user']}@{s['host']}:{s['port']}/{s['database']}: {exc}") from exc


def init_schema(conn) -> None:
    with conn.cursor() as cur:
        for stmt in SCHEMA:
            cur.execute(stmt)
        cur.execute("INSERT INTO settings(name, value) VALUES ('schema_version', %s) "
                    "ON DUPLICATE KEY UPDATE value=VALUES(value)", (str(SCHEMA_VERSION),))


def get_setting(conn, name: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM settings WHERE name=%s", (name,))
        row = cur.fetchone()
    return row[0] if row else None


def set_setting(conn, name: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO settings(name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value=VALUES(value)",
                    (name, value))
