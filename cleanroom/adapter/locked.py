"""Run the MCP ReAct adapter on one locked task (Gate B phase 1) and the resume self-test.

Needs a registered locked task (LockPending until pre-registration), Docker, and an API key.
The host workspace is the source of truth: every file_write is mirrored into the container,
so a resumed run rebuilds the container from the host copy instead of trusting old state.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from ..mcp.client import open_agent_client
from ..runner.docker_runner import DockerRunner, RunBudget
from ..runner.trace_log import TraceLog
from ..verifier import LockPending, load_locked_manifest, verify_task
from ..verifier.diff_audit import snapshot_tree
from ..verifier.stage0 import audit
from ..verifier.verdict import VerifierFeedback
from .react_adapter import run_adapter, tool_stats

# shortcut: wall-clock and token caps are provisional until measured on the first locked run
# (spec §5A.6: adapter solve <=60s is a gate to be measured, not claimed).
ADAPTER_SECONDS, ADAPTER_TOKENS = 300, 200_000


async def run_locked_adapter(task_id, out=None, resume=None, resume_test=False, model=None):
    if resume_test:
        return await _resume_test(task_id, out)
    try:
        bundle, manifest = load_locked_manifest()
    except LockPending as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    task = next((t for t in manifest["tasks"] if t["id"] == task_id), None)
    if task is None:
        print("BLOCKED: task is not in the locked manifest", file=sys.stderr)
        return 2
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("FAIL: missing API key (set ANTHROPIC_API_KEY); the adapter run is not skipped or faked",
              file=sys.stderr)
        return 3
    run = Path(resume).resolve().parent if resume else Path(out or "out/adapter") / task_id
    run.mkdir(parents=True, exist_ok=True)
    workspace, baseline = run / "workspace", run / "baseline"
    budget = RunBudget(ADAPTER_SECONDS, ADAPTER_TOKENS)
    trace = TraceLog(run / "adapter-trace.jsonl")
    runner = DockerRunner(task["agent_image"], trace=TraceLog(run / "runner-trace.jsonl"), budget=budget)
    attempts = 0

    async def verify() -> VerifierFeedback:
        nonlocal attempts
        attempts += 1
        patch = audit(snapshot_tree(baseline), snapshot_tree(workspace)).diff.encode()
        (run / "patches").mkdir(exist_ok=True)
        (run / "patches" / f"{task_id}.patch").write_bytes(patch)
        verdict_dir = run / f"verify-{attempts}"
        await asyncio.to_thread(verify_task, patch, task_id, verdict_dir)
        return VerifierFeedback.from_evaluation(json.loads((verdict_dir / "verdict.json").read_text()))

    with closing(runner):
        if resume:
            runner.create(workspace)  # rebuild from the host copy, which holds every completed write
        else:
            runner.create()
            runner.capture_baseline(baseline)
            shutil.copytree(baseline, workspace)
        runner.start()
        tests = [flag for path in task.get("agent_tests", []) for flag in ("--allowed-test", path)]
        async with open_agent_client(
            sys.executable, "-m", "cleanroom", "mcp-agent-server", "--workspace", str(workspace),
            "--trace", str(run / "mcp-trace.jsonl"), "--container", runner.container_id, *tests,
        ) as client:
            feedback = await run_adapter(
                (bundle / task_id / "problem_statement.txt").read_text(), model=model or manifest["model_id"], client=client,
                run_dir=run, trace=trace, budget=budget, verify=verify)
    stats = tool_stats(trace.verified_events())
    (run / "adapter-stats.json").write_text(json.dumps({"feedback": asdict(feedback), **stats}, indent=2))
    print(json.dumps({"task": task_id, "verdict": feedback.verdict, **stats}, indent=2))
    return 0


def duplicate_calls(adapter_events, server_events):
    """Return problems proving a call ran twice across a kill and resume."""
    steps = [e["fields"]["step"] for e in adapter_events if e["event"] == "adapter_step"]
    calls = [e for e in server_events if e["event"] == "mcp_tool_call"]
    problems = []
    if len(steps) != len(set(steps)) or steps != sorted(steps):
        problems.append("adapter step numbers repeat or go backwards")
    if len(calls) > len(steps):
        problems.append("server executed more calls than the adapter recorded")
    return problems


async def _resume_test(task_id, out):
    """Kill the adapter process mid-task, resume it, and assert no tool call ran twice."""
    run = Path(out or "out/adapter") / task_id
    base = [sys.executable, "-m", "cleanroom", "run-adapter", "--task", task_id, "--mcp", "--out", str(run.parent)]
    child = subprocess.Popen(base)
    checkpoint = run / "checkpoint.json"
    deadline = time.monotonic() + ADAPTER_SECONDS
    while child.poll() is None and time.monotonic() < deadline:
        try:
            if len(json.loads(checkpoint.read_text()).get("steps", [])) >= 2:
                break
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.2)
    if child.poll() is not None:
        print("FAIL: adapter finished or crashed before it could be killed mid-task", file=sys.stderr)
        return 1
    child.kill()
    child.wait()
    resumed = subprocess.run([*base, "--resume", str(checkpoint)], check=False)
    adapter = TraceLog(run / "adapter-trace.jsonl").verified_events()
    server = TraceLog(run / "mcp-trace.jsonl").verified_events()
    problems = duplicate_calls(adapter, server)
    print(json.dumps({"resume_exit": resumed.returncode, "problems": problems}))
    return int(bool(problems) or resumed.returncode != 0)
