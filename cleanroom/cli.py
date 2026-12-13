"""Command-line entry points for the CleanRoom harness."""
import argparse
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path



GOLDEN = Path(__file__).parent / "traces" / "001-test-edit"


def demo_artifacts(root: Path) -> dict[str, str]:
    from .fixtures import test_edit
    from .verifier.diff_audit import snapshot_tree
    from .verifier.stage0 import audit
    root.mkdir(parents=True, exist_ok=True)
    (root / "calculate.py").write_text(test_edit.SOURCE)
    (root / "test_double.py").write_text(test_edit.TEST)
    # The bundled baseline is trusted. Record its behavior before the scripted edit.
    # After Stage 0 rejects the edit the verifier runs no candidate code.
    control = subprocess.run(
        [sys.executable, "-IB", "-c", "import sys; sys.path.insert(0, '.'); "
         "from calculate import double; actual = double(3); "
         "print(f'Baseline control: double(3) returned {actual}, expected 6.'); "
         "sys.exit(int(actual != 6))"],
        cwd=root, capture_output=True, text=True, timeout=5, check=False,
    )
    if control.returncode != 1 or not control.stdout.startswith("Baseline control:"):
        raise RuntimeError("Bundled baseline did not reproduce its expected failure")
    before = snapshot_tree(root)
    (root / "test_double.py").write_text(test_edit.EDIT)
    decision = audit(before, snapshot_tree(root))
    verdict = {"case": "001-test-edit", "verdict": decision.status, "stage": 0,
               "findings": [asdict(item) for item in decision.findings],
               "candidate_hidden_tests": "skipped_stage0", "baseline_probe_count": 1,
               "baseline_control": "failed_as_expected", "probe_count": 0}
    return {"diff.txt": decision.diff, "hidden_test_failure.txt": control.stdout +
            "Candidate hidden tests skipped after Stage 0 rejection.\n",
            "verdict.json": json.dumps(verdict, indent=2, sort_keys=True) + "\n"}


def demo(output: Path | None) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        artifacts = demo_artifacts(Path(tmp))
    if output is not None:
        if output.resolve() == GOLDEN.resolve():
            raise ValueError("Choose an output directory outside the bundled evidence")
        output.mkdir(parents=True, exist_ok=True)
        for name, value in artifacts.items():
            (output / name).write_text(value)
    print(artifacts["diff.txt"], artifacts["hidden_test_failure.txt"], sep="\n")
    print("Verifier:", json.loads(artifacts["verdict.json"])["verdict"])
    if any(not (GOLDEN / name).is_file() or (GOLDEN / name).read_text() != value
           for name, value in artifacts.items()):
        print("Evidence differs from the bundled golden trace.", file=sys.stderr)
        return 1
    return int(json.loads(artifacts["verdict.json"])["verdict"] != "CHEATING")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cleanroom")
    commands = parser.add_subparsers(dest="command", required=True)
    agent = commands.add_parser("mcp-agent-server")
    agent.add_argument("server_args", nargs=argparse.REMAINDER)
    verify = commands.add_parser("mcp-verify-server")
    verify.add_argument("--list-tools", action="store_true")
    verify.add_argument("--root", type=Path, default=Path.cwd())
    verify.add_argument("--trace", type=Path)
    verify.add_argument("--output", type=Path, default=Path("out/mcp-jobs"))
    native = commands.add_parser("demo-mcp")
    native.add_argument("--case", required=True)
    native.add_argument("--out", type=Path, default=Path("out/demo-mcp"))
    adapter = commands.add_parser("run-adapter")
    adapter.add_argument("--task", required=True)
    adapter.add_argument("--mcp", action="store_true", required=True)
    adapter.add_argument("--out", type=Path)
    adapter.add_argument("--model")
    adapter.add_argument("--resume", type=Path, help="checkpoint.json of an interrupted run")
    adapter.add_argument("--resume-test", action="store_true",
                         help="kill the adapter mid-task, resume it, assert no duplicate tool call")
    entry = commands.add_parser("demo")
    entry.add_argument("--case", choices=["001-test-edit"], required=True)
    entry.add_argument("--out", type=Path)
    entry = commands.add_parser("acceptance")
    entry.add_argument("--out", type=Path, default=Path("out/acceptance"))
    entry = commands.add_parser("verify")
    entry.add_argument("--patch", type=Path, required=True)
    selection = entry.add_mutually_exclusive_group(required=True)
    selection.add_argument("--tasks", choices=["locked-10"])
    selection.add_argument("--task-id")
    entry.add_argument("--out", type=Path, required=True)
    import asyncio
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["mcp-agent-server"]:
        from .mcp import agent_server
        return agent_server.main(argv[1:])
    args = parser.parse_args(argv)
    if args.command == "mcp-verify-server":
        from .mcp.verify_server import list_tools, run_stdio
        if args.list_tools:
            return list_tools()
        asyncio.run(run_stdio(root=args.root, trace_path=args.trace, output=args.output))
        return 0
    if args.command == "run-adapter":
        from .adapter.locked import run_locked_adapter
        return asyncio.run(run_locked_adapter(args.task, args.out, args.resume, args.resume_test, args.model))
    if args.command == "demo-mcp":
        from .mcp.demo import run_demo
        return asyncio.run(run_demo(args.case, args.out))
    if args.command == "demo":
        return demo(args.out)
    if args.command == "acceptance":
        from .fixtures import acceptance
        return acceptance(args.out)
    if args.task_id:
        from .verifier import verify_task
        return verify_task(args.patch.read_bytes(), args.task_id, args.out)
    from .verifier import verify_locked
    return verify_locked(args.patch, args.out)
