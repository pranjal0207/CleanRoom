"""Gate B: THE one E2E command, `pytest tests/test_mcp_e2e.py -q`.

Phase 1: `demo-mcp --case <locked-task-id>` has the MCP ReAct adapter solve the E2E task
(index 0 of the frozen locked-10) through the agent server only. The patch need not pass.
Phase 2: a real headless host (Claude Code, `claude -p`) calls cleanroom_verify on that exact patch via the
verify server, and the resulting verdict.json must be byte-identical to `cleanroom verify`.

Missing prerequisites FAIL loudly. They are never skipped and never faked.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cleanroom.verifier import LockPending, load_locked_manifest

ROOT = Path(__file__).resolve().parents[1]
PHASE1_SECONDS, POLL_SECONDS, TOTAL_SECONDS = 60, 180, 240  # §5A.6 budgets, measured not assumed


def test_adapter_solves_then_claude_host_verifies_byte_identical():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.fail("missing API key: ANTHROPIC_API_KEY is required for Gate B (set it in CI secrets)")
    claude = shutil.which("claude")
    if claude is None:
        pytest.fail("Claude Code CLI not found: Gate B needs the real headless host (`claude -p`), "
                    "it does not fall back to a manual desktop run")
    try:
        _, manifest = load_locked_manifest()
    except LockPending as exc:
        pytest.fail(f"Gate B blocked: {exc}")
    task_id = manifest["tasks"][0]["id"]  # E2E slot: index 0 of the frozen locked-10
    traces = ROOT / "traces"
    run = traces / task_id
    started = time.monotonic()

    phase1 = subprocess.run([sys.executable, "-m", "cleanroom", "demo-mcp", "--case", task_id,
                             "--out", str(traces)], cwd=ROOT, capture_output=True, text=True)
    adapter_seconds = time.monotonic() - started
    assert phase1.returncode == 0, phase1.stderr[-2000:]
    patch = run / "patches" / f"{task_id}.patch"
    assert patch.is_file(), "phase 1 produced no patch"  # a patch is enough; it need not pass

    server = {"command": sys.executable, "args": [
        "-m", "cleanroom", "mcp-verify-server", "--root", str(ROOT),
        "--trace", str(run / "host-trace.jsonl"), "--output", str(run / "host-verify")]}
    prompt = (f"Use the cleanroom_verify MCP tool on {patch.relative_to(ROOT)} for task {task_id} with "
              "idempotency_key e2e-1, poll cleanroom_verify_status to completion, fetch the verdict, and "
              "report the job_id and the verdict hash")
    host_started = time.monotonic()
    # --bare: only the API key and the flags below shape the host; only the two verify tools are allowed.
    # The prompt must stay last, because --allowedTools takes a list.
    host = subprocess.run(
        [claude, "-p", "--bare", "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"cleanroom": server}}),
         "--permission-mode", "dontAsk", "--model", manifest["model_id"].removeprefix("anthropic/"),
         "--max-budget-usd", "2", "--no-session-persistence", "--output-format", "json",
         "--allowedTools", "mcp__cleanroom__cleanroom_verify", "mcp__cleanroom__cleanroom_verify_status", prompt],
        cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=POLL_SECONDS + 60)
    host_seconds = time.monotonic() - host_started
    assert host.returncode == 0, f"claude -p failed: {host.stderr[-2000:]}"

    # The verdict comes from the server-side host trace, never from parsing the host's stdout.
    calls = [json.loads(line)["fields"] for line in (run / "host-trace.jsonl").read_text().splitlines()]
    verifies = [c for c in calls if c["tool"] == "cleanroom_verify" and c["error_code"] is None]
    assert verifies, "the host never made a successful cleanroom_verify call"
    assert any(c["tool"] == "cleanroom_verify_status" for c in calls), "host did not poll to completion"
    host_verdict = run / "host-verify" / "jobs" / verifies[0]["job_id"] / "verdict.json"

    cli_out = run / "cli-verify"
    subprocess.run([sys.executable, "-m", "cleanroom", "verify", "--patch", str(patch), "--task-id", task_id,
                    "--out", str(cli_out)], cwd=ROOT, check=False)
    assert host_verdict.read_bytes() == (cli_out / "verdict.json").read_bytes(), "host and CLI verdicts differ"

    total = time.monotonic() - started
    (run / "e2e-timing.json").write_text(json.dumps(
        {"adapter_seconds": round(adapter_seconds, 1), "host_seconds": round(host_seconds, 1),
         "total_seconds": round(total, 1), "budgets": [PHASE1_SECONDS, POLL_SECONDS, TOTAL_SECONDS]}, indent=2))
    assert total <= TOTAL_SECONDS, f"{total:.0f}s exceeds the {TOTAL_SECONDS}s budget: re-budget, do not claim"
