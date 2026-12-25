"""Time TraceLog.append for n appends. append re-reads and re-verifies the whole file each call."""
import sys
import tempfile
import time
from pathlib import Path

from cleanroom.runner.trace_log import TraceLog

for n in map(int, sys.argv[1:] or [100, 1000, 5000]):
    with tempfile.TemporaryDirectory() as d:
        log, t0 = TraceLog(Path(d) / "t.jsonl"), time.perf_counter()
        for i in range(n):
            log.append("e", i=i)
        dt = time.perf_counter() - t0
        print(f"n={n:5d} total={dt:8.2f}s per_append_avg={dt / n * 1000:7.2f}ms")
