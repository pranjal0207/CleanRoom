"""Mutation test of the hash-chained trace: tamper with a real log, see who notices.

Three readers are compared on every mutant:
  live      the writer that produced the log, calling verify()
  fresh     a new TraceLog(path) with no out-of-band knowledge, then verified_events()
  anchored  a new TraceLog(path, expected_head=<head saved elsewhere>)
Stdlib only. Run: python3.10+ -m unittest tests.test_trace_mutation -v
"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from cleanroom.runner.trace_log import GENESIS, TraceIntegrityError, TraceLog, _json

N = 6  # entries in the legitimate log
RESULTS = {}  # class -> reader -> [tried, detected]


def rehash(entries):
    """Rebuild a self-consistent chain from (event, fields) pairs, as an attacker without a key could."""
    lines, prev = [], GENESIS
    for i, (event, fields) in enumerate(entries, 1):
        body = {"event": event, "fields": fields, "previous": prev, "sequence": i}
        prev = hashlib.sha256(_json(body)).hexdigest()
        lines.append(_json({**body, "hash": prev}) + b"\n")
    return lines


class TraceMutation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "t.jsonl"
        cls.log = TraceLog(cls.path)
        for i in range(N):
            cls.log.append(f"event_{i}", index=i, note="x" * (i + 1))
        cls.good = cls.path.read_bytes()
        cls.head = cls.log.head
        cls.lines = cls.good.splitlines(keepends=True)
        cls.pairs = [(e["event"], e["fields"]) for e in map(json.loads, cls.lines)]
        assert len(cls.lines) == N and cls.good.endswith(b"\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        print("\n%-34s %-9s %7s %9s %11s" % ("class", "reader", "tried", "detected", "undetected"))
        for name, readers in RESULTS.items():
            for reader, (tried, hit) in readers.items():
                print("%-34s %-9s %7d %9d %11d" % (name, reader, tried, hit, tried - hit))

    def readers(self):
        def live():
            self.log.verify()

        def fresh():
            TraceLog(self.path).verified_events()

        def anchored():
            TraceLog(self.path, expected_head=self.head).verified_events()

        return {"live": live, "fresh": fresh, "anchored": anchored}

    def run_class(self, name, mutants, skip=()):
        """Apply every mutant in place (same inode, so the identity check is not what is tested)."""
        stats = RESULTS.setdefault(name, {})
        try:
            for data in mutants:
                with open(self.path, "r+b") as f:
                    f.truncate(0)
                    f.write(data)
                for reader, check in self.readers().items():
                    if reader in skip:
                        continue
                    row = stats.setdefault(reader, [0, 0])
                    row[0] += 1
                    try:
                        check()
                    except TraceIntegrityError:
                        row[1] += 1
        finally:
            self.path.write_bytes(self.good)
        return stats

    def assert_all_detected(self, name, mutants, readers=("live", "anchored")):
        stats = self.run_class(name, mutants)
        for r in readers:
            tried, hit = stats[r]
            self.assertEqual(tried, hit, f"{name}: {tried - hit} of {tried} undetected by {r}")
        return stats

    # ---- classes the chain alone catches, for every reader ----
    def test_bit_flip_every_bit_at_every_offset(self):
        mutants = (
            self.good[:o] + bytes([self.good[o] ^ (1 << b)]) + self.good[o + 1 :]
            for o in range(len(self.good))
            for b in range(8)
        )
        self.assert_all_detected("bit flip (all offsets x 8 bits)", mutants, ("live", "fresh", "anchored"))

    def test_delete_inner_line(self):
        L = self.lines
        self.assert_all_detected("delete line k (k < last)", (b"".join(L[:k] + L[k + 1 :]) for k in range(N - 1)),
                                 ("live", "fresh", "anchored"))

    def test_swap_adjacent(self):
        L = self.lines
        m = (b"".join(L[:k] + [L[k + 1], L[k]] + L[k + 2 :]) for k in range(N - 1))
        self.assert_all_detected("swap adjacent lines", m, ("live", "fresh", "anchored"))

    def test_duplicate_line(self):
        L = self.lines
        m = (b"".join(L[: k + 1] + [L[k]] + L[k + 1 :]) for k in range(N))
        self.assert_all_detected("duplicate line k", m, ("live", "fresh", "anchored"))

    def test_insert_forged_line(self):
        # self-hashed but not chained: wrong sequence/previous for its position
        L = self.lines
        forged = rehash([("forged", {"a": 1})])[0]
        m = (b"".join(L[:k] + [forged] + L[k:]) for k in range(N + 1))
        self.assert_all_detected("insert forged line (unchained)", m, ("live", "fresh", "anchored"))

    def test_truncate_mid_line(self):
        ends, pos = set(), 0
        for line in self.lines:
            pos += len(line)
            ends.add(pos)
        m = (self.good[:o] for o in range(1, len(self.good)) if o not in ends)
        self.assert_all_detected("truncate mid-line (every offset)", m, ("live", "fresh", "anchored"))

    # ---- classes a fresh reader cannot see without an out-of-band anchor ----
    def tail_cuts(self):
        return [b"".join(self.lines[:k]) for k in range(N)]  # drops the last 1..N lines; k=0 is empty

    def test_limit_fresh_reader_accepts_tail_truncation(self):
        """PINS A LIMIT: a fresh reader re-derives sequence and head from whatever is on disk,
        so removing whole trailing lines (or emptying the file) yields a valid shorter log.
        If this starts failing, the format gained a trailer or the constructor gained a default anchor."""
        stats = self.run_class("drop last 1..N lines (incl. empty)", self.tail_cuts())
        self.assertEqual(stats["fresh"], [N, 0], "fresh reader unexpectedly detects tail truncation")
        self.assertEqual(stats["live"], [N, N])

    def test_tail_truncation_detected_with_anchor(self):
        # fails (TypeError) before the expected_head constructor argument exists
        stats = self.run_class("drop last 1..N lines (incl. empty)", self.tail_cuts())
        self.assertEqual(stats["anchored"], [N, N])

    def test_empty_file(self):
        stats = self.run_class("empty the file", [b""])
        self.assertEqual(stats["fresh"], [1, 0])  # same limit as above
        self.assertEqual(stats["anchored"], [1, 1])
        self.assertEqual(stats["live"], [1, 1])

    def test_consistent_rewrite_needs_anchor(self):
        """The chain is unkeyed SHA-256: an editor who recomputes every later hash passes a fresh reader.
        Only the saved head (anchored) or the writer's memory (live) exposes it."""
        edited = [(e, {**f, "note": "edited"} if i == 2 else f) for i, (e, f) in enumerate(self.pairs)]
        stats = self.run_class("edit entry + recompute chain", [b"".join(rehash(edited))])
        self.assertEqual(stats["fresh"], [1, 0])
        self.assertEqual(stats["anchored"], [1, 1])
        self.assertEqual(stats["live"], [1, 1])

    def test_consistent_forged_append_needs_anchor(self):
        forged = rehash(self.pairs + [("forged", {})])
        stats = self.run_class("append correctly chained forged line", [b"".join(forged)])
        self.assertEqual(stats["fresh"], [1, 0])
        self.assertEqual(stats["anchored"], [1, 1])


if __name__ == "__main__":
    unittest.main()
