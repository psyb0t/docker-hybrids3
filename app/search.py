import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SEARCH_BODY_LIMIT = 32 * 1024
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 50
MAX_SEARCH_OFFSET = 10_000
MAX_SEARCH_QUERY = 512
MAX_SEARCH_PREFIX = 1024
MAX_MIME_FILTER = 255
MAX_TYPE_FILTER = 63
MAX_EXTENSION_FILTER = 32
MAX_METADATA_FILTERS = 16
_MAX_METADATA_BYTES = 16 * 1024
_MAX_QUERY_TERMS = 32
_WORD = re.compile(r"[^\W_]+")


class InvalidSearchValue(ValueError):
    """The search or metadata exceeds the supported bounds."""


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    query: str = Field(default="", max_length=MAX_SEARCH_QUERY)
    prefix: str = Field(default="", max_length=MAX_SEARCH_PREFIX)
    content_type: str = Field(default="", max_length=MAX_MIME_FILTER)
    file_type: str = Field(default="", max_length=MAX_TYPE_FILTER)
    extension: str = Field(default="", max_length=MAX_EXTENSION_FILTER)
    metadata_filters: dict[str, Any] = Field(default_factory=dict, max_length=MAX_METADATA_FILTERS)
    embedded_metadata_filters: dict[str, Any] = Field(
        default_factory=dict, max_length=MAX_METADATA_FILTERS
    )
    min_duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    limit: int = Field(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT)
    offset: int = Field(default=0, ge=0, le=MAX_SEARCH_OFFSET)


class MetadataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    metadata: dict[str, Any]


def _file_extension(key: str) -> str:
    return PurePosixPath(key).suffix.removeprefix(".").lower()


def _mime_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _file_type(content_type: str | None) -> str:
    return _mime_type(content_type).partition("/")[0]


def init_search(conn: sqlite3.Connection, enabled: bool) -> None:
    if not enabled:
        with conn:
            conn.execute("BEGIN")
            conn.execute("DROP TRIGGER IF EXISTS object_search_insert")
            conn.execute("DROP TRIGGER IF EXISTS object_search_update")
            conn.execute("DROP TRIGGER IF EXISTS object_search_delete")
            conn.execute("DROP TABLE IF EXISTS object_search")
            conn.execute("DROP TABLE IF EXISTS object_search_ids")
        return

    conn.create_function("object_mime_type", 1, _mime_type, deterministic=True)
    conn.create_function("object_file_type", 1, _file_type, deterministic=True)
    conn.create_function("object_extension", 1, _file_extension, deterministic=True)
    with conn:
        conn.execute("BEGIN")
        existing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'object_search'"
        ).fetchone()
        # An explicit integer primary key survives VACUUM on the object database.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS object_search_ids (
                id INTEGER PRIMARY KEY,
                bucket TEXT NOT NULL,
                key TEXT NOT NULL,
                UNIQUE (bucket, key)
            )
        """)
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS object_search
            USING fts5(key, content_type, search_metadata, tokenize='unicode61')
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS object_search_insert AFTER INSERT ON objects BEGIN
                INSERT INTO object_search_ids(bucket, key) VALUES (new.bucket, new.key);
                INSERT INTO object_search(rowid, key, content_type, search_metadata)
                VALUES (
                    last_insert_rowid(), new.key, new.content_type,
                    new.search_metadata || ' ' || coalesce(new.embedded_metadata, '')
                );
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS object_search_update AFTER UPDATE ON objects BEGIN
                UPDATE object_search
                SET content_type = new.content_type,
                    search_metadata = new.search_metadata || ' ' ||
                                      coalesce(new.embedded_metadata, '')
                WHERE rowid = (
                    SELECT id FROM object_search_ids WHERE bucket = new.bucket AND key = new.key
                );
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS object_search_delete AFTER DELETE ON objects BEGIN
                DELETE FROM object_search WHERE rowid = (
                    SELECT id FROM object_search_ids WHERE bucket = old.bucket AND key = old.key
                );
                DELETE FROM object_search_ids WHERE bucket = old.bucket AND key = old.key;
            END
        """)
        if existing is None:
            conn.execute("""
                INSERT INTO object_search_ids(bucket, key) SELECT bucket, key FROM objects
            """)
            conn.execute("""
                INSERT INTO object_search(rowid, key, content_type, search_metadata)
                SELECT ids.id, o.key, o.content_type,
                       o.search_metadata || ' ' || coalesce(o.embedded_metadata, '')
                FROM objects AS o JOIN object_search_ids AS ids USING (bucket, key)
            """)


def _metadata_json(metadata: dict[str, Any]) -> str:
    try:
        encoded = json.dumps(
            metadata, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        size = len(encoded.encode("utf-8"))
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvalidSearchValue("Metadata must be valid JSON") from exc
    if size > _MAX_METADATA_BYTES:
        raise InvalidSearchValue("Metadata exceeds 16 KiB")
    return encoded


def update_metadata(
    conn: sqlite3.Connection, bucket: str, key: str, request: MetadataRequest
) -> bool:
    metadata = _metadata_json(request.metadata)
    with conn:
        row = conn.execute(
            """
            UPDATE objects SET search_metadata = :metadata
            WHERE bucket = :bucket AND key = :key
              AND (expires_at IS NULL OR expires_at >= :now)
            """,
            {
                "metadata": metadata,
                "bucket": bucket,
                "key": key,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
    return row.rowcount != 0


def search_objects(conn: sqlite3.Connection, bucket: str, request: SearchRequest) -> dict[str, Any]:
    if (
        request.min_duration_seconds is not None
        and request.max_duration_seconds is not None
        and request.min_duration_seconds > request.max_duration_seconds
    ):
        raise InvalidSearchValue("Minimum duration must be at most the maximum duration")
    words = _WORD.findall(request.query)
    if len(words) > _MAX_QUERY_TERMS or (request.query.strip() and not words):
        raise InvalidSearchValue("Search requires between 1 and 32 words, or an empty query")
    # Pass quoted terms instead of accepting caller-supplied FTS operators.
    match = " AND ".join(f'"{word}"' for word in words) or None
    rows = conn.execute(
        """
        WITH matches AS (
            SELECT ids.key, object_search.rank AS relevance
            FROM object_search JOIN object_search_ids AS ids ON ids.id = object_search.rowid
            WHERE :match IS NOT NULL AND object_search MATCH coalesce(:match, '""')
              AND ids.bucket = :bucket
            UNION ALL
            SELECT key, 0
            FROM objects
            WHERE :match IS NULL AND bucket = :bucket
        )
        SELECT o.key, o.content_type, o.size, o.etag, o.uploaded_at, o.expires_at,
               o.search_metadata, o.embedded_metadata, o.file_properties,
               object_file_type(o.content_type) AS file_type,
               object_extension(o.key) AS extension
        FROM matches JOIN objects AS o ON o.bucket = :bucket AND o.key = matches.key
        WHERE o.bucket = :bucket
          AND (o.expires_at IS NULL OR o.expires_at >= :now)
          AND substr(o.key, 1, length(:prefix)) = :prefix
          AND (:content_type = '' OR object_mime_type(o.content_type) = :content_type)
          AND (:file_type = '' OR object_file_type(o.content_type) = :file_type)
          AND (:extension = '' OR object_extension(o.key) = :extension)
          AND (:min_duration IS NULL
               OR json_extract(o.file_properties, '$.duration_seconds') >= :min_duration)
          AND (:max_duration IS NULL
               OR json_extract(o.file_properties, '$.duration_seconds') <= :max_duration)
          AND NOT EXISTS (
              SELECT 1 FROM json_each(:filters) AS wanted
              WHERE NOT EXISTS (
                  SELECT 1 FROM json_each(o.search_metadata) AS stored
                  WHERE stored.key = wanted.key AND stored.type = wanted.type
                    AND stored.value IS wanted.value
              )
          )
          AND NOT EXISTS (
              SELECT 1 FROM json_each(:embedded_filters) AS wanted
              WHERE NOT EXISTS (
                  SELECT 1 FROM json_each(o.embedded_metadata) AS stored
                  WHERE stored.key = wanted.key AND stored.type = wanted.type
                    AND stored.value IS wanted.value
              )
          )
        ORDER BY matches.relevance, o.key
        LIMIT :limit OFFSET :offset
        """,
        {
            "match": match,
            "bucket": bucket,
            "now": datetime.now(timezone.utc).isoformat(),
            "prefix": request.prefix,
            "content_type": _mime_type(request.content_type),
            "file_type": request.file_type.lower(),
            "extension": request.extension.removeprefix(".").lower(),
            "min_duration": request.min_duration_seconds,
            "max_duration": request.max_duration_seconds,
            "filters": _metadata_json(request.metadata_filters),
            "embedded_filters": _metadata_json(request.embedded_metadata_filters),
            "limit": request.limit + 1,
            "offset": request.offset,
        },
    ).fetchall()
    objects = []
    for row in rows[: request.limit]:
        obj = dict(row)
        obj["metadata"] = json.loads(obj.pop("search_metadata"))
        obj["embedded_metadata"] = json.loads(obj["embedded_metadata"] or "{}")
        obj["file_properties"] = json.loads(obj["file_properties"] or "{}")
        objects.append(obj)

    next_offset = request.offset + request.limit
    has_more = len(rows) > request.limit
    return {
        "bucket": bucket,
        "count": len(objects),
        "objects": objects,
        "next_offset": next_offset if has_more and next_offset <= MAX_SEARCH_OFFSET else None,
    }
