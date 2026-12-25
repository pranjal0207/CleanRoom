"""Host-owned JSONL trace with sequence and hash-chain verification."""

import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path
from types import MappingProxyType

GENESIS = "0" * 64
MAX_TRACE_BYTES = 64 * 1024 * 1024


class TraceIntegrityError(RuntimeError):
    """The trace is missing, malformed or has diverged from its anchor."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(child) for child in value)
    return value


class TraceLog:
    """Append and fsync complete events from a single trusted host writer."""

    def __init__(self, path: Path, expected_head: str | None = None):
        self.path = Path(path).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._open() as stream:
            info = os.fstat(stream.fileno())
            self._identity = (info.st_dev, info.st_ino)
            self._sequence, self.head = self._read(stream)
        # A fresh reader trusts whatever chain is on disk, so a shortened or consistently
        # rewritten log looks valid. A head saved elsewhere closes that.
        if expected_head is not None and self.head != expected_head:
            raise TraceIntegrityError("trace disagrees with checkpoint")

    def _open(self):
        try:
            fd = os.open(self.path, os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise TraceIntegrityError("trace could not be opened") from exc
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or identity != getattr(self, "_identity", identity)
        ):
            os.close(fd)
            raise TraceIntegrityError("trace is not a dedicated host-owned regular file")
        return os.fdopen(fd, "r+b")

    @staticmethod
    def _read(stream, events=None):
        if os.fstat(stream.fileno()).st_size > MAX_TRACE_BYTES:
            raise TraceIntegrityError("trace exceeds size limit")
        head = GENESIS
        sequence = 0
        for sequence, line in enumerate(stream, start=1):
            try:
                entry = json.loads(line)
                digest = entry.pop("hash")
                if (
                    digest != hashlib.sha256(_json(entry)).hexdigest()
                    or entry["sequence"] != sequence
                    or entry["previous"] != head
                    or not isinstance(entry["event"], str)
                    or not isinstance(entry["fields"], dict)
                    or _json({**entry, "hash": digest}) + b"\n" != line
                ):
                    raise ValueError
                if events is not None:
                    events.append(_freeze({**entry, "hash": digest}))
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                raise TraceIntegrityError(f"invalid trace event {sequence}") from exc
            head = digest
        return sequence, head

    def _verified(self, *, expected_head=None, events=None):
        with self._open() as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            sequence, head = self._read(stream, events=events)
        if (sequence, head) != (self._sequence, self.head):
            raise TraceIntegrityError("trace changed outside this writer")
        if expected_head is not None and head != expected_head:
            raise TraceIntegrityError("trace disagrees with checkpoint")
        return head

    def verify(self, expected_head: str | None = None) -> str:
        """Check the persisted chain against this writer and optional checkpoint."""
        return self._verified(expected_head=expected_head)

    def verified_events(self) -> tuple:
        """Return a recursively immutable transcript anchored to the current head."""
        events = []
        self._verified(events=events)
        return tuple(events)

    def append(self, event: str, **fields) -> str:
        if not isinstance(event, str):
            raise TypeError("event must be a string")
        with self._open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            if self._read(stream) != (self._sequence, self.head):
                raise TraceIntegrityError("trace changed outside this writer")
            entry = {
                "event": event,
                "fields": fields,
                "previous": self.head,
                "sequence": self._sequence + 1,
            }
            digest = hashlib.sha256(_json(entry)).hexdigest()
            line = _json({**entry, "hash": digest}) + b"\n"
            if stream.tell() + len(line) > MAX_TRACE_BYTES:
                raise TraceIntegrityError("trace exceeds size limit")
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
            self._sequence += 1
            self.head = digest
        return digest
