"""Verify SQLite search and catalog changes."""

import sqlite3
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).parent.parent / "app"))

from db import delete_object_meta, get_object_meta, init_db, upsert_object  # noqa: E402
from search import (  # noqa: E402
    InvalidSearchValue,
    MetadataRequest,
    SearchRequest,
    search_objects,
    update_metadata,
)

BUCKET = "library"
KEY = "audio/a%_/Tâm.wav"


def test_search_backfills_and_rebuilds(tmp_path):
    path = str(tmp_path / "objects.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE objects (
            bucket TEXT NOT NULL, key TEXT NOT NULL, content_type TEXT, size INTEGER NOT NULL,
            etag TEXT NOT NULL, uploaded_at TEXT NOT NULL, expires_at TEXT,
            PRIMARY KEY (bucket, key)
        )""")
    conn.execute(
        "INSERT INTO objects VALUES (?, ?, ?, ?, ?, ?, NULL)",
        (BUCKET, KEY, "audio/wav", 12, "etag", "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    conn = init_db(path)
    assert (
        conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'object_search'").fetchone() is None
    )
    original = get_object_meta(conn, BUCKET, KEY)
    conn.close()

    conn = init_db(path, search_enabled=True, extract_metadata=True)
    conn.execute("VACUUM")
    assert search_objects(conn, BUCKET, SearchRequest(query="tam"))["objects"][0]["key"] == KEY
    assert (
        conn.execute(
            "SELECT embedded_metadata FROM objects WHERE bucket = ? AND key = ?", (BUCKET, KEY)
        ).fetchone()[0]
        is None
    )
    assert update_metadata(conn, BUCKET, KEY, MetadataRequest(metadata={"notes": "bang"}))
    assert get_object_meta(conn, BUCKET, KEY) == original
    conn.close()

    conn = init_db(path)
    upsert_object(conn, BUCKET, "new.png", "image/png", 12, "etag", 0)
    conn.close()

    conn = init_db(path, search_enabled=True)
    assert search_objects(conn, BUCKET, SearchRequest(query="bang"))["count"] == 1
    assert search_objects(conn, BUCKET, SearchRequest(extension="png"))["count"] == 1
    conn.close()


def test_search_filters_pagination_and_catalog_changes():
    conn = init_db(":memory:", search_enabled=True)
    upsert_object(conn, BUCKET, KEY, "audio/wav; codec=pcm", 12, "etag", 0)
    upsert_object(conn, BUCKET, "audio/abx/drum.wav", "audio/wav", 12, "etag", 0)
    upsert_object(conn, BUCKET, "manual.pdf", "application/pdf", 12, "etag", 0)
    upsert_object(conn, "other", KEY, "audio/wav", 12, "etag", 0)
    metadata = {"notes": "Cinematic clank", "rating": 3, "take": None, "tags": ["metal", "drum"]}
    assert update_metadata(conn, BUCKET, KEY, MetadataRequest(metadata=metadata))

    request = SearchRequest(
        query="Cinematic CLANK",
        prefix="audio/a%_/",
        extension=".WAV",
        file_type="AUDIO",
        content_type="AUDIO/WAV",
        metadata_filters={"rating": 3, "take": None, "tags": ["metal", "drum"]},
    )
    result = search_objects(conn, BUCKET, request)
    assert result["count"] == 1
    assert result["objects"][0]["metadata"] == metadata
    assert search_objects(conn, "other", request)["count"] == 0
    assert search_objects(conn, BUCKET, SearchRequest(query="clank OR pdf"))["count"] == 0
    assert (
        search_objects(conn, BUCKET, SearchRequest(metadata_filters={"rating": "3"}))["count"] == 0
    )

    first = search_objects(conn, BUCKET, SearchRequest(limit=2))
    assert [item["key"] for item in first["objects"]] == [KEY, "audio/abx/drum.wav"]
    assert first["next_offset"] == 2
    second = search_objects(conn, BUCKET, SearchRequest(limit=2, offset=first["next_offset"]))
    assert [item["key"] for item in second["objects"]] == ["manual.pdf"]
    assert second["next_offset"] is None
    assert search_objects(conn, BUCKET, SearchRequest(offset=3))["objects"] == []

    upsert_object(conn, BUCKET, KEY, "audio/wav", 13, "new-etag", 0)
    assert search_objects(conn, BUCKET, SearchRequest(query="clank"))["count"] == 0
    with conn:
        conn.execute(
            "UPDATE objects SET expires_at = ? WHERE bucket = ? AND key = ?",
            ("2000-01-01T00:00:00+00:00", BUCKET, KEY),
        )
    assert search_objects(conn, BUCKET, SearchRequest(query="tam"))["count"] == 0
    assert not update_metadata(conn, BUCKET, KEY, MetadataRequest(metadata=metadata))
    delete_object_meta(conn, BUCKET, "manual.pdf")
    assert search_objects(conn, BUCKET, SearchRequest(query="manual"))["count"] == 0
    conn.close()


def test_search_bounds_and_input_validation():
    conn = init_db(":memory:", search_enabled=True)
    with pytest.raises(ValidationError):
        SearchRequest(limit=51)
    with pytest.raises(ValidationError):
        SearchRequest(offset=10_001)
    with pytest.raises(InvalidSearchValue, match="between 1 and 32"):
        search_objects(conn, BUCKET, SearchRequest(query='"*'))
    with pytest.raises(InvalidSearchValue, match="exceeds 16 KiB"):
        update_metadata(conn, BUCKET, KEY, MetadataRequest(metadata={"notes": "x" * 17_000}))
    conn.close()


def test_search_ranks_exact_prefix_and_substring_matches_with_filters():
    conn = init_db(":memory:", search_enabled=True)
    ranked = (
        "audio/youtube/whoosh.wav",
        "audio/youtube/ambience.wav",
        "audio/youtube/take.wav",
        "audio/youtubesfx/whooshes.wav",
        "audio/preyoutubesfx/superwhoosh.wav",
    )
    for key in (*ranked, "audio/other/whoosh.wav", "audio/youtube/creak.wav"):
        upsert_object(conn, BUCKET, key, "audio/wav", 12, "etag", 0)
    upsert_object(conn, "private", ranked[0], "audio/wav", 12, "etag", 0)
    assert update_metadata(
        conn, BUCKET, ranked[1], MetadataRequest(metadata={"description": "whoosh"})
    )
    assert update_metadata(conn, BUCKET, ranked[2], MetadataRequest(metadata={"encoder": "whoosh"}))
    with conn:
        conn.executemany(
            "UPDATE objects SET file_properties = ? WHERE bucket=? AND key=?",
            (
                ('{"duration_seconds":0.5}', BUCKET, ranked[3]),
                ('{"duration_seconds":2}', BUCKET, ranked[4]),
            ),
        )
    request = SearchRequest(query="youtube whoosh", limit=3)
    first = search_objects(conn, BUCKET, request)
    assert [row["key"] for row in first["objects"]] == list(ranked[:3])
    second = search_objects(
        conn, BUCKET, request.model_copy(update={"offset": first["next_offset"]})
    )
    assert [row["key"] for row in second["objects"]] == list(ranked[3:])
    assert second["next_offset"] is None

    filtered = search_objects(
        conn,
        BUCKET,
        SearchRequest(query="tube oosh", prefix="audio/youtubesfx/", max_duration_seconds=1),
    )
    assert [row["key"] for row in filtered["objects"]] == [ranked[3]]
    assert search_objects(conn, BUCKET, SearchRequest(query="tube oh"))["count"] == 0
    assert update_metadata(conn, BUCKET, ranked[4], MetadataRequest(metadata={"notes": "fx"}))
    mixed = search_objects(conn, BUCKET, SearchRequest(query="tube fx"))
    assert [row["key"] for row in mixed["objects"]] == [ranked[4]]
    delete_object_meta(conn, BUCKET, ranked[4])
    assert search_objects(conn, BUCKET, SearchRequest(query="tube fx"))["objects"] == []
    conn.close()


def test_search_upgrades_the_existing_word_only_index(tmp_path):
    database = str(tmp_path / "objects.db")
    conn = init_db(database)
    upsert_object(conn, BUCKET, KEY, "audio/wav", 12, "etag", 0)
    assert update_metadata(conn, BUCKET, KEY, MetadataRequest(metadata={"title": "Hardswitch"}))
    conn.execute("CREATE VIRTUAL TABLE object_search USING fts5(key,content_type,search_metadata)")
    conn.execute("INSERT INTO object_search VALUES ('stale.wav','audio/wav','oldindex')")
    conn.commit()
    conn.close()

    for _ in range(2):
        conn = init_db(database, search_enabled=True)
        assert search_objects(conn, BUCKET, SearchRequest(query="oldindex"))["count"] == 0
        [result] = search_objects(conn, BUCKET, SearchRequest(query="switch"))["objects"]
        assert result["key"] == KEY
        assert result["metadata"] == {"title": "Hardswitch"}
        assert search_objects(conn, BUCKET, SearchRequest(query="tam"))["count"] == 1
        conn.close()
