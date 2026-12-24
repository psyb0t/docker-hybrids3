import asyncio
import sqlite3
from datetime import datetime
from pathlib import Path
from posixpath import normpath
from time import monotonic

from watchfiles import Change, awatch

from config import DATA_DIR, AppConfig, BucketConfig
from db import (
    delete_bucket_object_metadata,
    delete_object_meta,
    get_all_keys,
    get_expired_objects,
    get_object_meta,
    upsert_object,
)
from logger import get_logger
from mimetype import detect as detect_mimetype
from storage import (
    delete_file,
    inspect_object_file,
    list_bucket_files,
    object_file_missing,
    object_file_version,
)

log = get_logger(__name__)

_WATCH_TIMEOUT_MS = 1000
_NANOSECONDS_PER_MICROSECOND = 1000
_MICROSECONDS_PER_SECOND = 1000000


async def cleanup_loop(config: AppConfig, conn: sqlite3.Connection) -> None:
    while True:
        await asyncio.sleep(config.cleanup_interval)
        try:
            _delete_expired_objects(conn)
        except Exception:
            log.exception("cleanup error")


def _delete_expired_objects(conn: sqlite3.Connection) -> None:
    expired = get_expired_objects(conn)
    for bucket, key in expired:
        delete_object_meta(conn, bucket, key)
        delete_file(DATA_DIR, bucket, key)
        log.info("expired", extra={"bucket": bucket, "key": key})
    if expired:
        log.info("ttl cleanup", extra={"count": len(expired)})


async def reconcile_storage_loop(config: AppConfig, conn: sqlite3.Connection) -> None:
    data_root = Path(DATA_DIR)

    def filter_event(_change: Change, path: str) -> bool:
        event_path = Path(path)
        if not event_path.is_relative_to(data_root):
            return False
        parts = event_path.relative_to(data_root).parts
        return bool(
            parts and parts[0] in config.buckets and not any(".tmp." in part for part in parts)
        )

    while True:
        next_scan = monotonic()
        try:
            async for changes in awatch(
                data_root,
                watch_filter=filter_event,
                rust_timeout=_WATCH_TIMEOUT_MS,
                yield_on_timeout=True,
                force_polling=False,
            ):
                if monotonic() >= next_scan:
                    for bucket in config.buckets.values():
                        await _reconcile_bucket(conn, bucket)
                    next_scan = monotonic() + config.reconcile_interval
                    continue
                paths = {Path(path).relative_to(data_root) for _, path in changes}
                for path in sorted(paths):
                    if any(parent in paths for parent in path.parents):
                        continue
                    bucket_name, *parts = path.parts
                    await _reconcile_bucket(conn, config.buckets[bucket_name], "/".join(parts))
        except (OSError, RuntimeError):
            log.exception("storage watch failed, using scheduled reconciliation")
            for bucket in config.buckets.values():
                await _reconcile_bucket(conn, bucket)
            await asyncio.sleep(config.reconcile_interval)


async def _reconcile_bucket(
    conn: sqlite3.Connection, config: BucketConfig, scope: str = ""
) -> None:
    try:
        await _reconcile_scope(conn, config, scope)
    except (OSError, ValueError, sqlite3.Error):
        log.exception(
            "storage reconciliation failed", extra={"bucket": config.name, "scope": scope}
        )


async def _reconcile_scope(conn: sqlite3.Connection, config: BucketConfig, scope: str) -> None:
    bucket = config.name
    bucket_root = Path(DATA_DIR) / bucket
    if not bucket_root.is_dir():
        return
    on_disk = set(await asyncio.to_thread(list_bucket_files, DATA_DIR, bucket, scope))
    if not bucket_root.is_dir():
        return

    # Keep catalog changes on the event loop and recheck omissions in the scan.
    known = get_all_keys(conn, bucket, scope)
    missing = [key for key in known - on_disk if object_file_missing(DATA_DIR, bucket, key)]
    if missing:
        delete_bucket_object_metadata(conn, bucket, missing)
    # A legacy key with redundant path segments can refer to the same file.
    alias_candidates = get_all_keys(conn, bucket) if scope and on_disk - known else known
    aliases = {
        canonical for key in alias_candidates if (canonical := normpath(key.lstrip("/"))) != key
    }
    updated = 0
    for key in sorted(on_disk - aliases):
        try:
            updated += await _register_file(conn, config, key)
        except (FileNotFoundError, NotADirectoryError):
            log.debug("file moved during reconciliation", extra={"bucket": bucket, "key": key})
        except OSError:
            log.warning(
                "file could not be indexed", exc_info=True, extra={"bucket": bucket, "key": key}
            )
    if missing or updated:
        log.info(
            "storage reconciled",
            extra={
                "bucket": bucket,
                "missing_objects": len(missing),
                "indexed_objects": updated,
            },
        )


async def _register_file(conn: sqlite3.Connection, config: BucketConfig, key: str) -> bool:
    bucket = config.name
    path = Path(DATA_DIR) / bucket / key
    if path.resolve() != path:
        return False
    version = object_file_version(path)
    *_, change_time_ns = version
    meta = get_object_meta(conn, bucket, key)
    if meta is not None:
        uploaded_us = round(
            datetime.fromisoformat(meta["uploaded_at"]).timestamp() * _MICROSECONDS_PER_SECOND
        )
        if change_time_ns // _NANOSECONDS_PER_MICROSECOND <= uploaded_us:
            return False

    size, etag, sample = await asyncio.to_thread(inspect_object_file, path)
    if object_file_version(path) != version or get_object_meta(conn, bucket, key) != meta:
        return False
    if meta is not None and meta["etag"] == etag:
        return False
    content_type = detect_mimetype(key, sample)
    upsert_object(conn, bucket, key, content_type, size, etag, config.ttl_seconds)
    return True
