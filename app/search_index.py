import sqlite3

_WORD_INDEX = "object_search"
_SUBSTRING_INDEX = "object_search_substrings"
_INDEXES = (_WORD_INDEX, _SUBSTRING_INDEX)
_INDEX_COLUMNS = "filename, key, description, search_metadata, content_type"
_SCHEMA_OBJECTS = (*_INDEXES, "object_search_ids", "object_search_documents")


def _drop_search_index(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS object_search_insert")
    conn.execute("DROP TRIGGER IF EXISTS object_search_update")
    conn.execute("DROP TRIGGER IF EXISTS object_search_delete")
    for index in _INDEXES:
        conn.execute(f"DROP TABLE IF EXISTS {index}")
    conn.execute("DROP VIEW IF EXISTS object_search_documents")
    conn.execute("DROP TABLE IF EXISTS object_search_ids")


def init_search_index(conn: sqlite3.Connection, enabled: bool) -> None:
    """Rebuild the derived indexes once when upgrading from a word-only catalog."""
    with conn:
        conn.execute("BEGIN")
        if not enabled:
            _drop_search_index(conn)
            return

        schema = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN (?, ?, ?, ?)",
                _SCHEMA_OBJECTS,
            )
        }
        word_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({_WORD_INDEX})")}
        if schema == set(_SCHEMA_OBJECTS) and word_columns == set(_INDEX_COLUMNS.split(", ")):
            return

        _drop_search_index(conn)
        _create_search_index(conn)


def _create_search_index(conn: sqlite3.Connection) -> None:
    # An explicit integer primary key survives VACUUM on the object database.
    conn.execute("""
        CREATE TABLE object_search_ids (
            id INTEGER PRIMARY KEY,
            bucket TEXT NOT NULL,
            key TEXT NOT NULL,
            UNIQUE (bucket, key)
        )
    """)
    # Quote the object key as JSON before splitting it into path components.
    conn.execute("""
        CREATE VIEW object_search_documents AS
        SELECT ids.id, o.bucket, o.key, o.content_type,
               json_extract('[' || replace(json_quote(o.key), '/', '","') || ']', '$[#-1]')
                   AS filename,
               o.search_metadata || ' ' || coalesce(o.embedded_metadata, '') AS search_metadata,
               coalesce((
                   SELECT group_concat(value, ' ')
                   FROM (
                       SELECT key, value, type FROM json_each(o.search_metadata)
                       UNION ALL
                       SELECT key, value, type FROM json_each(o.embedded_metadata)
                   )
                   WHERE type IN ('text', 'array')
                     AND (
                         lower(key) IN ('title', 'keywords', 'tags', 'notes', 'category')
                         OR lower(key) GLOB '*title'
                         OR lower(key) GLOB '*description*'
                         OR lower(key) GLOB '*keywords'
                     )
               ), '') AS description
        FROM objects AS o JOIN object_search_ids AS ids USING (bucket, key)
    """)
    conn.execute(f"""
        CREATE VIRTUAL TABLE {_WORD_INDEX}
        USING fts5({_INDEX_COLUMNS}, tokenize='unicode61', prefix='3 4')
    """)
    conn.execute(f"""
        CREATE VIRTUAL TABLE {_SUBSTRING_INDEX}
        USING fts5({_INDEX_COLUMNS}, tokenize='trigram')
    """)
    conn.execute("INSERT INTO object_search_ids(bucket, key) SELECT bucket, key FROM objects")
    for index in _INDEXES:
        conn.execute(f"""
            INSERT INTO {index}(rowid, {_INDEX_COLUMNS})
            SELECT id, {_INDEX_COLUMNS} FROM object_search_documents
        """)

    insert = "\n".join(f"""
        INSERT INTO {index}(rowid, {_INDEX_COLUMNS})
        SELECT id, {_INDEX_COLUMNS} FROM object_search_documents
        WHERE bucket = new.bucket AND key = new.key;
        """ for index in _INDEXES)
    delete = "\n".join(f"""
        DELETE FROM {index} WHERE rowid = (
            SELECT id FROM object_search_ids WHERE bucket = old.bucket AND key = old.key
        );
        """ for index in _INDEXES)
    conn.execute(f"""
        CREATE TRIGGER object_search_insert AFTER INSERT ON objects BEGIN
            INSERT INTO object_search_ids(bucket, key) VALUES (new.bucket, new.key);
            {insert}
        END
    """)
    conn.execute(f"""
        CREATE TRIGGER object_search_update
        AFTER UPDATE OF content_type, search_metadata, embedded_metadata ON objects
        WHEN new.content_type IS NOT old.content_type
          OR new.search_metadata IS NOT old.search_metadata
          OR new.embedded_metadata IS NOT old.embedded_metadata
        BEGIN
            {delete}
            {insert}
        END
    """)
    conn.execute(f"""
        CREATE TRIGGER object_search_delete AFTER DELETE ON objects BEGIN
            {delete}
            DELETE FROM object_search_ids WHERE bucket = old.bucket AND key = old.key;
        END
    """)
