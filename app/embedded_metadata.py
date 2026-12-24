import asyncio
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from config import DATA_DIR, AppConfig
from lock import LockHoldTimeout, LockManager, LockOverloaded, LockTimeout
from logger import get_logger
from storage import read_file

log = get_logger(__name__)

_EXIFTOOL = "exiftool"
_PRLIMIT = "/usr/bin/prlimit"
_BATCH_SIZE = 32
_POLL_INTERVAL = 2
_EXTRACTION_TIMEOUT = 8.0
_MAX_TOOL_OUTPUT = 256 * 1024
_MAX_TOOL_MEMORY = 192 * 1024 * 1024
_MAX_TAG_BYTES = 16 * 1024
_READ_CHUNK_SIZE = 16 * 1024
_IGNORED_GROUPS = {"System", "ExifTool"}
_IGNORED_TAGS = {"SourceFile", "File:FileName", "File:Directory"}


class ExtractionError(ValueError):
    """The metadata reader failed or exceeded its output limit."""


async def _extract(executable: str, path: Path, timeout: float) -> str:
    process = await asyncio.create_subprocess_exec(
        _PRLIMIT,
        f"--as={_MAX_TOOL_MEMORY}",
        "--",
        executable,
        "-config",
        "",
        "-j",
        "-G1",
        "-s",
        "-e",
        "--",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output = bytearray()
        assert process.stdout is not None
        async with asyncio.timeout(timeout):
            while chunk := await process.stdout.read(_READ_CHUNK_SIZE):
                output.extend(chunk)
                if len(output) > _MAX_TOOL_OUTPUT:
                    raise ExtractionError("Metadata reader output exceeded its limit")
            return_code = await process.wait()
        if return_code != 0:
            raise ExtractionError("Metadata reader could not read this file")
        tags = json.loads(output)[0]
        encoded_tags: list[str] = []
        size = len("{}")
        for key, value in sorted(tags.items()):
            if key in _IGNORED_TAGS or key.partition(":")[0] in _IGNORED_GROUPS:
                continue
            encoded = json.dumps(
                {key: value},
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )[1:-1]
            additional = len(encoded.encode("utf-8")) + bool(encoded_tags)
            if size + additional <= _MAX_TAG_BYTES:
                encoded_tags.append(encoded)
                size += additional
        return "{" + ",".join(encoded_tags) + "}"
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                log.debug("metadata reader already exited")
            if process.stdout is not None:
                # Resume a paused pipe so wait() can reap a killed reader.
                await process.stdout.read()
            await process.wait()


async def scan_embedded_metadata(
    config: AppConfig, conn: sqlite3.Connection, locks: LockManager
) -> None:
    """Populate pending metadata rows for existing objects and new uploads."""
    executable = shutil.which(_EXIFTOOL)
    if executable is None:
        log.error("embedded metadata extraction requires ExifTool")
        return

    buckets = json.dumps(list(config.buckets))
    timeout = min(_EXTRACTION_TIMEOUT, config.lock_hold_timeout / 2)
    cursor = ("", "")
    while True:
        now = datetime.now(timezone.utc).isoformat()
        rows = conn.execute(
            """
            SELECT bucket, key, uploaded_at FROM objects
            WHERE embedded_metadata IS NULL
              AND (bucket, key) > (?, ?)
              AND bucket IN (SELECT value FROM json_each(?))
              AND (expires_at IS NULL OR expires_at >= ?)
            ORDER BY bucket, key LIMIT ?
            """,
            (*cursor, buckets, now, _BATCH_SIZE),
        ).fetchall()
        if not rows:
            cursor = ("", "")
            await asyncio.sleep(_POLL_INTERVAL)
            continue

        for bucket, key, uploaded_at in rows:
            cursor = (bucket, key)
            try:
                async with locks.read(bucket, key):
                    path = read_file(DATA_DIR, bucket, key)
                    metadata = await _extract(executable, path, timeout) if path else "{}"
            except (LockTimeout, LockHoldTimeout, LockOverloaded) as exc:
                log.debug("metadata extraction deferred", extra={"reason": type(exc).__name__})
                continue
            except (TimeoutError, OSError, TypeError, IndexError, ValueError) as exc:
                log.debug("metadata extraction skipped", extra={"reason": type(exc).__name__})
                metadata = "{}"
            with conn:
                conn.execute(
                    """
                    UPDATE objects SET embedded_metadata = ?
                    WHERE bucket = ? AND key = ? AND uploaded_at = ?
                      AND embedded_metadata IS NULL
                    """,
                    (metadata, bucket, key, uploaded_at),
                )
