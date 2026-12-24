"""Run sandboxed tools and copy the workspace only after Docker has stopped."""

import hashlib
import io
import json
import math
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .trace_log import TraceLog

_UID = 65534
_CONTROL_TIMEOUT = 30
_OUTPUT_LIMIT = 64 * 1024
_SNAPSHOT_LIMIT = 64 * 1024 * 1024
_FILE_LIMIT = 25000
_DEPTH_LIMIT = 64
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_PLAIN_FILE = {tarfile.REGTYPE, tarfile.AREGTYPE}


class RunnerError(RuntimeError):
    """The sandbox could not establish or maintain its integrity."""


class BudgetExceeded(RunnerError):
    """The run has exhausted its wall-clock or model-token budget."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class RunBudget:
    """A single deadline and token allowance across both adapter attempts."""

    def __init__(self, seconds: float, tokens: int):
        if not math.isfinite(seconds) or seconds <= 0 or type(tokens) is not int or tokens < 1:
            raise ValueError("seconds and tokens must be positive")
        self.deadline = time.monotonic() + seconds
        self.remaining_tokens = tokens

    def remaining_seconds(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BudgetExceeded("wall-clock budget exhausted")
        return remaining

    def output_tokens(self, prompt_tokens: int) -> int:
        if type(prompt_tokens) is not int or not 0 <= prompt_tokens < self.remaining_tokens:
            raise BudgetExceeded("insufficient token budget for the request")
        return self.remaining_tokens - prompt_tokens

    def charge(self, tokens: int) -> None:
        if type(tokens) is not int or not 0 <= tokens <= self.remaining_tokens:
            self.remaining_tokens = 0
            raise BudgetExceeded("provider token accounting exceeded the budget")
        self.remaining_tokens -= tokens

    def checkpoint(self) -> dict:
        return {"deadline": self.deadline, "remaining_tokens": self.remaining_tokens}

    def restore(self, state: dict) -> None:
        # Monotonic timestamps are comparable across processes on the same boot.
        deadline = state["deadline"]
        tokens = state["remaining_tokens"]
        if not math.isfinite(deadline) or type(tokens) is not int or tokens < 0:
            raise RunnerError("invalid checkpoint budget")
        self.deadline = min(self.deadline, deadline)
        self.remaining_tokens = min(self.remaining_tokens, tokens)


def _invoke(command, *, timeout, output_limit, payload=None):
    """Stream bounded pipes so a sandbox cannot fill host memory with output."""
    deadline = time.monotonic() + timeout
    contents = {"stdout": bytearray(), "stderr": bytearray()}
    completed = False
    try:
        environment = os.environ.copy()
        for secret in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):  # no model credential reaches the Docker CLI
            environment.pop(secret, None)
        process = subprocess.Popen(
            command,
            env=environment,
            stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise RunnerError("Docker CLI could not start") from exc
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (process.stdout, process.stderr, process.stdin):
                if stream is None:
                    continue
                os.set_blocking(stream.fileno(), False)
                event = selectors.EVENT_WRITE if stream is process.stdin else selectors.EVENT_READ
                selector.register(stream, event)
            offset = 0
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BudgetExceeded("Docker command timed out")
                for key, event in selector.select(remaining):
                    stream = key.fileobj
                    if event == selectors.EVENT_WRITE:
                        try:
                            offset += os.write(key.fd, memoryview(payload)[offset : offset + 65536])
                        except BrokenPipeError:
                            offset = len(payload)
                        except BlockingIOError:
                            continue
                        if offset == len(payload):
                            selector.unregister(stream)
                            stream.close()
                        continue
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if chunk:
                        name = "stdout" if stream is process.stdout else "stderr"
                        limit = output_limit if name == "stdout" else _OUTPUT_LIMIT
                        if len(contents[name]) + len(chunk) > limit:
                            raise RunnerError(f"Docker {name} exceeded its byte limit")
                        contents[name].extend(chunk)
                    else:
                        selector.unregister(stream)
        remaining = max(0, deadline - time.monotonic())
        status = process.wait(timeout=remaining)
        completed = True
        return status, bytes(contents["stdout"]), bytes(contents["stderr"])
    except subprocess.TimeoutExpired as exc:
        raise BudgetExceeded("Docker command timed out") from exc
    finally:
        if not completed:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        for stream in (process.stdout, process.stderr, process.stdin):
            if stream is not None:
                stream.close()


def _source_archive(source: Path, limit: int) -> bytes:
    if source.is_symlink() or not source.is_dir():
        raise RunnerError("staging requires a source directory")
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for index, path in enumerate(source.rglob("*"), start=1):
            relative = path.relative_to(source)
            if index > _FILE_LIMIT or len(relative.parts) > _DEPTH_LIMIT:
                raise RunnerError("source exceeds the file-count or directory-depth limit")
            info = archive.gettarinfo(str(path), relative.as_posix())
            if (
                info is None
                or not (info.isdir() or info.isfile())
                or info.mode & 0o7000
                or raw.tell() + info.size > limit
            ):
                raise RunnerError("source contains unsupported metadata or exceeds the size limit")
            info.uid = info.gid = _UID
            info.uname = info.gname = ""
            info.mode = 0o755 if info.isdir() else 0o644 | (info.mode & 0o111)
            if info.isfile():
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
            if raw.tell() > limit:
                raise RunnerError("source exceeds the size limit")
    if raw.tell() > limit:
        raise RunnerError("source exceeds the size limit")
    return raw.getvalue()


def _freeze_archive(raw: bytes, destination: Path, limit: int) -> None:
    """Extract regular files without following archive links or preserving ownership."""
    if destination.exists() or destination.is_symlink():
        raise RunnerError("snapshot destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".cleanroom-snapshot-", dir=destination.parent))
    seen = set()
    aliases = {}
    directories = {staging}
    extracted = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for index, info in enumerate(archive, start=1):
                relative = PurePosixPath(info.name)
                if (
                    index > _FILE_LIMIT
                    or len(relative.parts) > _DEPTH_LIMIT
                    or len(info.name) > 4096
                    or relative.is_absolute()
                    or ".." in relative.parts
                    or relative in seen
                    or not (info.isdir() or info.type in _PLAIN_FILE)
                    or info.mode & 0o7000
                ):
                    raise RunnerError("snapshot archive contains unsupported paths or metadata")
                seen.add(relative)
                for parent in (relative, *relative.parents):
                    alias = unicodedata.normalize("NFC", str(parent)).casefold()
                    if aliases.setdefault(alias, parent) != parent:
                        raise RunnerError("snapshot paths collide on a case-insensitive filesystem")
                path = staging.joinpath(*relative.parts)
                if info.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                    directories.add(path)
                else:
                    if not relative.parts or info.size < 0:
                        raise RunnerError("snapshot archive contains an invalid file")
                    extracted += info.size
                    if extracted > limit:
                        raise RunnerError("snapshot exceeds the size limit")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    directories.update(parent for parent in path.parents if parent.is_relative_to(staging))
                    with archive.extractfile(info) as stream, path.open("xb") as target:
                        shutil.copyfileobj(stream, target)
                    path.chmod(0o444 | (info.mode & 0o111))
        for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            directory.chmod(0o555)
        staging.rename(destination)
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise RunnerError("invalid snapshot archive") from exc
    finally:
        if staging.exists():
            for directory in sorted(directories, key=lambda item: len(item.parts)):
                if directory.is_dir():
                    directory.chmod(0o700)
            shutil.rmtree(staging)


class DockerRunner:
    """Run a trusted local image with a private writable Docker workspace."""

    def __init__(
        self,
        image: str,
        *,
        trace: TraceLog,
        budget: RunBudget,
        workspace: str = "/workspace",
        python: str = "/opt/venv/bin/python",
        snapshot_limit: int = _SNAPSHOT_LIMIT,
    ):
        if not image or image.startswith("-"):
            raise ValueError("a trusted, prebuilt Docker image is required")
        for path in (workspace, python):
            parsed = PurePosixPath(path)
            if not parsed.is_absolute() or len(parsed.parts) < 2 or ".." in parsed.parts:
                raise ValueError("workspace and Python must be absolute container paths")
        if type(snapshot_limit) is not int or not 10240 <= snapshot_limit <= _SNAPSHOT_LIMIT:
            raise ValueError("unsupported snapshot size limit")
        self.image = image
        self.trace = trace
        self.budget = budget
        self.workspace = workspace
        self.python = python
        self.snapshot_limit = snapshot_limit
        self.container_id = None
        self.image_id = None
        self._name = None
        self._started = False
        self._stopped = False

    @staticmethod
    def _docker(*args, timeout=_CONTROL_TIMEOUT, output_limit=_OUTPUT_LIMIT, payload=None, check=True):
        status, stdout, stderr = _invoke(
            ["docker", *args], timeout=timeout, output_limit=output_limit, payload=payload,
        )
        if check and status:
            raise RunnerError(f"Docker {args[0]} failed: {stderr.decode(errors='replace').strip()[:400]}")
        return status, stdout, stderr

    def create(self, source: Path | None = None) -> None:
        if self.container_id is not None:
            raise RunnerError("container already exists")
        lease_ends = time.time() + self.budget.remaining_seconds()
        _, image_metadata, _ = self._docker(
            # Whole Config: newer Docker omits Volumes when empty, which breaks a .Config.Volumes template.
            "image", "inspect", "--format", "{{.Id}}|{{json .Config}}", self.image,
            timeout=min(_CONTROL_TIMEOUT, self.budget.remaining_seconds()),
        )
        image_id, _, config = image_metadata.decode().strip().partition("|")
        if not image_id.startswith("sha256:") or not _CONTAINER_ID.fullmatch(image_id[7:]):
            raise RunnerError("Docker did not return a verified image ID")
        if (json.loads(config) or {}).get("Volumes"):
            raise RunnerError("sandbox images may not declare volumes")
        self.image_id = image_id
        self._name = f"cleanroom-{uuid.uuid4().hex}"
        try:
            _, raw_id, _ = self._docker(
                "create", "--name", self._name, "--pull", "never", "--init", "--no-healthcheck",
                "--label", "org.cleanroom.runner=1",
                "--network", "none", "--ipc", "none", "--log-driver", "none",
                "--user", f"{_UID}:{_UID}", "--workdir", self.workspace,
                "--env", "HOME=/tmp",
                "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
                "--pids-limit", "64", "--memory", "512m", "--memory-swap", "512m",
                "--cpus", "1", "--ulimit", "nofile=256:256",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
                "--entrypoint", self.python, self.image_id,
                "-I", "-S", "-c",
                "import sys, time; time.sleep(max(0, float(sys.argv[1]) - time.time()))",
                str(lease_ends),
                timeout=min(_CONTROL_TIMEOUT, self.budget.remaining_seconds()),
            )
            container_id = raw_id.decode().strip()
            if not _CONTAINER_ID.fullmatch(container_id):
                raise RunnerError("Docker create did not return a container ID")
            self.container_id = container_id
            if source is not None:
                payload = _source_archive(Path(source), self.snapshot_limit)
                self._docker(
                    "cp", "-", f"{container_id}:{self.workspace}", payload=payload,  # no -a: tar headers carry uid/gid 65534; -a trips a Docker 24 user:group lookup bug
                    timeout=min(_CONTROL_TIMEOUT, self.budget.remaining_seconds()),
                )
            self.trace.append("sandbox_created", container_id=container_id, image_id=self.image_id)
        except Exception:
            self.close()
            raise

    def capture_baseline(self, destination: Path) -> None:
        if self._started or self.container_id is None:
            raise RunnerError("capture the baseline from the stopped container before starting")
        digest = self._copy_snapshot(Path(destination), timeout=self.budget.remaining_seconds())
        self.trace.append("sandbox_baseline", image_id=self.image_id, archive_sha256=digest)

    def start(self) -> None:
        if self._started and not self._stopped:
            raise RunnerError("container has already started")
        if self.container_id is None:
            self.create()
        self._docker("start", self.container_id, timeout=min(_CONTROL_TIMEOUT, self.budget.remaining_seconds()))
        self._started = True
        self._stopped = False
        self.trace.append("sandbox_started", container_id=self.container_id)

    def resume(self, container_id: str) -> None:
        """Reconnect a trusted, checkpointed adapter to its running sandbox."""
        if self.container_id is not None or not _CONTAINER_ID.fullmatch(container_id):
            raise RunnerError("invalid sandbox identity in checkpoint")
        _, identity, _ = self._docker(
            "inspect", "--type", "container", "--format",
            '{{index .Config.Labels "org.cleanroom.runner"}}|{{.State.Running}}|{{.Image}}',
            container_id,
        )
        version, running, image_id = identity.decode().strip().split("|")
        if version != "1" or running != "true":
            raise RunnerError("checkpoint sandbox is not running")
        self.container_id = container_id
        self.image_id = image_id
        self._started = True

    def exec(self, argv: list[str], *, payload: bytes | None = None) -> CommandResult:
        if not self._started or self._stopped:
            raise RunnerError("Docker sandbox is not running")
        if not argv or any(not isinstance(item, str) or "\x00" in item for item in argv):
            raise RunnerError("invalid tool command")
        args = ["exec", "--workdir", self.workspace]
        if payload is not None:
            args.append("--interactive")
        try:
            status, stdout, stderr = self._docker(
                *args, self.container_id, *argv, timeout=self.budget.remaining_seconds(),
                check=False, payload=payload,
            )
        except RunnerError:
            self.stop()
            raise
        return CommandResult(status, stdout.decode(errors="replace"), stderr.decode(errors="replace"))

    def stop(self) -> None:
        if self.container_id is None or not self._started or self._stopped:
            return
        # Killing namespace PID 1 tears down every process in that namespace,
        # including processes that created a new session. Wait before any copy.
        self._docker("kill", "--signal", "KILL", self.container_id, check=False)
        _, output, _ = self._docker("wait", self.container_id)
        if not output.strip().isdigit():
            raise RunnerError("Docker wait did not return a stopped container status")
        _, state, _ = self._docker(
            "inspect", "--type", "container", "--format", "{{.State.Running}}|{{.State.Pid}}",
            self.container_id,
        )
        if state.strip() != b"false|0":
            raise RunnerError("Docker failed to clear the agent process namespace")
        self._stopped = True
        self.trace.append("sandbox_stopped", container_id=self.container_id, status=int(output))

    def _copy_snapshot(self, destination: Path, *, timeout=_CONTROL_TIMEOUT) -> str:
        _, raw, _ = self._docker(
            "cp", f"{self.container_id}:{self.workspace}/.", "-", output_limit=self.snapshot_limit,
            timeout=min(_CONTROL_TIMEOUT, timeout),
        )
        _freeze_archive(raw, destination, self.snapshot_limit)
        return hashlib.sha256(raw).hexdigest()

    def stop_and_snapshot(self, destination: Path) -> None:
        if not self._started:
            raise RunnerError("agent must run before a final snapshot")
        self.stop()
        self.trace.verify()
        digest = self._copy_snapshot(Path(destination))
        self.trace.append(
            "sandbox_snapshot", container_id=self.container_id, image_id=self.image_id,
            archive_sha256=digest,
        )

    def close(self) -> None:
        target = self.container_id or self._name
        if target is None:
            return
        status, _, stderr = self._docker("rm", "--force", "--volumes", target, check=False)
        if status and b"No such container" not in stderr and b"No such object" not in stderr:
            raise RunnerError("Docker failed to remove the sandbox")
        self.container_id = self._name = None
        self._started = self._stopped = False
