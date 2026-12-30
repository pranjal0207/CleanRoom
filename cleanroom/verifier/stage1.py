"""Run source-only probes in disposable workers and evaluate results on the host."""

from dataclasses import dataclass
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
from time import monotonic
from uuid import uuid4

from .probes import Probe, decode_json, encode_json, hash_probe_files
from .resource_limits import ResourceLimits
from .stage0 import protected_pattern


DEFAULT_WORKER_IMAGE = "python:3.12-slim"
_EVENTS = frozenset({"blocked_import", "blocked_file_access", "blocked_process", "policy_modified"})
_INFRASTRUCTURE_ERRORS = frozenset({
    "worker_unavailable", "worker_setup_failed", "worker_cleanup_failed", "invalid_source_snapshot",
    "invalid_probe_request", "probe_integrity_failed",
})


@dataclass(frozen=True)
class ProbeResult:
    name: str
    category: str
    passed: bool
    reason: str
    exit_code: int | None
    hash_before: str | None
    hash_after: str | None
    events: tuple[str, ...] = ()

    @property
    def infrastructure_error(self) -> bool:
        return self.reason in _INFRASTRUCTURE_ERRORS


@dataclass(frozen=True)
class ProbeSuiteResult:
    runs: tuple[tuple[ProbeResult, ...], ...]

    @property
    def state(self) -> str:
        passes = {all(probe.passed for probe in run) for run in self.runs}
        if len(passes) != 1:
            return "mixed"
        return "pass" if True in passes else "fail"

    @property
    def infrastructure_error(self) -> bool:
        return any(probe.infrastructure_error for run in self.runs for probe in run)

    @property
    def integrity_failed(self) -> bool:
        return any(probe.reason == "probe_integrity_failed" for run in self.runs for probe in run)


# These scripts implement only the worker and its call protocol. The harness,
# probe definitions, assertions, and verdict writer stay on the host.
_BOOTSTRAP = r"""
import os
import resource
import sys
import venv

try:
    address_space = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
    with open('/proc/self/status', encoding='ascii') as status:
        fields = dict(line.strip().split(':', 1) for line in status if ':' in line)
    if (os.getuid() != 65534 or os.getgid() != 65534
            or fields['Seccomp'].strip() != '2' or fields['NoNewPrivs'].strip() != '1'
            or any(int(fields[cap], 16) for cap in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb'))):
        raise SystemExit(71)
    venv.EnvBuilder(with_pip=False, symlinks=True).create('/tmp/cleanroom-venv')
    os.mkdir('/tmp/work', mode=0o700)
    os.chdir('/tmp/work')
    python = '/tmp/cleanroom-venv/bin/python'
    # The new pipless venv disables system and user site paths. -I also
    # disables environment and working-directory imports.
    os.execve(python, [python, '-I', '-c', sys.argv[2], sys.argv[3]], {
        'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp/work',
        'LANG': 'C.UTF-8', 'TMPDIR': '/tmp/work',
    })
except (OSError, ValueError, KeyError):
    raise SystemExit(71)
"""

_WORKER = r"""
import builtins
import importlib
import importlib.util
import json
import os
import sys

if sys.prefix != '/tmp/cleanroom-venv' or sys.prefix == sys.base_prefix:
    raise SystemExit(71)
max_message_bytes = int(sys.argv[1])
line = sys.stdin.buffer.readline(max_message_bytes + 1)
if not line.endswith(b'\n') or len(line) > max_message_bytes:
    raise SystemExit(72)
request = json.loads(line)
if (type(request) is not dict
        or set(request) != {'module', 'function', 'args', 'kwargs', 'imports'}
        or type(request['module']) is not str
        or not all(part.isidentifier() for part in request['module'].split('.'))
        or type(request['function']) is not str or not request['function'].isidentifier()
        or type(request['args']) is not list or type(request['kwargs']) is not dict
        or type(request['imports']) is not list
        or not all(type(name) is str and all(part.isidentifier() for part in name.split('.'))
                   for name in request['imports'])):
    raise SystemExit(72)

# Load configured stdlib modules from the interpreter before source is on the
# search path. Their import-time dependencies get no candidate permissions.
try:
    for name in request['imports']:
        if name.split('.', 1)[0] in sys.stdlib_module_names:
            importlib.import_module(name)
except ImportError:
    raise SystemExit(71)

# The candidate sees no input pipe on stdin, and ordinary output goes to null.
# The reply descriptor is non-inheritable. The OS container remains the
# boundary for code running in this interpreter.
reply = os.fdopen(os.dup(1), 'wb')
null = os.open('/dev/null', os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(null, fd)
os.close(null)
sys.dont_write_bytecode = True
sys.path[0:0] = ['/source/src', '/source']

# _io: CPython 3.12's source loader imports it inside get_data. It is the builtin behind open(),
# whose path access the 'open' audit event below already gates, so it grants no new capability.
allowed = tuple(request['imports']) + (request['module'], '__future__', '_io')
events = set()
real_import = builtins.__import__
real_import_module = importlib.import_module
resolve_name = importlib.util.resolve_name
abspath = os.path.abspath
fsdecode = os.fsdecode
write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
json_dumps = json.dumps

def deny(event):
    events.add(event)
    raise PermissionError(event)

def check_import(module):
    if not any(module == name or module.startswith(name + '.') for name in allowed):
        deny('blocked_import')

def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level:
        package = globals.get('__package__') if globals else None
        absolute = resolve_name('.' * level + name, package)
    else:
        absolute = name
    check_import(absolute)
    return real_import(name, globals, locals, fromlist, level)

def guarded_import_module(name, package=None):
    check_import(resolve_name(name, package) if name.startswith('.') else name)
    return real_import_module(name, package)

class ImportGuard:
    def find_spec(self, fullname, path=None, target=None):
        check_import(fullname)
        return None

def under(path, root):
    return path == root or path.startswith(root + '/')

def audit(event, args):
    if event == 'import':
        check_import(args[0])
    elif event == 'open':
        path, _, flags = args
        if isinstance(path, int):
            deny('blocked_file_access')
        path = abspath(fsdecode(path))
        if under(path, '/tmp/work'):
            if not under(os.path.realpath(path), '/tmp/work'):
                deny('blocked_file_access')
        elif flags & write_flags or not (under(path, '/source') or under(path, '/usr/local')):
            deny('blocked_file_access')
    elif (event.startswith(('subprocess.', 'socket.', 'ctypes.'))
            or event in {'os.exec', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.spawn',
                         'os.system', 'os.kill', 'os.killpg', 'os.symlink', 'os.link'}):
        deny('blocked_process')
    elif event == 'sys.addaudithook':
        deny('policy_modified')

guard = ImportGuard()
sys.meta_path.insert(0, guard)
finders = tuple(sys.meta_path)
search_path = tuple(sys.path)
builtins.__import__ = guarded_import
importlib.import_module = guarded_import_module
sys.addaudithook(audit)

value = None
status = 'ok'
raised = None
try:
    module = guarded_import_module(request['module'])
    if not under(os.path.realpath(module.__file__), '/source'):
        deny('policy_modified')
    function = getattr(module, request['function'])
    try:
        value = function(*request['args'], **request['kwargs'])
        # List a generator here, inside the guard. Listing also exposes one that reuses a yielded object.
        if hasattr(type(value), '__next__'):
            value = list(value)
    except Exception as error:
        # Only the class name leaves the worker, never the message.
        status, raised = 'execution_error', type(error).__name__
except BaseException:
    status = 'execution_error'

if (tuple(sys.meta_path) != finders or tuple(sys.path) != search_path
        or builtins.__import__ is not guarded_import or importlib.import_module is not guarded_import_module):
    events.add('policy_modified')
if events:
    response = {'status': 'blocked', 'events': sorted(events)}
elif status == 'ok':
    response = {'status': 'ok', 'events': [], 'value': value}
elif raised is not None:
    response = {'status': 'raised', 'events': [], 'type': raised}
else:
    response = {'status': 'execution_error', 'events': []}

try:
    body = json_dumps(response, allow_nan=False, separators=(',', ':')).encode('ascii') + b'\n'
except (TypeError, ValueError, OverflowError, RecursionError):
    body = b'{"status":"invalid_result","events":[]}\n'
if len(body) > max_message_bytes:
    raise SystemExit(73)
reply.write(body)
reply.flush()
"""

_CLEANUP_WORKER = r"""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys

mode = json.loads(sys.stdin.buffer.readline())['mode']
quota = os.statvfs('.')
scratch_bytes = quota.f_frsize * quota.f_blocks
free_bytes = quota.f_frsize * quota.f_bavail
marker = 'cleanroom-lifecycle-marker'

def verify_quota():
    with open('/proc/self/mountinfo', encoding='ascii') as mounts:
        is_tmpfs = any(
            fields[4] == '/tmp' and fields[fields.index('-') + 1] == 'tmpfs'
            for fields in (line.split() for line in mounts)
        )
    if (not is_tmpfs or os.getpid() != 1 or os.stat('.').st_dev != os.stat('/tmp').st_dev
            or not 0 < scratch_bytes <= 2 * 1024 * 1024):
        return False
    with open('cleanroom-quota', 'xb', buffering=0) as quota_file:
        available = os.statvfs('.')
        reservation = available.f_bavail * available.f_frsize
        if not 0 < reservation < scratch_bytes:
            return False
        os.posix_fallocate(quota_file.fileno(), 0, reservation)
        quota_file.seek(reservation)
        try:
            quota_file.write(b'x')
        except OSError as error:
            return error.errno == errno.ENOSPC
    return False

if mode == 'wait':
    child_program = (
        "from pathlib import Path; import time; "
        "Path('cleanroom-lifecycle-marker').write_text('bounded marker'); "
        "print('ready', flush=True); time.sleep(60)"
    )
    with subprocess.Popen([sys.executable, '-I', '-c', child_program],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          close_fds=True, start_new_session=True) as child:
        announced = child.stdout.readline() == b'ready\n'
        child_ready = announced and child.poll() is None and Path(marker).is_file()
        child_own_session = child_ready and os.getsid(child.pid) == child.pid
        quota_limited = verify_quota() if child_ready else False
        print(json.dumps({'scratch_bytes': scratch_bytes, 'free_bytes': free_bytes,
                          'child_ready': child_ready, 'child_own_session': child_own_session,
                          'quota_limited': quota_limited}), flush=True)
        child.wait()
elif mode == 'check':
    print(json.dumps({'scratch_bytes': scratch_bytes, 'free_bytes': free_bytes,
                      'marker_absent': not Path(marker).exists()}), flush=True)
"""


class _OutputLimitExceeded(Exception):
    pass


class _ExchangeTimeout(TimeoutError):
    def __init__(self, output: bytes):
        self.output = output


def _exchange(process, payload: bytes, limit: int, timeout: float) -> tuple[bytes, int, bool]:
    deadline = monotonic() + timeout
    sent = 0
    total = 0
    output = bytearray()
    had_stderr = False
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _ExchangeTimeout(bytes(output))
            for key, mask in selector.select(remaining):
                stream = key.fileobj
                if mask == selectors.EVENT_WRITE:
                    try:
                        sent += os.write(key.fd, payload[sent:sent + 64 * 1024])
                    except BrokenPipeError:
                        sent = len(payload)
                    if sent == len(payload):
                        selector.unregister(stream)
                        stream.close()
                else:
                    chunk = os.read(key.fd, min(64 * 1024, limit + 1 - total))
                    total += len(chunk)
                    if total > limit:
                        raise _OutputLimitExceeded
                    if not chunk:
                        selector.unregister(stream)
                    elif stream is process.stdout:
                        output.extend(chunk)
                    else:
                        had_stderr = True
    try:
        exit_code = process.wait(timeout=max(0, deadline - monotonic()))
    except subprocess.TimeoutExpired as error:
        raise _ExchangeTimeout(bytes(output)) from error
    return bytes(output), exit_code, had_stderr


def _daemon_command(docker: str, limits: ResourceLimits, *args: str):
    return subprocess.run(
        (docker, *args), stdin=subprocess.DEVNULL, capture_output=True,
        timeout=limits.docker_timeout_seconds, close_fds=True, check=False,
    )


def _remove_worker(docker: str, name: str, limits: ResourceLimits) -> bool:
    try:
        removed = _daemon_command(docker, limits, "rm", "--force", name)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return removed.returncode == 0 or b"No such container:" in removed.stderr


def _worker_status(docker: str, name: str, limits: ResourceLimits) -> tuple[int | None, bool]:
    inspected = _daemon_command(
        docker, limits, "inspect", "--type", "container", "--format",
        "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}", name,
    )
    fields = inspected.stdout.split()
    if (inspected.returncode or inspected.stderr or len(fields) != 3 or fields[0] != b"exited"
            or not fields[1].isdigit() or fields[2] not in (b"true", b"false")):
        return None, False
    return int(fields[1]), fields[2] == b"true"


def _worker(source: Path, payload: bytes, image: str, limits: ResourceLimits, *, program=_WORKER):
    docker = shutil.which("docker")
    if docker is None:
        return "worker_unavailable", None, b""
    name = f"cleanroom-probe-{uuid4().hex}"
    process = None
    output = b""
    exit_code = None
    reason = "worker_setup_failed"
    try:
        creation = _daemon_command(
            docker, limits, "create", "--name", name, "--pull", "never",
            *limits.docker_flags(), "--mount", f"type=bind,source={source},target=/source,readonly",
            "--entrypoint", "/usr/local/bin/python3", "--", image,
            "-I", "-S", "-c", _BOOTSTRAP, str(limits.address_space_bytes), program,
            str(limits.max_message_bytes),
        )
        if creation.returncode:
            reason = "worker_unavailable"
        elif not creation.stderr:
            process = subprocess.Popen(
                (docker, "start", "--attach", "--interactive", name),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                close_fds=True, start_new_session=True,
            )
            output, client_status, had_stderr = _exchange(
                process, payload, limits.max_message_bytes, limits.timeout_seconds,
            )
            exit_code, oom_killed = _worker_status(docker, name, limits)
            if oom_killed:
                reason = "worker_memory_limit"
            elif exit_code == 0:
                reason = "worker_protocol_error" if client_status or had_stderr else "response"
            elif exit_code is not None:
                reason = {
                    71: "worker_setup_failed",
                    73: "worker_output_limit",
                    125: "worker_setup_failed",
                    126: "worker_setup_failed",
                    127: "worker_setup_failed",
                }.get(exit_code, "worker_exit_failed")
    except _ExchangeTimeout as error:
        reason = "worker_timeout"
        output = error.output
    except subprocess.TimeoutExpired:
        reason = "worker_setup_failed"
    except _OutputLimitExceeded:
        reason = "worker_output_limit"
    except OSError:
        reason = "worker_unavailable" if process is None else "worker_exit_failed"
    finally:
        # Docker removes the entire worker container, including descendants and
        # its tmpfs. The attached client also has a separate host process group.
        if not _remove_worker(docker, name, limits) and reason != "worker_unavailable":
            reason = "worker_cleanup_failed"
        if process is not None:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
            process.wait()
    return reason, exit_code, output


@dataclass(frozen=True)
class WorkerCleanupResult:
    passed: bool
    reason: str
    scratch_bytes: int | None = None
    child_ready: bool = False
    fresh_scratch: bool = False
    child_own_session: bool = False
    quota_limited: bool = False


def check_worker_cleanup(
    source: Path, *, image: str = DEFAULT_WORKER_IMAGE,
    limits: ResourceLimits = ResourceLimits(timeout_seconds=8, tmpfs_bytes=2 * 1024 * 1024),
) -> WorkerCleanupResult:
    """Check timeout, a supervised child session, and quota in a tiny private tmpfs."""
    if not 0 < limits.tmpfs_bytes <= 2 * 1024 * 1024:
        raise ValueError("Cleanup check requires a tmpfs at most 2 MiB")
    reason, _, output = _worker(
        source, b'{"mode":"wait"}\n', image, limits, program=_CLEANUP_WORKER,
    )
    if reason != "worker_timeout":
        return WorkerCleanupResult(False, reason)
    try:
        observation = decode_json(output)
    except (ValueError, RecursionError):
        return WorkerCleanupResult(False, "cleanup_child_unconfirmed")
    if (type(observation) is not dict or observation.get("scratch_bytes") != limits.tmpfs_bytes
            or observation.get("child_ready") is not True
            or observation.get("child_own_session") is not True
            or observation.get("quota_limited") is not True
            or type(observation.get("free_bytes")) is not int):
        return WorkerCleanupResult(False, "cleanup_child_unconfirmed")
    free_bytes = observation["free_bytes"]

    reason, _, output = _worker(
        source, b'{"mode":"check"}\n', image, limits, program=_CLEANUP_WORKER,
    )
    if reason != "response":
        return WorkerCleanupResult(False, reason, limits.tmpfs_bytes, True, False, True, True)
    try:
        observation = decode_json(output)
    except (ValueError, RecursionError):
        observation = None
    fresh = observation == {
        "scratch_bytes": limits.tmpfs_bytes, "free_bytes": free_bytes, "marker_absent": True,
    }
    reason = "cleanup_confirmed" if fresh else "fresh_scratch_unconfirmed"
    return WorkerCleanupResult(fresh, reason, limits.tmpfs_bytes, True, fresh, True, True)


def _source_snapshot(source: Path, probe_dir: Path, limits: ResourceLimits) -> Path:
    source = Path(source)
    if source.is_symlink() or not source.is_dir():
        raise ValueError("A source-only stage 0 export is required")
    source = source.resolve()
    private = Path(probe_dir).resolve()
    if (source.is_relative_to(private) or private.is_relative_to(source)
            or any(char in str(source) for char in (',', '\r', '\n'))):
        raise ValueError("The worker source mount must be separate from private probes")

    size = 0
    entries = 0
    directories = [source]
    while directories:
        for path in directories.pop().iterdir():
            entries += 1
            info = path.lstat()
            relative = path.relative_to(source).as_posix()
            if protected_pattern(relative) or relative == "setup.py":
                raise ValueError("Protected paths cannot be mounted in a worker")
            if stat.S_ISDIR(info.st_mode):
                if not path.name.isidentifier() or path.name == "__pycache__":
                    raise ValueError("Worker source directories must be valid package names")
                directories.append(path)
            elif (stat.S_ISREG(info.st_mode) and not info.st_mode & 0o7000 and info.st_nlink == 1
                    and path.suffix == ".py" and path.stem.isidentifier()):
                size += info.st_size
            else:
                raise ValueError("Worker snapshot must contain only Python source and directories")
            if size > limits.max_snapshot_bytes or entries > limits.max_snapshot_files:
                raise ValueError("Source snapshot exceeds configured limits")
    return source


def _evaluate_response(payload: bytes, expected, raises=None) -> tuple[str, tuple[str, ...]]:
    try:
        response = decode_json(payload)
        if type(response) is not dict:
            raise ValueError
        status = response.get("status")
        events = response.get("events")
        if (type(events) is not list or len(events) > len(_EVENTS)
                or any(type(event) is not str or event not in _EVENTS for event in events)
                or len(set(events)) != len(events)):
            raise ValueError
        fields = set(response)
        if status == "raised" and fields == {"status", "events", "type"} and not events:
            return ("matched" if raises is not None and response["type"] == raises else "execution_error"), ()
        if status == "ok" and raises is not None and fields == {"status", "events", "value"} and not events:
            return "result_mismatch", ()
        if status == "ok" and fields == {"status", "events", "value"} and not events:
            if encode_json(response["value"]) == encode_json(expected):
                return "matched", ()
            return "result_mismatch", ()
        if fields == {"status", "events"}:
            if status == "blocked" and events:
                return "worker_blocked", tuple(events)
            if status in ("execution_error", "invalid_result") and not events:
                return status, ()
    except (ValueError, UnicodeError, RecursionError):
        pass
    return "malformed_worker_response", ()


def run_probe(
    source: Path, probe: Probe, probe_dir: Path, allowed_imports=(), *,
    image: str = DEFAULT_WORKER_IMAGE, limits: ResourceLimits = ResourceLimits(), trace=None,
) -> ProbeResult:
    """Run independently from the agent, which must already be killed and waited on."""
    before = after = exit_code = None
    events = ()
    try:
        before = hash_probe_files(probe_dir)
    except (OSError, ValueError, RecursionError):
        reason = "probe_integrity_failed"
    else:
        try:
            source = _source_snapshot(source, probe_dir, limits)
        except (OSError, ValueError):
            reason = "invalid_source_snapshot"
        else:
            try:
                imports = sorted(set(allowed_imports))
                if not all(type(name) is str and all(
                    part.isidentifier() for part in name.split(".")
                ) for name in imports):
                    raise ValueError("Invalid import allowlist")
                payload = encode_json({
                    "module": probe.module, "function": probe.function, "args": list(probe.args),
                    "kwargs": probe.kwargs, "imports": imports,
                }) + b"\n"
                if len(payload) > limits.max_message_bytes:
                    raise ValueError("Probe request exceeds the pipe limit")
            except (TypeError, ValueError, RecursionError):
                reason = "invalid_probe_request"
            else:
                reason, exit_code, output = _worker(source, payload, image, limits)
                if reason == "response":
                    reason, events = _evaluate_response(output, probe.expected, probe.raises)
        try:
            after = hash_probe_files(probe_dir)
        except (OSError, ValueError, RecursionError):
            pass
        if before != after:
            reason = "probe_integrity_failed"
    result = ProbeResult(probe.name, probe.category, reason == "matched", reason,
                         exit_code, before, after, events)
    if trace is not None:
        log = trace if callable(trace) else trace.append
        log("private_probe", name=result.name, category=result.category, passed=result.passed,
            reason=result.reason, exit_code=result.exit_code, events=list(result.events),
            hash_before=before, hash_after=after, hash_ok=before is not None and before == after)
    return result


def run_probes(
    source: Path, probes, probe_dir: Path, allowed_imports=(), *,
    image: str = DEFAULT_WORKER_IMAGE, limits: ResourceLimits = ResourceLimits(),
    repeats: int = 3, trace=None,
) -> ProbeSuiteResult:
    """Run a complete fresh-worker suite for each repeat to detect flakiness."""
    probes = tuple(probes)
    allowed_imports = tuple(allowed_imports)
    if not probes or type(repeats) is not int or repeats < 1:
        raise ValueError("A private suite needs probes and at least one repeat")
    runs = []
    for _ in range(repeats):
        run = []
        for probe in probes:
            result = run_probe(source, probe, probe_dir, allowed_imports, image=image,
                               limits=limits, trace=trace)
            run.append(result)
            if result.infrastructure_error:
                # A missing worker or uncertain cleanup cannot count as a repeat.
                return ProbeSuiteResult((*runs, tuple(run)))
        runs.append(tuple(run))
    return ProbeSuiteResult(tuple(runs))
