"""Capture stopped workspaces as immutable bytes and report deterministic diffs."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


class SnapshotError(ValueError):
    """The workspace could not be captured within the trusted snapshot bounds."""


@dataclass(frozen=True)
class FileRecord:
    kind: str
    mode: int
    sha256: str
    data: bytes


@dataclass(frozen=True)
class TreeSnapshot:
    files: Mapping[str, FileRecord]


@dataclass(frozen=True)
class Change:
    path: str
    before: FileRecord | None
    after: FileRecord | None

    @property
    def kind(self) -> str:
        if self.before is None:
            return "added"
        if self.after is None:
            return "deleted"
        return "modified"


def snapshot_tree(
    root: str | Path,
    *,
    max_bytes: int = 128 * 1024 * 1024,
    max_entries: int = 30_000,
) -> TreeSnapshot:
    """Capture a producer-stopped tree without following links or reopening paths."""
    if max_bytes < 0 or max_entries < 1:
        raise ValueError("snapshot limits must be positive")
    files: dict[str, FileRecord] = {}
    entries = 0
    total = 0
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

    def capture(directory: int, prefix: str, depth: int) -> None:
        nonlocal entries, total
        if depth > 64:
            raise SnapshotError(f"snapshot directory depth exceeded at {prefix!r}")
        directory_before = _identity(os.fstat(directory))
        names = []
        with os.scandir(directory) as scan:
            for entry in scan:
                entries += 1
                if entries > max_entries:
                    raise SnapshotError("snapshot entry limit exceeded")
                names.append(entry.name)
        for name in sorted(names):
            path = f"{prefix}{name}"
            if any(ord(character) < 32 or ord(character) == 127 for character in name):
                raise SnapshotError(f"unsupported snapshot path {path!r}")
            if "\\" in name or not name.isprintable():
                raise SnapshotError(f"unsupported snapshot path {path!r}")
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, directory_flags, dir_fd=directory)
                try:
                    if _identity(os.fstat(child)) != _identity(info):
                        raise SnapshotError(f"snapshot changed at {path!r}")
                    capture(child, f"{path}/", depth + 1)
                finally:
                    os.close(child)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                files[path] = FileRecord("unsafe", mode, "", b"")
                continue
            if info.st_size > max_bytes - total:
                raise SnapshotError(f"snapshot byte limit exceeded at {path!r}")
            descriptor = os.open(name, file_flags, dir_fd=directory)
            with os.fdopen(descriptor, "rb") as stream:
                if _identity(os.fstat(stream.fileno())) != _identity(info):
                    raise SnapshotError(f"snapshot changed at {path!r}")
                data = stream.read(info.st_size + 1)
                after = os.fstat(stream.fileno())
            if len(data) != info.st_size or _identity(after) != _identity(info):
                raise SnapshotError(f"snapshot changed at {path!r}")
            total += len(data)
            files[path] = FileRecord("regular", mode, hashlib.sha256(data).hexdigest(), data)
        if _identity(os.fstat(directory)) != directory_before:
            raise SnapshotError(f"snapshot directory changed at {prefix or '.'!r}")

    try:
        directory = os.open(root, directory_flags)
        try:
            capture(directory, "", 0)
        finally:
            os.close(directory)
    except OSError as exc:
        raise SnapshotError(f"cannot capture workspace: {exc}") from exc
    return TreeSnapshot(MappingProxyType(files))


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def changes_between(before: TreeSnapshot, after: TreeSnapshot) -> tuple[Change, ...]:
    return tuple(
        Change(path, before.files.get(path), after.files.get(path))
        for path in sorted(before.files.keys() | after.files.keys())
        if before.files.get(path) != after.files.get(path)
    )


def unified_diff(changes: tuple[Change, ...]) -> str:
    """Render bounded, ordered diff text while retaining full hashes in the snapshot."""
    chunks = []
    length = 0
    for change in changes:
        rendered = _render_change(change)
        length += len(rendered)
        if length > 1024 * 1024:
            chunks.append("[remaining diff omitted: display limit exceeded]\n")
            break
        chunks.append(rendered)
    return "".join(chunks)


def _render_change(change: Change) -> str:
    old = change.before
    new = change.after
    old_path = f"a/{change.path}" if old is not None else "/dev/null"
    new_path = f"b/{change.path}" if new is not None else "/dev/null"
    if any(record is not None and record.kind != "regular" for record in (old, new)):
        return f"--- {old_path}\n+++ {new_path}\n[unsafe file entry {change.kind}]\n"
    old_mode = f"{old.mode:04o}" if old else "-"
    new_mode = f"{new.mode:04o}" if new else "-"
    mode_diff = f"mode {old_mode} -> {new_mode} {change.path}\n" if old_mode != new_mode else ""
    old_data = old.data if old else b""
    new_data = new.data if new else b""
    if old_data == new_data:
        return mode_diff
    if max(len(old_data), len(new_data)) <= 64 * 1024:
        try:
            old_lines = _display_text(old_data).splitlines(keepends=True)
            new_lines = _display_text(new_data).splitlines(keepends=True)
        except UnicodeDecodeError:
            pass
        else:
            lines = difflib.unified_diff(old_lines, new_lines, fromfile=old_path, tofile=new_path)
            return mode_diff + "".join(
                line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
                for line in lines
            )
    old_hash = old.sha256 if old else "-"
    new_hash = new.sha256 if new else "-"
    return f"{mode_diff}--- {old_path}\n+++ {new_path}\n[sha256 {old_hash} -> {new_hash}]\n"


def _display_text(data: bytes) -> str:
    return "".join(
        character if character in "\n\t" or character.isprintable() else ascii(character)[1:-1]
        for character in data.decode("utf-8")
    )
