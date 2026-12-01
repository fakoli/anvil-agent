"""Fail-closed private key-file reader and hermetic environment lookup."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Mapping, Optional

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class AuthFileError(ValueError):
    """A private key file failed ownership, permission, or size checks."""


def resolve_env_value(
    name: str,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[str], str]:
    """Resolve an environment variable name without logging its value."""
    if not name or not _ENV_NAME_RE.match(name):
        return None, ""
    source = env if env is not None else os.environ
    value = (source.get(name) or "").strip()
    return (value, "env") if value else (None, "")


def read_private_auth_file(path: str | os.PathLike[str], *, max_bytes: int = 4096) -> bytes:
    """Read a regular non-symlink key file that is not group- or world-accessible."""
    target = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(target), flags)
    except OSError as exc:
        raise AuthFileError(f"cannot open key file safely: {type(exc).__name__}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AuthFileError("key file must be a regular file")
        if os.name == "posix":
            if info.st_mode & 0o077:
                raise AuthFileError("key file must not be group- or world-accessible (chmod 600)")
        with os.fdopen(fd, "rb", closefd=True) as handle:
            fd = -1
            payload = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(payload) > max_bytes:
        raise AuthFileError(f"key file exceeds {max_bytes} bytes")
    return payload
