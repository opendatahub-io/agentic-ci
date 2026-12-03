"""Filesystem helpers for paths an untrusted agent can reach.

The agent can write the workdir, so any host-side operation on a path
below the workdir must not follow a symlink the agent planted at a
directory component: on the Podman backend an absolute symlink resolves
on the host when the host follows it, which would turn a cleanup inside
the workdir into a read or deletion outside it.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePath

__all__ = ["loggable", "rename_sibling", "safe_parts", "unlink_parts", "unlink_under"]

# Opening a directory O_RDONLY needs read permission, which the agent can
# remove from a workdir directory (mode 0300) even though unlinking needs
# only write and execute. O_PATH (Linux) and O_SEARCH (Darwin) open a
# directory for traversal without read permission; where neither exists,
# O_RDONLY keeps the usual behavior.
_O_PATH = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))


def loggable(path: str | Path) -> str:
    """Return *path* safe for logs, with unencodable characters escaped."""
    return str(path).encode("utf-8", "backslashreplace").decode("utf-8")


def safe_parts(relative: str | Path) -> tuple[str, ...] | None:
    """Return the components of *relative* if it stays under its base.

    Absolute paths and paths that traverse upwards (``..``) are rejected
    with ``None``; ``.`` components are dropped.
    """
    pure = PurePath(relative)
    if pure.is_absolute():
        return None
    parts = tuple(part for part in pure.parts if part != ".")
    if not parts or ".." in parts:
        return None
    # A NUL byte cannot appear in a path component, and os.open would raise
    # ValueError for it, which is not an OSError.
    if any("\x00" in part for part in parts):
        return None
    return parts


def unlink_parts(base: str | Path, parts: tuple[str, ...]) -> str | None:
    """Unlink the pre-validated *parts* below *base*.

    Every directory component is opened with ``O_NOFOLLOW`` and the final
    name is unlinked relative to the last descriptor, so a symlink
    planted at a directory inside the workdir cannot redirect the
    deletion outside *base*. *base* itself is caller-chosen and followed
    normally. Unlinking never follows a symlink at the final name.
    Callers pass components from :func:`safe_parts`.

    Returns ``None`` when the file is gone (including when it never
    existed), or a short reason why it could not be cleared. Never
    raises, so callers can distrust the path on failure.
    """
    flags = _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    # Only the current directory descriptor stays open: each parent is
    # closed once its child opens, so a deep path does not accumulate
    # descriptors.
    fd: int | None = None
    try:
        fd = os.open(base, _O_PATH | os.O_DIRECTORY)
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.unlink(parts[-1], dir_fd=fd)
        return None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        # ValueError covers names the filesystem cannot encode (a lone
        # surrogate, say), which are not OSError.
        return f"{type(exc).__name__}: {exc}"
    finally:
        if fd is not None:
            os.close(fd)


def unlink_under(base: str | Path, relative: str | Path) -> str | None:
    """Unlink ``base/relative`` without following symlinks in *relative*.

    Like :func:`unlink_parts`, with the relative path validated by
    :func:`safe_parts` first; an absolute or traversing path is refused
    with a reason instead of being removed.
    """
    parts = safe_parts(relative)
    if parts is None:
        return "unsafe relative path"
    return unlink_parts(base, parts)


def rename_sibling(base: str | Path, relative: str | Path, new_name: str) -> str | None:
    """Rename ``base/relative`` to the sibling *new_name*, following no symlinks.

    Like :func:`unlink_parts`, every directory component of *relative* is
    opened with ``O_NOFOLLOW`` and both rename ends run relative to the
    last descriptor, so a symlink planted at a directory inside the workdir
    cannot move the rename outside *base*. *new_name* must be a single safe
    component. Returns ``None`` on success, or a short reason; never raises.
    """
    parts = safe_parts(relative)
    if parts is None:
        return "unsafe relative path"
    if new_name in (".", "..") or "/" in new_name or "\x00" in new_name:
        return "unsafe name"
    flags = _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd: int | None = None
    try:
        fd = os.open(base, _O_PATH | os.O_DIRECTORY)
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.rename(parts[-1], new_name, src_dir_fd=fd, dst_dir_fd=fd)
        return None
    except FileNotFoundError:
        return "not found"
    except (OSError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        if fd is not None:
            os.close(fd)
