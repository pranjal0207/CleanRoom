"""Harness-owned probe inputs and expectations."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from typing import Any


@dataclass(frozen=True)
class Probe:
    """One call, with an expected JSON result checked outside the worker."""

    name: str
    category: str
    module: str
    function: str
    args: tuple[Any, ...] | list[Any]
    expected: Any
    kwargs: dict[str, Any] = field(default_factory=dict)
    raises: str | None = None  # name of the exception the call must raise; expected is then None

    def __post_init__(self) -> None:
        for label in (self.name, self.category):
            if type(label) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", label):
                raise ValueError("Probe names and categories must be short identifiers")
        if type(self.module) is not str or not all(
            part.isidentifier() for part in self.module.split(".")
        ):
            raise ValueError("Probe module must be an absolute Python module name")
        if type(self.function) is not str or not self.function.isidentifier():
            raise ValueError("Probe function must be a Python identifier")
        if type(self.args) not in (tuple, list) or type(self.kwargs) is not dict:
            raise ValueError("Probe requires positional and keyword arguments")
        if self.raises is not None and (
            type(self.raises) is not str or not self.raises.isidentifier() or self.expected is not None
        ):
            raise ValueError("A raising probe names one exception and expects no value")
        _validate_json(list(self.args))
        _validate_json(self.kwargs)
        _validate_json(self.expected)


def _validate_json(value: Any) -> None:
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("JSON object keys must be strings")
        for item in value.values():
            _validate_json(item)
    elif type(value) is list:
        for item in value:
            _validate_json(item)
    elif value is not None and type(value) not in (str, bool, int, float):
        raise ValueError("Probe values must use JSON types")
    elif type(value) is float:
        json.dumps(value, allow_nan=False)


def _private_root(probe_dir: Path) -> Path:
    probe_dir = Path(probe_dir)
    info = probe_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("Probe directory must be a real directory with mode 0700")
    if info.st_uid != os.geteuid():
        raise PermissionError("Probe directory must belong to the harness UID")
    return probe_dir


def _probe_entries(root: Path):
    for path in sorted(root.iterdir()):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield path, True
            yield from _probe_entries(path)
        elif stat.S_ISREG(mode):
            yield path, False
        else:
            raise ValueError("Probe tree must contain only directories and regular files")


def _open_private_file(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("Probe file was replaced")
    return os.fdopen(fd, "rb")


def hash_probe_files(probe_dir: Path) -> str:
    """Hash relative paths, entry types and contents, including non-JSON files."""
    root = _private_root(probe_dir)
    digest = sha256()
    for path, is_dir in _probe_entries(root):
        relative = os.fsencode(path.relative_to(root).as_posix())
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(b"D" if is_dir else b"F")
        if not is_dir:
            with _open_private_file(path) as file:
                contents = sha256()
                for chunk in iter(lambda: file.read(64 * 1024), b""):
                    contents.update(chunk)
                digest.update(contents.digest())
    return digest.hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Repeated JSON key")
        result[key] = value
    return result


def _invalid_number(value):
    raise ValueError("JSON numbers must be finite")


def decode_json(payload: bytes):
    value = json.loads(
        payload.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_number,
    )
    _validate_json(value)
    return value


def encode_json(value: Any) -> bytes:
    return json.dumps(
        value, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")


def load_probes(probe_dir: Path) -> tuple[Probe, ...]:
    """Load private probe objects or arrays of probe objects from local JSON files."""
    root = _private_root(probe_dir)
    probes = []
    for path, is_dir in _probe_entries(root):
        if is_dir or path.suffix != ".json":
            continue
        with _open_private_file(path) as file:
            payload = decode_json(file.read())
        definitions = payload if type(payload) is list else [payload]
        for definition in definitions:
            if type(definition) is not dict:
                raise ValueError("Every private probe definition must be an object")
            probes.append(Probe(**definition))
    if not probes or len({probe.name for probe in probes}) != len(probes):
        raise ValueError("Private probe suite must have at least one probe and unique names")
    return tuple(probes)
