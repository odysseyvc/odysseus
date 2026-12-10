"""Crash-safe atomic file persistence shared across Odysseus stores."""
from __future__ import annotations

import json
import os
import secrets
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, IO


def fsync_directory(dir_path: Path | str) -> None:
    """Best-effort fsync of a parent directory after atomic rename on POSIX."""
    if os.name == "nt":
        return
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def ensure_owned_private_dir(path: Path | str) -> Path:
    """Create a 0o700 directory and verify it is not a symlink and is owned by the current uid."""
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    st = os.lstat(target)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"Not a directory: {target}")
    if os.name != "nt":
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise PermissionError(f"Directory not owned by current user: {target}")
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
    return target


def open_exclusive(path: Path | str, *, mode: int = 0o600, overwrite: bool = False) -> IO[bytes]:
    """Open a file exclusively with O_CREAT | O_EXCL | O_NOFOLLOW so symlinks can never be followed."""
    target = Path(path)
    ensure_owned_private_dir(target.parent)
    if overwrite and os.path.lexists(target):
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing to overwrite non-regular file or symlink: {target}")
        target.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, mode)
    return os.fdopen(fd, "wb")


def atomic_write_bytes(path: Path | str, data: bytes, *, mode: int | None = None) -> None:
    """Write `data` to `path` atomically (resolving symlinks, Win32 retry, EXDEV fallback, dir fsync)."""
    raw_target = Path(path)
    target = raw_target.resolve() if raw_target.is_symlink() else raw_target
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if mode is None and os.name != "nt" and target.exists():
        try:
            existing_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            existing_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        effective_mode = mode if mode is not None else existing_mode
        if effective_mode is not None and os.name != "nt":
            os.fchmod(fd, effective_mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if os.name == "nt" and attempt < 4:
                    time.sleep(secrets.SystemRandom().uniform(0.01, 0.06))
                    continue
                raise
            except OSError as exc:
                if getattr(exc, "errno", None) in (18, 16):  # EXDEV / EBUSY
                    target.write_bytes(tmp.read_bytes())
                    tmp.unlink(missing_ok=True)
                    break
                raise
        if effective_mode is not None and os.name != "nt":
            try:
                os.chmod(target, effective_mode)
            except OSError:
                pass
        fsync_directory(target.parent)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path | str, text: str, *, mode: int | None = None, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_write_json(path: Path | str, payload: Any, *, mode: int | None = None, indent: int | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    atomic_write_text(path, text, mode=mode)
