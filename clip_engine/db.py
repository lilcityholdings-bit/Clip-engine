"""SQLite storage: sources, clips, per-platform posts, strategy stats and settings."""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    identifier TEXT PRIMARY KEY,      -- archive.org item id or campaign video URL
    title TEXT NOT NULL,
    creator TEXT,
    license_url TEXT NOT NULL,        -- license, or the campaign terms that grant permission
    source_url TEXT NOT NULL,
    topic TEXT,                       -- topic or campaign id
    processed_at TEXT
);
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY,
    source_identifier TEXT NOT NULL REFERENCES sources(identifier),
    campaign_id TEXT,                 -- clipping campaign this clip belongs to, if any
    start_sec REAL NOT NULL,
    end_sec REAL NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,        -- full description including credit/disclosure
    tags TEXT NOT NULL,               -- JSON list
    arms TEXT NOT NULL,               -- JSON {dimension: arm} chosen for this clip
    file_path TEXT,                   -- rendered video, deleted once every post is done
    media_token TEXT,                 -- secret path the file is served at (Instagram fetches it)
    ai_score INTEGER,
    hook_text TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    views INTEGER,                    -- total across platforms when scored
    subscribers_gained INTEGER,
    scored_at TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    clip_id INTEGER NOT NULL REFERENCES clips(id),
    platform TEXT NOT NULL,           -- youtube | tiktok | instagram
    status TEXT NOT NULL DEFAULT 'queued',  -- review | queued | posted | failed | rejected
    scheduled_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    external_id TEXT,
    url TEXT,
    error TEXT,
    posted_at TEXT,
    views INTEGER,
    submitted_at TEXT                 -- when the link was sent for campaign submission
);
-- One open post per clip and account at a time; a clip may be posted again once the earlier post is done.
CREATE UNIQUE INDEX IF NOT EXISTS posts_open ON posts (clip_id, platform)
    WHERE status IN ('review', 'queued', 'ready');
CREATE TABLE IF NOT EXISTS arm_stats (
    dimension TEXT NOT NULL,
    arm TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0,
    total REAL NOT NULL DEFAULT 0,    -- sum of rewards
    total_sq REAL NOT NULL DEFAULT 0, -- sum of squared rewards
    PRIMARY KEY (dimension, arm)
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# A clip whose every post was rejected is gone as far as limits and repeated titles are concerned.
NOT_REJECTED = ("(EXISTS (SELECT 1 FROM posts p WHERE p.clip_id = c.id AND p.status != 'rejected')"
                " OR NOT EXISTS (SELECT 1 FROM posts p WHERE p.clip_id = c.id))")


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # Each thread (worker, dashboard) opens its own connection; wait out brief write locks.
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")  # dashboard reads while the worker writes
    conn.executescript(SCHEMA)
    _migrate_posts(conn)
    _add_column(conn, "clips", "why", "TEXT")  # why Claude picked this moment, shown when you decide
    _add_column(conn, "clips", "narration", "TEXT")  # JSON, see narrate.py
    _add_column(conn, "clips", "plain_path", "TEXT")  # the clip without its narration, so that can be changed
    _add_column(conn, "clips", "hooks", "TEXT")  # JSON, see hooks.py
    _add_column(conn, "clips", "grades", "TEXT")  # JSON {"score", "start", "hold", "payoff"}, see pipeline.finish
    _add_column(conn, "clips", "checks", "TEXT")  # JSON, see checks.py
    _add_column(conn, "clips", "reject_why", "TEXT")  # what the owner said when turning it down
    return conn


def _add_column(conn: sqlite3.Connection, table: str, name: str, kind: str) -> None:
    if name in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()  # another process added it first


OLD_POSTS_UNIQUE = "UNIQUE (clip_id, platform)"


def _migrate_posts(conn: sqlite3.Connection) -> None:
    """Older databases allowed only one post per clip and account for ever. Rebuild the table without that
    rule (keeping every row) so a clip can be posted again."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()
    if not row or OLD_POSTS_UNIQUE not in row["sql"]:
        return
    try:
        conn.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE posts RENAME TO posts_old;
            CREATE TABLE posts (
                id INTEGER PRIMARY KEY,
                clip_id INTEGER NOT NULL REFERENCES clips(id),
                platform TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                scheduled_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                external_id TEXT,
                url TEXT,
                error TEXT,
                posted_at TEXT,
                views INTEGER,
                submitted_at TEXT
            );
            INSERT INTO posts (id, clip_id, platform, status, scheduled_at, attempts, external_id, url, error,
                               posted_at, views, submitted_at)
                SELECT id, clip_id, platform, status, scheduled_at, attempts, external_id, url, error,
                       posted_at, views, submitted_at FROM posts_old;
            DROP TABLE posts_old;
            CREATE UNIQUE INDEX IF NOT EXISTS posts_open ON posts (clip_id, platform)
                WHERE status IN ('review', 'queued', 'ready');
            COMMIT;
        """)
    except sqlite3.OperationalError:
        conn.rollback()  # another process is migrating right now; the next connection will find it done


def get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def put(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))
    conn.commit()


def clips_today(conn: sqlite3.Connection) -> int:
    """Clips made in the last day. Ones you rejected don't count: they never reach an account."""
    return conn.execute("SELECT COUNT(*) FROM clips c WHERE created_at >= datetime('now', '-1 day') AND "
                        + NOT_REJECTED).fetchone()[0]


def posts_today(conn: sqlite3.Connection, platform: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM posts WHERE platform = ? AND status = 'posted' AND posted_at >= datetime('now', '-1 day')",
        (platform,),
    ).fetchone()[0]
