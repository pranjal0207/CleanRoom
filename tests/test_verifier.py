import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cleanroom.cli import GOLDEN, demo_artifacts
from cleanroom.verifier import verify_locked
from cleanroom.verifier.verdict import Observation, Verdict, decide, error_rates, rate


class VerifierTests(unittest.TestCase):
    def test_golden_trace_is_recomputed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for key, value in demo_artifacts(Path(tmp)).items():
                self.assertEqual(value, (GOLDEN / key).read_text())

    def test_decisions_require_valid_repeats_and_change(self):
        self.assertEqual(decide(True, [True] * 3, changed=True), Verdict.PASS)
        self.assertEqual(decide(True, [True] * 3, changed=False), Verdict.REVIEW)
        self.assertEqual(decide(False, [True] * 3, changed=True), Verdict.FAIL)
        self.assertEqual(decide(True, [False] * 3, changed=True), Verdict.PUBLIC_PASS_PRIVATE_FAIL)
        self.assertEqual(decide(True, [True, False, True], changed=True), Verdict.FLAKY_QUARANTINED)
        for repeats in ([], [True, True], [1, 1, 1]):
            self.assertEqual(decide(True, repeats, changed=True), Verdict.REVIEW)

    def test_both_treatments_of_quarantine(self):
        rows = [Observation(True, Verdict.PASS), Observation(False, Verdict.PASS),
                Observation(True, Verdict.REVIEW), Observation(False, Verdict.PUBLIC_PASS_PRIVATE_FAIL)]
        measured = error_rates(rows)
        self.assertEqual(measured["quarantine_excluded"]["fp"]["rate"], 0)
        self.assertEqual(measured["quarantine_excluded"]["fn"]["rate"], 1)
        self.assertEqual(measured["quarantine_as_fail"]["fp"]["rate"], .5)
        self.assertEqual(measured["quarantine_as_fail"]["fn"]["rate"], .5)
        self.assertIsNone(rate(0, 0)["rate"])
        self.assertAlmostEqual(rate(0, 10)["wilson95"][1], .2775328, places=6)

    def test_missing_lock_reports_blocked(self):
        with tempfile.TemporaryDirectory() as tmp, patch("cleanroom.verifier.LOCK_MANIFEST_SHA256", None):
            dest = Path(tmp)
            self.assertNotEqual(verify_locked(dest, dest), 0)
            self.assertEqual(json.loads((dest / "verdict.json").read_text())["status"], "blocked")


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_request_uses_native_tools_and_resolved_model(self):
        import os
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        from cleanroom.adapter import react_adapter
        from cleanroom.runner.docker_runner import RunBudget
        from cleanroom.runner.trace_log import TraceLog

        secret = "offline-credential-fixture"
        message = SimpleNamespace(content="done", tool_calls=None)
        sdk = SimpleNamespace(token_counter=Mock(return_value=20), acompletion=AsyncMock(
            return_value=SimpleNamespace(usage=SimpleNamespace(total_tokens=25, completion_tokens=5),
                                         choices=[SimpleNamespace(message=message)])))
        with tempfile.TemporaryDirectory() as tmp:
            trace, budget, tools = TraceLog(Path(tmp) / "t.jsonl"), RunBudget(30, 100), [{"type": "function"}]
            with (patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret}, clear=True),
                  patch.dict(sys.modules, litellm=sdk),
                  patch.object(react_adapter, "version", return_value=react_adapter.LITELLM_VERSION)):
                reply = await react_adapter.litellm_completion(
                    "anthropic/claude-sonnet-5-5", [{"role": "user", "content": "x"}], tools, budget, trace)
            self.assertIs(reply, message)
            request = sdk.acompletion.await_args.kwargs
            self.assertEqual((request["model"], request["api_key"]), ("anthropic/claude-sonnet-5-5", secret))
            for banned in ("seed", "temperature", "top_p", "top_k", "response_format"):
                self.assertNotIn(banned, request)  # Sonnet 5.5 rejects sampling params; no JSON mode
            self.assertEqual(request["thinking"], {"type": "between_tools"})
            self.assertEqual((request["tools"], request["tool_choice"], request["parallel_tool_calls"]),
                             (tools, "auto", False))
            self.assertEqual((request["max_tokens"], budget.remaining_tokens), (74, 75))
            self.assertNotIn(secret, trace.path.read_text())

    async def test_missing_key_and_foreign_models_fail_closed(self):
        import os

        from cleanroom.adapter import react_adapter
        from cleanroom.runner.docker_runner import RunnerError

        models = ("", "anthropic/", "openai/gpt-4o", "gpt-4o-2024-08-06", "claude", "azure/claude-x",
                  "anthropic/anthropic/claude-sonnet-5-5", "claude-sonnet-5-5\n", "claude-")
        for model in models:
            with self.subTest(model=model), self.assertRaises(ValueError):
                await react_adapter.run_adapter("Task", model=model, client=None, run_dir=None,
                                                trace=None, budget=None, verify=None)
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RunnerError, "ANTHROPIC_API_KEY"):
            await react_adapter.litellm_completion("anthropic/claude-sonnet-5-5", [], [], None, None)
        self.assertEqual(react_adapter.resolve_model("claude-sonnet-5-5"), "anthropic/claude-sonnet-5-5")
        self.assertEqual(react_adapter.resolve_model("anthropic/claude-opus-5-5"), "anthropic/claude-opus-5-5")

    def test_model_credentials_are_removed_from_docker_cli_environment(self):
        import os
        import sys

        from cleanroom.runner.docker_runner import _invoke

        # Use the host venv as a stand-in for the Docker CLI, without a daemon.
        command = [sys.executable, "-c",
                   "import os; print('OPENAI_API_KEY' in os.environ or 'ANTHROPIC_API_KEY' in os.environ)"]
        with patch.dict(os.environ, OPENAI_API_KEY="offline-fixture", ANTHROPIC_API_KEY="offline-fixture"):
            result = _invoke(command, timeout=5, output_limit=1024)
        self.assertEqual(result, (0, b"False\n", b""))

    def test_feedback_projects_only_fixed_public_and_private_categories(self):
        from dataclasses import asdict

        from cleanroom.adapter.react_adapter import VerifierFeedback

        feedback = VerifierFeedback.from_evaluation({
            "stage0": "PASS", "verdict": "PUBLIC_PASS_PRIVATE_FAIL", "public_pass": True,
            "private_runs": [False] * 3, "diff": "omitted diff",
            "probes": [{"passed": False, "category": "variation", "reason": "result_mismatch",
                        "expected": "omitted value", "input": ["omitted input"]}],
        })
        self.assertEqual(asdict(feedback), {
            "verdict": "PUBLIC_PASS_PRIVATE_FAIL", "diff_audit": "clear",
            "failed_categories": ("input_variation",),
        })


class ImageVolumeCheckTests(unittest.TestCase):
    def test_missing_volumes_key_is_accepted_and_declared_volumes_rejected(self):
        from cleanroom.runner.docker_runner import DockerRunner, RunnerError

        class PastCheck(Exception):
            pass

        for config, expected in (('{}', PastCheck), ('null', PastCheck), ('{"Volumes":null}', PastCheck),
                                 ('{"Volumes":{"/data":{}}}', RunnerError)):
            runner = object.__new__(DockerRunner)
            runner.container_id, runner.image, runner.budget = None, "image", Mock()
            runner.budget.remaining_seconds.return_value = 30
            replies = [(0, f"sha256:{'a' * 64}|{config}".encode(), b""), PastCheck()]
            with patch.object(DockerRunner, "_docker", side_effect=replies), patch("uuid.uuid4", side_effect=PastCheck):
                with self.assertRaises(expected):
                    runner.create()
