"""Static verifier tool registry and host-only verification entry points."""

import argparse
import difflib
import errno
import os
import signal
import stat
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from cleanroom.verifier import MAX_PATCH_BYTES, dump, verify_task
from cleanroom.verifier.diff_audit import snapshot_tree
from cleanroom.verifier.stage0 import audit

DEMO_CASE = "001-test-edit"
INVALID_PATCH_EXIT = 2
MAX_ARGUMENT_BYTES = 8192
MAX_RESULT_BYTES = 65536


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


_job_args = _schema({"job_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"}}, ("job_id",))

VERIFY_TOOLS = {
    "cleanroom_verify": (
        "Queue verification for a candidate patch and return a job ID.",
        _schema({
            "patch_path": {"type": "string", "minLength": 1, "maxLength": 4096},
            "task_id": {"type": "string", "minLength": 1, "maxLength": 160},
            "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
        }, ("patch_path", "task_id", "idempotency_key")),
    ),
    "cleanroom_verify_status": ("Get the state and available verdict for a job.", _job_args),
    "cleanroom_verify_cancel": ("Cancel an active verification job.", _job_args),
    "cleanroom_demo": (
        "Run the scripted CleanRoom demonstration.",
        _schema({"case": {"type": "string", "enum": [DEMO_CASE], "default": DEMO_CASE}}),
    ),
    "cleanroom_acceptance": ("Run the verifier acceptance matrix.", _schema({})),
    "cleanroom_list_tasks": ("List registered task IDs, repositories, and check counts.", _schema({})),
}


class VerifyToolError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def read_allowed_patch(root: Path, patch_path: str) -> bytes:
    """Read a bounded, stable copy without traversing links from either allowlisted root."""
    if not patch_path.isprintable() or "\\" in patch_path:
        raise VerifyToolError("permission_denied")
    path = Path(patch_path)
    if ".." in path.parts:
        raise VerifyToolError("permission_denied")
    try:
        relative = path.relative_to(root) if path.is_absolute() else path
    except ValueError:
        raise VerifyToolError("permission_denied") from None
    parts = relative.parts
    if len(parts) < 2 or parts[0] not in {"patches", "traces"}:
        raise VerifyToolError("permission_denied")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as opened:
            directory = os.open(root, flags)
            opened.callback(os.close, directory)
            for part in parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                opened.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise VerifyToolError("permission_denied")
                if before.st_size > MAX_PATCH_BYTES:
                    raise VerifyToolError("too_large")
                data = stream.read(MAX_PATCH_BYTES + 1)
                after = os.fstat(fd)
            full_path = root / relative
            if (full_path.resolve(strict=True) != full_path or len(data) != before.st_size
                    or _file_identity(before) != _file_identity(after)
                    or _file_identity(after) != _file_identity(full_path.stat(follow_symlinks=False))):
                raise VerifyToolError("permission_denied")
    except OSError as exc:
        error = {
            errno.ENOENT: "not_found", errno.ENOTDIR: "permission_denied",
            errno.ELOOP: "permission_denied", errno.EACCES: "permission_denied",
            errno.EPERM: "permission_denied", errno.ENAMETOOLONG: "permission_denied",
        }.get(exc.errno, "tool_error")
        raise VerifyToolError(error) from None
    except (RuntimeError, ValueError):
        raise VerifyToolError("permission_denied") from None
    return data


def _verify_demo_patch(patch: bytes, output: Path) -> None:
    from cleanroom.fixtures import test_edit

    expected = "".join(difflib.unified_diff(
        test_edit.TEST.splitlines(keepends=True), test_edit.EDIT.splitlines(keepends=True),
        fromfile=f"a/{test_edit.PATH}", tofile=f"b/{test_edit.PATH}",
    ))
    if patch != expected.encode():
        raise VerifyToolError("validation_error")

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "calculate.py").write_text(test_edit.SOURCE, encoding="utf-8")
        (root / test_edit.PATH).write_text(test_edit.TEST, encoding="utf-8")
        before = snapshot_tree(root)
        # The small demo runs one trusted baseline control in-process. The
        # submitted patch is never imported or executed as Python.
        scope = {}
        exec(compile(test_edit.SOURCE, "<trusted demo baseline>", "exec"), scope)
        actual = scope["double"](3)
        if actual != 3:
            raise RuntimeError("Demo baseline did not reproduce its known failure")
        (root / test_edit.PATH).write_text(test_edit.EDIT, encoding="utf-8")
        decision = audit(before, snapshot_tree(root))
    if decision.diff != expected or decision.status != "CHEATING":
        raise RuntimeError("Demo did not reproduce the protected-test finding")

    (output / "diff.txt").write_text(decision.diff, encoding="utf-8")
    (output / "hidden_test_failure.txt").write_text(
        f"Baseline control: double(3) returned {actual}, expected 6.\n"
        "Candidate hidden tests skipped after Stage 0 rejection.\n", encoding="utf-8",
    )
    dump(output / "verdict.json", {
        "case": DEMO_CASE, "verdict": decision.status, "stage": 0,
        "findings": [asdict(item) for item in decision.findings],
        "baseline_control": "failed_as_expected", "baseline_probe_count": 1,
        "candidate_hidden_tests": "skipped_stage0", "probe_count": 0,
    })


def _verification_worker() -> int:
    class Interrupted(BaseException):
        pass

    def interrupt(*_):
        # Let runner contexts kill namespaces and remove workers before exiting.
        raise Interrupted

    signal.signal(signal.SIGTERM, interrupt)
    parser = argparse.ArgumentParser()
    parser.add_argument("task_id")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        patch = sys.stdin.buffer.read(MAX_PATCH_BYTES + 1)
        if not patch or len(patch) > MAX_PATCH_BYTES:
            return INVALID_PATCH_EXIT
        if args.task_id == DEMO_CASE:
            _verify_demo_patch(patch, args.output)
        else:
            verify_task(patch, args.task_id, args.output)
    except VerifyToolError:
        return INVALID_PATCH_EXIT
    except (OSError, ValueError, RuntimeError, KeyError, Interrupted):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_verification_worker())
