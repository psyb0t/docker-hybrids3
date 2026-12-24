import hashlib
import os
import stat
from pathlib import Path


def _safe_path(data_dir: str, bucket: str, key: str) -> Path:
    """Resolve path safely, preventing traversal attacks."""
    base = Path(data_dir).resolve() / bucket
    full = (base / key.lstrip("/")).resolve()
    try:
        full.relative_to(base)
    except ValueError:
        raise ValueError("path traversal detected")
    return full


def ensure_bucket_dir(data_dir: str, bucket: str) -> None:
    (Path(data_dir) / bucket).mkdir(parents=True, exist_ok=True)


def finalize_file(path_obj: Path) -> tuple[int, str]:
    """Hash a file already written to disk. Returns (size, etag)."""
    size = path_obj.stat().st_size
    hasher = hashlib.md5()
    with open(path_obj, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return size, hasher.hexdigest()


def write_path(data_dir: str, bucket: str, key: str) -> Path:
    """Get the write destination path, creating parent dirs."""
    path = _safe_path(data_dir, bucket, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def read_file(data_dir: str, bucket: str, key: str) -> Path | None:
    path = _safe_path(data_dir, bucket, key)
    if not path.is_file():
        return None
    return path


def object_file_missing(data_dir: str, bucket: str, key: str) -> bool:
    try:
        return not stat.S_ISREG(_safe_path(data_dir, bucket, key).stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True


def list_bucket_files(data_dir: str, bucket: str, scope: str = "") -> list[str]:
    """Return all object keys present on disk for a bucket (no tmp files)."""
    bucket_root = Path(data_dir).resolve() / bucket
    root = bucket_root / scope
    if _safe_path(data_dir, bucket, scope) != root:
        return []
    paths = root.rglob("*") if root.is_dir() else (root,)
    return [
        path.relative_to(bucket_root).as_posix()
        for path in paths
        if ".tmp." not in path.name and not path.is_symlink() and path.is_file()
    ]


def object_file_version(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(os.fspath(path))
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inspect_object_file(path: Path) -> tuple[int, str, bytes]:
    size, etag = finalize_file(path)
    with path.open("rb") as file:
        return size, etag, file.read(8192)


def delete_file(data_dir: str, bucket: str, key: str) -> bool:
    path = _safe_path(data_dir, bucket, key)
    if not path.is_file():
        return False
    path.unlink()
    # clean empty parent dirs up to bucket root
    bucket_root = Path(data_dir).resolve() / bucket
    parent = path.parent
    while parent != bucket_root:
        try:
            if not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            break
        parent = parent.parent
    return True
