import sqlite3
from datetime import datetime, timedelta, timezone

from search import init_search


def init_db(
    db_path: str, *, search_enabled: bool = False, extract_metadata: bool = False
) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS objects (
            bucket TEXT NOT NULL,
            key TEXT NOT NULL,
            content_type TEXT DEFAULT 'application/octet-stream',
            size INTEGER NOT NULL,
            etag TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            expires_at TEXT,
            search_metadata TEXT NOT NULL DEFAULT '{}',
            embedded_metadata TEXT,
            file_properties TEXT,
            PRIMARY KEY (bucket, key)
        )
    """)
    columns = conn.execute("PRAGMA table_info(objects)").fetchall()
    column_names = {row["name"] for row in columns}
    if "search_metadata" not in column_names:
        conn.execute("ALTER TABLE objects ADD COLUMN search_metadata TEXT NOT NULL DEFAULT '{}'")
    if "embedded_metadata" not in column_names:
        conn.execute("ALTER TABLE objects ADD COLUMN embedded_metadata TEXT")
    if "file_properties" not in column_names:
        conn.execute("ALTER TABLE objects ADD COLUMN file_properties TEXT")
        conn.execute("DROP INDEX IF EXISTS objects_metadata_pending")
    if extract_metadata:
        conn.execute("""
            CREATE INDEX IF NOT EXISTS objects_metadata_pending
            ON objects(bucket, key) WHERE file_properties IS NULL
        """)
    else:
        conn.execute("DROP INDEX IF EXISTS objects_metadata_pending")
    conn.commit()
    init_search(conn, search_enabled)
    return conn


def upsert_object(
    conn: sqlite3.Connection,
    bucket: str,
    key: str,
    content_type: str,
    size: int,
    etag: str,
    ttl_seconds: int,
) -> None:
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expires_at = None
    if ttl_seconds > 0:
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
    with conn:
        conn.execute(
            """INSERT INTO objects
               (bucket, key, content_type, size, etag, uploaded_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (bucket, key) DO UPDATE SET
                   content_type = excluded.content_type,
                   size = excluded.size,
                   etag = excluded.etag,
                   uploaded_at = excluded.uploaded_at,
                   expires_at = excluded.expires_at,
                   search_metadata = excluded.search_metadata,
                   embedded_metadata = excluded.embedded_metadata,
                   file_properties = excluded.file_properties""",
            (bucket, key, content_type, size, etag, now_iso, expires_at),
        )


def get_object_meta(conn: sqlite3.Connection, bucket: str, key: str) -> dict | None:
    row = conn.execute(
        """SELECT bucket, key, content_type, size, etag, uploaded_at, expires_at
           FROM objects WHERE bucket=? AND key=?""",
        (bucket, key),
    ).fetchone()
    if not row:
        return None
    return dict(row)


def delete_object_meta(conn: sqlite3.Connection, bucket: str, key: str) -> None:
    with conn:
        conn.execute("DELETE FROM objects WHERE bucket=? AND key=?", (bucket, key))


def delete_bucket_object_metadata(conn: sqlite3.Connection, bucket: str, keys: list[str]) -> None:
    with conn:
        conn.executemany(
            "DELETE FROM objects WHERE bucket=? AND key=?", ((bucket, key) for key in keys)
        )


def list_objects_meta(
    conn: sqlite3.Connection,
    bucket: str,
    prefix: str = "",
    max_keys: int = 1000,
) -> list[dict]:
    if prefix:
        # escape LIKE wildcards in user-supplied prefix
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = conn.execute(
            "SELECT bucket, key, content_type, size, etag, uploaded_at, expires_at"
            " FROM objects WHERE bucket=? AND key LIKE ? ESCAPE '\\'"
            " ORDER BY key LIMIT ?",
            (bucket, escaped + "%", max_keys),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT bucket, key, content_type, size, etag, uploaded_at, expires_at
               FROM objects WHERE bucket=? ORDER BY key LIMIT ?""",
            (bucket, max_keys),
        ).fetchall()
    return [dict(r) for r in rows]


def get_all_keys(conn: sqlite3.Connection, bucket: str, scope: str = "") -> set[str]:
    if scope:
        # The descendants occupy the key range from "/" up to the next ASCII character.
        rows = conn.execute(
            "SELECT key FROM objects WHERE bucket=? AND " "(key=? OR (key>=? AND key<?))",
            (bucket, scope, f"{scope}/", f"{scope}0"),
        ).fetchall()
    else:
        rows = conn.execute("SELECT key FROM objects WHERE bucket=?", (bucket,)).fetchall()
    return {r["key"] for r in rows}


def get_expired_objects(
    conn: sqlite3.Connection,
) -> list[tuple[str, str]]:
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT bucket, key FROM objects" " WHERE expires_at IS NOT NULL AND expires_at < ?",
        (now,),
    ).fetchall()
    return [(r["bucket"], r["key"]) for r in rows]
