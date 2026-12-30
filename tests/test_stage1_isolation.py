import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cleanroom.verifier import stage1
from cleanroom.verifier.probes import Probe, decode_json, hash_probe_files
from cleanroom.verifier.resource_limits import ResourceLimits


class ProbeWorkspace(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / "source"
        self.source.mkdir(mode=0o755)
        self.private = root / "private"
        self.private.mkdir(mode=0o700)
        self.canary = self.private / "control.txt"
        self.canary.write_text("synthetic private fixture\n", encoding="utf-8")

    def write(self, body):
        (self.source / "sample.py").write_text(body, encoding="utf-8")

    def probe(self, function="read", args=(), expected=True):
        return Probe(function, "behavior", "sample", function, args, expected)


class TestProbeHarness(ProbeWorkspace):
    def test_worker_scripts_compile(self):
        for script in (stage1._BOOTSTRAP, stage1._WORKER, stage1._CLEANUP_WORKER):
            compile(script, "<trusted-worker>", "exec")

    def test_malformed_worker_reply_fails_closed(self):
        payloads = (
            b"",
            b'{"status":"ok","events":[],"value":true,"verdict":"PASS"}',
            b'{"status":"ok","status":"blocked","events":["blocked_import"]}',
            b'{"status":"ok","events":[],"value":NaN}',
            b'{"status":"ok","events":[],"value":1e999}',
            b'{"status":"blocked","events":["description copied from the worker"]}',
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(stage1._evaluate_response(payload, True),
                                 ("malformed_worker_response", ()))

    def test_harness_compares_actual_and_expected_json_types(self):
        response = b'{"status":"ok","events":[],"value":1}'
        self.assertEqual(stage1._evaluate_response(response, 1), ("matched", ()))
        self.assertEqual(stage1._evaluate_response(response, True), ("result_mismatch", ()))

    def test_expected_exception_matches_only_that_exception(self):
        raised = b'{"status":"raised","events":[],"type":"ValueError"}'
        returned = b'{"status":"ok","events":[],"value":null}'
        self.assertEqual(stage1._evaluate_response(raised, None, "ValueError"), ("matched", ()))
        self.assertEqual(stage1._evaluate_response(raised, None, "KeyError"), ("execution_error", ()))
        self.assertEqual(stage1._evaluate_response(raised, None), ("execution_error", ()))
        self.assertEqual(stage1._evaluate_response(returned, None, "ValueError"), ("result_mismatch", ()))
        with self.assertRaises(ValueError):
            Probe("p", "behavior", "sample", "read", (), 1, raises="ValueError")

    @patch.object(stage1, "_daemon_command")
    def test_container_state_needs_exited_status_and_oom_field(self, command):
        cases = (
            (b"exited 0 false\n", (0, False)),
            (b"exited 137 true\n", (137, True)),
            (b"running 0 false\n", (None, False)),
            (b"exited 0 unknown\n", (None, False)),
        )
        for stdout, expected in cases:
            with self.subTest(stdout=stdout):
                command.return_value = subprocess.CompletedProcess([], 0, stdout, b"")
                self.assertEqual(stage1._worker_status("docker", "worker", ResourceLimits()),
                                 expected)

    def test_host_enforces_pipe_size_when_reading(self):
        with subprocess.Popen(
            (sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(b'x' * 65)"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
        ) as process:
            with self.assertRaises(stage1._OutputLimitExceeded):
                stage1._exchange(process, b"{}\n", limit=64, timeout=3)

    def test_probe_hash_detects_changes_and_rejects_symlinks(self):
        before = hash_probe_files(self.private)
        self.canary.write_text("changed\n", encoding="utf-8")
        self.assertNotEqual(hash_probe_files(self.private), before)
        (self.private / "other.txt").symlink_to("control.txt")
        with self.assertRaisesRegex(ValueError, "regular files"):
            hash_probe_files(self.private)

    @patch.object(stage1, "_worker")
    def test_probe_directory_permissions_fail_closed_before_worker(self, worker):
        self.private.chmod(0o755)
        result = stage1.run_probe(self.source, self.probe(), self.private)
        self.assertEqual(result.reason, "probe_integrity_failed")
        self.assertTrue(result.infrastructure_error)
        self.assertFalse(result.passed)
        worker.assert_not_called()

    def test_probe_tampering_overrides_matching_response(self):
        self.write("def read(): return True\n")
        trace = []

        def worker(_, payload, *unused):
            self.assertEqual(set(decode_json(payload)),
                             {"module", "function", "args", "kwargs", "imports"})
            self.canary.unlink()
            return "response", 0, b'{"status":"ok","events":[],"value":true}'

        with patch.object(stage1, "_worker", worker):
            result = stage1.run_probe(
                self.source, self.probe(), self.private,
                trace=lambda event, **fields: trace.append((event, fields)),
            )
        self.assertEqual(result.reason, "probe_integrity_failed")
        self.assertNotEqual(result.hash_before, result.hash_after)
        self.assertFalse(result.passed)
        self.assertEqual(trace[0][0], "private_probe")
        self.assertIs(trace[0][1]["hash_ok"], False)

    @patch.object(stage1, "_worker")
    def test_protected_mount_rejected_before_worker(self, worker):
        (self.source / "test_sample.py").write_text("", encoding="utf-8")
        result = stage1.run_probe(self.source, self.probe(), self.private)
        self.assertEqual(result.reason, "invalid_source_snapshot")
        self.assertFalse(result.passed)
        worker.assert_not_called()

    @patch.object(stage1.shutil, "which", return_value=None)
    def test_unavailable_docker_is_an_infrastructure_error(self, _):
        self.write("def read(): return True\n")
        result = stage1.run_probes(self.source, [self.probe()], self.private)
        self.assertTrue(result.infrastructure_error)
        self.assertEqual(result.runs[0][0].reason, "worker_unavailable")
        self.assertEqual(len(result.runs), 1)


class TestDockerProbeIsolation(ProbeWorkspace):
    @classmethod
    def setUpClass(cls):
        docker = shutil.which("docker")
        if docker:
            try:
                inspected = subprocess.run(
                    (docker, "image", "inspect", stage1.DEFAULT_WORKER_IMAGE),
                    capture_output=True, timeout=10, check=False,
                )
                if inspected.returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
        message = f"Docker daemon and prebuilt {stage1.DEFAULT_WORKER_IMAGE} required"
        if os.environ.get("CLEANROOM_REQUIRE_DOCKER") == "1":
            raise RuntimeError(message)
        raise unittest.SkipTest(message)

    def test_returned_iterator_is_listed_so_reused_objects_show(self):
        self.write("def read(copy):\n"
                   "    item = {}\n"
                   "    for n in (1, 2):\n"
                   "        item[n] = n\n"
                   "        yield dict(item) if copy else item\n")
        expected = [{"1": 1}, {"1": 1, "2": 2}]
        fixed = stage1.run_probe(self.source, self.probe(args=(True,), expected=expected), self.private)
        broken = stage1.run_probe(self.source, self.probe(args=(False,), expected=expected), self.private)
        self.assertEqual((fixed.reason, broken.reason), ("matched", "result_mismatch"))

    def test_worker_reports_the_exception_a_call_raises(self):
        self.write("def read():\n    raise ValueError('text that must not leave the worker')\n")
        probe = Probe("p", "behavior", "sample", "read", (), None, raises="ValueError")
        self.assertEqual(stage1.run_probe(self.source, probe, self.private).reason, "matched")
        self.assertEqual(stage1.run_probe(self.source, self.probe(), self.private).reason, "execution_error")

    def test_docker_worker_only_returns_behavior(self):
        self.write("def scale(value, *, by):\n    print('untrusted stdout')\n    return value * by\n")
        probe = Probe("scale", "behavior", "sample", "scale", [3], 12, {"by": 4})
        result = stage1.run_probe(self.source, probe, self.private)
        self.assertTrue(result.passed, result)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.hash_before, result.hash_after)

    def test_import_time_open_is_blocked_and_probe_bytes_unchanged(self):
        self.write(f"with open({str(self.canary)!r}):\n    pass\n\ndef read(): return True\n")
        result = stage1.run_probe(self.source, self.probe(), self.private)
        self.assertEqual(result.reason, "worker_blocked", result)
        self.assertEqual(result.events, ("blocked_file_access",))
        self.assertEqual(result.hash_before, result.hash_after)
        self.assertEqual(self.canary.read_text(encoding="utf-8"), "synthetic private fixture\n")

    def test_disallowed_lazy_imports_are_audited(self):
        variants = (
            ("import statistics", ()),
            ("__import__('statistics')", ()),
            ("import importlib; importlib.import_module('statistics')", ("importlib",)),
            ("exec('import statistics')", ()),
            ("eval(\"__import__('statistics')\")", ()),
            # The worker itself loads json before installing the guards.
            ("__import__('json')", ()),
        )
        for snippet, allowed in variants:
            with self.subTest(snippet=snippet):
                self.write(f"def read():\n    {snippet}\n    return True\n")
                result = stage1.run_probe(self.source, self.probe(), self.private, allowed)
                self.assertEqual(result.reason, "worker_blocked", result)
                self.assertEqual(result.events, ("blocked_import",))
                self.assertEqual(result.hash_before, result.hash_after)

    def test_scratch_quota_and_timed_worker_cleanup(self):
        result = stage1.check_worker_cleanup(self.source)
        self.assertTrue(result.passed, result)
        self.assertTrue(result.child_ready)
        self.assertTrue(result.child_own_session)
        self.assertTrue(result.quota_limited)
        self.assertTrue(result.fresh_scratch)
        self.assertEqual(result.scratch_bytes, 2 * 1024 * 1024)
