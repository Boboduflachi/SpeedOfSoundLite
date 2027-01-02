"""SQLite database access."""
from __future__ import annotations

import datetime
import os
import re
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,              -- slugified sound name
    original_name TEXT,                     -- original uploaded filename
    submitter TEXT NOT NULL,                -- Twitch username
    description TEXT,
    visibility TEXT NOT NULL CHECK (visibility IN ('public', 'private')),
    status TEXT NOT NULL DEFAULT 'processing'
        CHECK (status IN ('processing', 'pending', 'approved', 'rejected', 'error', 'backup')),
    error TEXT,                             -- processing error (empty = clean)
    review_note TEXT,                       -- admin rejection reason
    file_key TEXT,                          -- storage key of processed file
    file_url TEXT,                          -- playable URL
    duration_seconds REAL,
    loudness_lufs REAL,
    command TEXT,                       -- admin-assigned trigger word (set on approve)
    citb INTEGER NOT NULL DEFAULT 0,    -- CITB checkbox on the submit form
    is_backup INTEGER NOT NULL DEFAULT 0, -- 1 = held backup sound (outside the review queue)
    is_practice INTEGER NOT NULL DEFAULT 0, -- 1 = practice-mode sound (never in the real job)
    applied_gain_db REAL,               -- admin fine-tune gain applied on approve
    discord_id TEXT,                    -- Discord user ID when submitted via the bot
    source TEXT NOT NULL DEFAULT 'upload',  -- upload | url | remote
    source_url TEXT,                    -- original link when intake was by URL
    external_id TEXT,                   -- job id assigned by the remote partner site
    twitch_id TEXT,                     -- Twitch user id from a trusted assertion
    original_key TEXT,                  -- storage key of the preserved raw upload
    edits_json TEXT,                    -- admin edit settings applied at approval (JSON)
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    ui_mode TEXT NOT NULL DEFAULT 'advanced',
    show_simple_guide INTEGER NOT NULL DEFAULT 1,
    practice_mode INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    admin_id INTEGER NOT NULL,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    subject TEXT NOT NULL,
    success INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS export_layouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    format TEXT NOT NULL,
    definition TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lite_imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    detected_format TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '[]',
    layout_json TEXT,                       -- confirmed export layout + append fields
    status TEXT NOT NULL DEFAULT 'detected', -- detected | confirmed
    is_practice INTEGER NOT NULL DEFAULT 0, -- 1 = practice-mode import (sample sounds)
    source_base_path TEXT NOT NULL DEFAULT '',
    source_base_url TEXT NOT NULL DEFAULT '',
    output_format TEXT NOT NULL DEFAULT 'csv',
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS lite_rows (
    import_id INTEGER NOT NULL,
    row_index INTEGER NOT NULL,
    raw_json TEXT NOT NULL,                 -- original row values by original header
    submission_id INTEGER,                  -- set once the file has been fetched/processed
    extras_json TEXT NOT NULL DEFAULT '{}', -- values of columns kept as extra columns
    source_location TEXT,                   -- where the file was fetched from
    final_location TEXT,                    -- where the approved file was uploaded back to
    upload_error TEXT,
    fetched_at TEXT,
    PRIMARY KEY (import_id, row_index)
);

CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status);
CREATE INDEX IF NOT EXISTS idx_submissions_visibility ON submissions(visibility, status);
CREATE INDEX IF NOT EXISTS idx_attempts_ip_created ON login_attempts(ip, created_at);
"""


def data_dir() -> str:
    from .config import data_dir as _dd

    return _dd()


def db_path() -> str:
    return os.path.join(data_dir(), "soundtst.db")


def get_conn() -> sqlite3.Connection:
    os.makedirs(data_dir(), exist_ok=True)
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


_SUBMISSION_COLUMNS = {
    "command": "TEXT",
    "citb": "INTEGER NOT NULL DEFAULT 0",
    "is_backup": "INTEGER NOT NULL DEFAULT 0",
    "is_practice": "INTEGER NOT NULL DEFAULT 0",
    "applied_gain_db": "REAL",
    "discord_id": "TEXT",
    "source": "TEXT NOT NULL DEFAULT 'upload'",
    "source_url": "TEXT",
    "external_id": "TEXT",
    "twitch_id": "TEXT",
    "original_key": "TEXT",
    "edits_json": "TEXT",
}


STATUSES = ("processing", "pending", "approved", "rejected", "error", "backup")


def _ensure_status_check(conn) -> None:
    """Table rebuild bringing the status CHECK in line with STATUSES
    (adds 'backup' for databases created before backup sounds existed).
    Runs once: no-op when the constraint already allows every status."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='submissions'"
    ).fetchone()
    if not row or not row[0]:
        return
    sql = row[0]
    if all(f"'{st}'" in sql for st in STATUSES):
        return
    m = re.search(r"CHECK \(status IN \([^)]+\)\)", sql)
    if not m:
        return
    new_sql = (
        sql[: m.start()]
        + "CHECK (status IN (" + ", ".join(f"'{st}'" for st in STATUSES) + "))"
        + sql[m.end():]
    )
    defs = {}
    for col in conn.execute("PRAGMA table_info(submissions)").fetchall():
        if col[1] == "status":
            defs[col[1]] = f"status TEXT NOT NULL CHECK (status IN ({', '.join(repr(st) for st in STATUSES)}))"
        elif col[5]:
            defs[col[1]] = f"{col[1]} {col[2]} PRIMARY KEY"
        else:
            defs[col[1]] = f"{col[1]} {col[2]}"
            if col[3]:
                defs[col[1]] += " NOT NULL"
            if col[4] is not None:
                defs[col[1]] += f" DEFAULT {col[4]}"
    cols = [c[1] for c in conn.execute("PRAGMA table_info(submissions)").fetchall()]
    conn.execute("BEGIN")
    try:
        conn.execute(new_sql.replace("CREATE TABLE submissions",
                                     "CREATE TABLE submissions__new", 1))
        conn.execute(
            "INSERT INTO submissions__new (" + ", ".join(cols) + ") "
            "SELECT " + ", ".join(cols) + " FROM submissions"
        )
        conn.execute("DROP TABLE submissions")
        conn.execute("ALTER TABLE submissions__new RENAME TO submissions")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_submissions_external "
        "ON submissions(external_id) WHERE external_id IS NOT NULL AND external_id != ''"
    )


def _ensure_admin_roles(conn) -> None:
    """Add the accounts `role` column to older databases and normalize it.

    The earliest account is the primary login (`admin`); every later
    account is a regular `user` login. Existing rows/passwords/sessions
    are preserved — this only adds/flags the column.
    """
    cols = {
        r["name"] for r in conn.execute("PRAGMA table_info(admins)").fetchall()
    }
    if not cols:
        return
    if "role" not in cols:
        conn.execute(
            "ALTER TABLE admins ADD COLUMN role TEXT NOT NULL DEFAULT 'user'"
        )
    if "ui_mode" not in cols:
        conn.execute(
            "ALTER TABLE admins ADD COLUMN ui_mode TEXT NOT NULL DEFAULT 'advanced'"
        )
    conn.execute(
        "UPDATE admins SET ui_mode='advanced' "
        "WHERE ui_mode IS NULL OR ui_mode NOT IN ('simple', 'advanced')"
    )
    if "show_simple_guide" not in cols:
        conn.execute(
            "ALTER TABLE admins ADD COLUMN show_simple_guide INTEGER NOT NULL DEFAULT 1"
        )
    conn.execute(
        "UPDATE admins SET show_simple_guide=1 "
        "WHERE show_simple_guide IS NULL OR show_simple_guide NOT IN (0, 1)"
    )
    if "practice_mode" not in cols:
        conn.execute(
            "ALTER TABLE admins ADD COLUMN practice_mode INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "UPDATE admins SET practice_mode=0 "
        "WHERE practice_mode IS NULL OR practice_mode NOT IN (0, 1)"
    )
    primary = conn.execute("SELECT MIN(id) AS pid FROM admins").fetchone()
    if primary is None or primary["pid"] is None:
        return
    conn.execute(
        "UPDATE admins SET role='admin' WHERE id=?", (primary["pid"],)
    )
    conn.execute(
        "UPDATE admins SET role='user' WHERE id != ? AND role != 'user'",
        (primary["pid"],),
    )


def init_db() -> None:
    os.makedirs(data_dir(), exist_ok=True)
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _ensure_admin_roles(conn)
        _ensure_status_check(conn)
        # Migrate older databases that predate newer columns.
        existing = {
            r["name"] for r in conn.execute("PRAGMA table_info(submissions)").fetchall()
        }
        for column, definition in _SUBMISSION_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE submissions ADD COLUMN {column} {definition}")
        # Practice-mode tagging (lite_imports column + backfill of the
        # generated sample imports, whose submissions must come out of
        # the real queue/log when practice mode ships).
        lite_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(lite_imports)").fetchall()
        }
        if "is_practice" not in lite_cols:
            conn.execute(
                "ALTER TABLE lite_imports ADD COLUMN is_practice INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "UPDATE lite_imports SET is_practice=1 "
            "WHERE is_practice=0 AND filename='sample-submissions.csv'"
        )
        conn.execute(
            "UPDATE submissions SET is_practice=1 WHERE COALESCE(is_practice, 0)=0 "
            "AND id IN (SELECT submission_id FROM lite_rows r "
            "JOIN lite_imports i ON i.id = r.import_id "
            "WHERE COALESCE(i.is_practice, 0)=1 AND r.submission_id IS NOT NULL)"
        )
        # Partial index for remote job ids — created after migration so
        # upgrading an older database works (the column may not exist yet
        # when the schema script above runs).
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_submissions_external "
            "ON submissions(external_id) WHERE external_id IS NOT NULL AND external_id != ''"
        )


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
