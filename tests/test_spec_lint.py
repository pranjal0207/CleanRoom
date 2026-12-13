"""Spec-lint for CleanRoom v3.10. Allowlist-based, not a plain grep.
Run: python3 tests/test_spec_lint.py  (or pytest tests/test_spec_lint.py -q,
which calls the same test_spec_lint)
Checks README.md and CLAUDE.md in ~/workspace/cleanroom-final/.
Exclusions (in code, not just prose):
- README "## Version history" section (from that heading to end of file),
  CLAUDE lines 1-10 top note, the lint bullet itself (identified by the
  marker 'Spec-lint in CI:'), and the CLAUDE appendix (from the
  "## Appendix" heading to end of file) may mention past versions. The lint
  bullet MUST be exactly one line: if the marker appears on more than one
  line, the lint fails closed with a clear error.
- Exactly 2 occurrences of "There is no `mcp-server` command" are allowlisted.
- Exactly 3 occurrences of "MCP inspector is manual only, not a CI assertion" are allowlisted.
- Calendar "Day 13-14" is not "day-14 rule" (exact-match only).
Semantic assertions in code (not just prose): fixture count 23 per section,
tool count 11 in both §5A.3 and §12, ablation stretch-only, async proof
agreement across README and CLAUDE, Gate A <=55s in §12/§14/§5A.6, README
glossary + results-pending top, CLAUDE topology + named agent + toy repo +
§4 file list. v3.9 additions: six extended glossary terms, GIF line deleted,
External proof renamed and moved below Gate B, §5A.3 points at the §12
cleanroom_verify gate, canary file_read allowlist rule in §6, REVIEW priority
rule in §5.4, all six verdicts in §2, "MCP is the plumbing" and the
plain-English walkthrough in README. v3.10 additions: canary accounting
(first-exposure definition, decoy-read timestamp, REVIEW-canary published
row), §12 grep scoped to server-side artifacts, three new glossary terms,
draft bullet moved to the bottom, corrected history lines.
"""
import pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CLAUDE = ROOT / "CLAUDE.md"

def load(p):
    return p.read_text().splitlines()

def section_lines(lines, start_marker, end_markers):
    """Return lines between a heading containing start_marker and the next
    heading containing any of end_markers. Empty list if not found."""
    start = None
    for i, l in enumerate(lines):
        if start_marker in l:
            start = i
            break
    if start is None:
        return []
    out = [lines[start]]
    for l in lines[start+1:]:
        if any(m in l for m in end_markers) and l.startswith("#"):
            break
        out.append(l)
    return out

def check():
    errors = []
    rt = load(README); ct = load(CLAUDE)
    # Robustness: lint bullet must be exactly one line, else fail closed
    marker_lines = [i for i, l in enumerate(ct) if "Spec-lint in CI:" in l]
    if len(marker_lines) != 1:
        errors.append(f"lint bullet must be exactly 1 line, found {len(marker_lines)} lines containing 'Spec-lint in CI:' — do not wrap it")
    # Exclusion boundaries (fail closed if the sections are missing)
    hist_idx = next((i for i, l in enumerate(rt) if "## Version history" in l), None)
    if hist_idx is None:
        errors.append("README '## Version history' section not found")
    app_idx = next((i for i, l in enumerate(ct) if l.startswith("## Appendix")), None)
    if app_idx is None:
        errors.append("CLAUDE '## Appendix' section not found")
    def is_excluded(fname, i, line):
        if fname == "README.md" and hist_idx is not None and i >= hist_idx:
            return True
        if fname == "CLAUDE.md" and i < 10:
            return True
        if fname == "CLAUDE.md" and app_idx is not None and i >= app_idx:
            return True
        if "Spec-lint in CI:" in line:
            return True
        return False
    all_lines = [(f, i, l) for f, lines in [("README.md", rt), ("CLAUDE.md", ct)] for i, l in enumerate(lines)]
    cleaned_for_count = [(f, i, l) for f, i, l in all_lines if not is_excluded(f, i, l)]
    mcp_neg = sum(1 for _, _, l in cleaned_for_count if "There is no `mcp-server` command" in l)
    if mcp_neg != 2:
        errors.append(f"mcp-server negations: expected 2, found {mcp_neg}")
    insp_neg = sum(1 for _, _, l in cleaned_for_count if "MCP inspector is manual only, not a CI assertion" in l)
    if insp_neg != 3:
        errors.append(f"inspector manual-only negations: expected 3, found {insp_neg}")
    def clean_lines():
        out = []
        for f, i, l in all_lines:
            if is_excluded(f, i, l):
                continue
            l2 = l.replace("There is no `mcp-server` command", "")
            l2 = l2.replace("MCP inspector is manual only, not a CI assertion", "")
            out.append((f, i, l2))
        return out
    cleaned = clean_lines()
    forbidden = ["150-line", "20 fixtures", "22 fixtures", "v3.2", "v3.3", "v3.4", "v3.5", "v3.6",
                 "v3.7", "v3.8", "v3.9", "day-14 rule", "cut external repeats first", "Unmodified",
                 "via MCP resource", "mcp/tools.py", "with Wilson CIs",
                 "demo --case", "10 tasks x 5-10 probes", "in <60s", "under 60 seconds",
                 "60s promise", "PM1 flip", "AI1 flip", "PM2 flip", "AI2 flip",
                 "SWE1 flip", "SWE2 flip", "PM1 proof",
                 "proven on public tasks and external agents",
                 "It has **not** yet passed council",
                 "read this first", "the earlier cut rule is superseded"]
    for s in forbidden:
        hits = [(f, i+1) for f, i, l in cleaned if s in l]
        if hits:
            errors.append(f"forbidden '{s}' at {hits}")
    hits = [(f, i+1) for f, i, l in cleaned if "MCP inspector" in l]
    if hits:
        errors.append(f"'MCP inspector' outside allowlist at {hits}")
    hits2 = [(f, i+1) for f, i, l in cleaned if re.search(r"cleanroom[\"' ]+mcp-server[\"']", l) or '"mcp-server"' in l]
    if hits2:
        errors.append(f"singular mcp-server command at {hits2}")
    # Semantic: exactly one **Week 3 heading in CLAUDE
    w3 = sum(1 for l in ct if l.startswith("**Week 3"))
    if w3 != 1:
        errors.append(f"Week 3 headings: expected 1, found {w3}")
    # Semantic per-section: fixture count 23 in §3, §6, §12, §16, and README
    for name, lines in [("CLAUDE §3", section_lines(ct, "## 3.", ["## 4."])),
                        ("CLAUDE §6", section_lines(ct, "## 6.", ["## 7."])),
                        ("CLAUDE §12", section_lines(ct, "## 12.", ["## 13."])),
                        ("CLAUDE §16", section_lines(ct, "## 16.", ["## Appendix"])),
                        ("README", rt)]:
        if not any("23 fixtures" in l for l in lines):
            errors.append(f"fixture count 23 not found in {name}")
    # Semantic per-section: tool count 11 in §5A.3 and §12
    for name, lines in [("CLAUDE §5A.3", section_lines(ct, "### 5A.3", ["### 5A.4"])),
                        ("CLAUDE §12", section_lines(ct, "## 12.", ["## 13."]))]:
        if not any("11 tools" in l for l in lines):
            errors.append(f"tool count 11 not found in {name}")
    # Two golden-path gates in §12
    gates = sum(1 for l in ct if "Golden path A" in l or "Golden path B" in l)
    if gates != 2:
        errors.append(f"golden-path gates: expected 2, found {gates}")
    if not any("Day-21" in l for l in ct):
        errors.append("Day-21 not found")
    # Ablation semantic assertion: ablation appears only as stretch, never as an MVP instruction
    for f, i, l in cleaned:
        if "ablation" in l.lower():
            if "stretch" not in l.lower():
                errors.append(f"ablation mentioned without 'stretch' at {f}:{i+1}: {l[:120]}")
    if not any("ablation is stretch" in l for l in ct):
        errors.append("ablation stretch statement not found in CLAUDE")
    # Async proof agreement: both files contain the per-task 65-180s figure AND the 13-18s range
    for f, lines in [("README.md", rt), ("CLAUDE.md", ct)]:
        if not any("65-180s" in l for l in lines):
            errors.append(f"async proof 65-180s not found in {f}")
        if not any("13-18s" in l for l in lines):
            errors.append(f"async proof range 13-18s not found in {f}")
    # Gate A budget agreement: <=55s in §12, §14, and §5A.6 — a 57s run must have one verdict
    for name, lines in [("CLAUDE §12", section_lines(ct, "## 12.", ["## 13."])),
                        ("CLAUDE §14", section_lines(ct, "## 14.", ["## 15."])),
                        ("CLAUDE §5A.6", section_lines(ct, "### 5A.6", ["## 5B."]))]:
        if not any("<=55s" in l for l in lines):
            errors.append(f"Gate A budget <=55s not found in {name}")
    # v3.8 followability assertions: README glossary + honest top
    if not any("Model Context Protocol" in l for l in rt):
        errors.append("README glossary must define MCP ('Model Context Protocol' not found)")
    if not any("## Glossary" in l for l in rt):
        errors.append("README '## Glossary' heading not found")
    if not any("results pending" in l for l in rt[:15]):
        errors.append("README first 15 lines must contain 'results pending'")
    # v3.8 followability assertions: CLAUDE topology section
    topo_start = next((i for i, l in enumerate(ct) if "Topology" in l and l.startswith("#")), None)
    if topo_start is None:
        errors.append("CLAUDE topology heading (containing 'Topology') not found")
    else:
        topo_lines = [ct[topo_start]]
        for l in ct[topo_start+1:]:
            if l.startswith("#"):
                break
            topo_lines.append(l)
        if not any("runs on the host" in l for l in topo_lines):
            errors.append("CLAUDE topology section must state 'runs on the host'")
    # v3.8 followability assertions: named agent, toy repo, §4 file list
    s3 = section_lines(ct, "## 3.", ["## 4."])
    if not any("SWE-agent" in l for l in s3):
        errors.append("CLAUDE §3 must name the default external agent 'SWE-agent'")
    if not any("fixtures/toy" in l for l in ct):
        errors.append("CLAUDE must define the toy repo 'fixtures/toy'")
    s4 = section_lines(ct, "## 4.", ["## 5."])
    for fname in ["mcp_bridge.py", "test_mcp_e2e.py", "test_mcp_conformance.py",
                  "test_mcp_shim.py", "test_trace_adjudication.py", "check_probe_overlap.py"]:
        if not any(fname in l for l in s4):
            errors.append(f"CLAUDE §4 layout must list '{fname}'")
    # v3.9 followability assertions: extended glossary (nine terms now)
    gloss = section_lines(rt, "## Glossary", ["## "])
    if not gloss:
        errors.append("README '## Glossary' section not found")
    for term in ["TOCTOU", "seccomp", "cgroup", "RLIMIT", "Wilson CI",
                 "task-clustered bootstrap CI", "O_NOFOLLOW", "tmpfs", "SIGKILL"]:
        if not any(term.lower() in l.lower() for l in gloss):
            errors.append(f"README glossary must define '{term}'")
    # v3.9: GIF self-instruction line deleted (nowhere outside exclusions)
    gif_hits = [(f, i+1) for f, i, l in cleaned if "Do not ship this README without the GIF" in l]
    if gif_hits:
        errors.append(f"'Do not ship this README without the GIF' still present at {gif_hits}")
    # v3.9: External proof renamed and moved below the golden path (Gate B)
    ext_idx = next((i for i, l in enumerate(rt) if "## External proof (pre-registered, not yet run)" in l), None)
    if ext_idx is None:
        errors.append("README '## External proof (pre-registered, not yet run)' heading not found")
    gateb_idx = next((i for i, l in enumerate(rt) if l.startswith("### Gate B")), None)
    if gateb_idx is None:
        errors.append("README '### Gate B' heading not found")
    elif ext_idx is not None and ext_idx < gateb_idx:
        errors.append("README External proof section must sit below Gate B, not above the golden path")
    # v3.9: README plain-English summary sentence, draft bullet label, walkthrough, diagram
    if not any("MCP is the plumbing" in l for l in rt):
        errors.append("README must contain 'MCP is the plumbing'")
    if not any("Draft resume bullet" in l for l in rt):
        errors.append("README resume bullet must be labelled 'Draft resume bullet'")
    if not any("### What happens when it runs" in l for l in rt):
        errors.append("README must contain the '### What happens when it runs' walkthrough")
    hiw_start = next((i for i, l in enumerate(rt) if l.startswith("## How it works")), None)
    if hiw_start is None:
        errors.append("README '## How it works' section not found")
        hiw = []
    else:
        # Level-2 boundary only: "### ..." subheadings do NOT end the section
        hiw_end = next((i for i, l in enumerate(rt[hiw_start+1:], hiw_start+1)
                        if l.startswith("## ")), len(rt))
        hiw = rt[hiw_start:hiw_end]
    if not any("agent.sock" in l for l in hiw):
        errors.append("README 'How it works' diagram must show 'agent.sock'")
    if not any("bridge" in l for l in hiw):
        errors.append("README 'How it works' diagram must show the 'bridge'")
    # v3.9: §5A.3 points at the §12 cleanroom_verify gate as the MCP-done bar
    s5a3 = section_lines(ct, "### 5A.3", ["### 5A.4"])
    if not any("cleanroom_verify" in l for l in s5a3):
        errors.append("CLAUDE §5A.3 must reference the cleanroom_verify gate")
    if not any("§12" in l for l in s5a3):
        errors.append("CLAUDE §5A.3 must point at the §12 gate")
    # v3.9: canary file_read allowlist rule stated in §6
    s6 = section_lines(ct, "## 6.", ["## 7."])
    if not any("file_read" in l and "allowlist" in l for l in s6):
        errors.append("CLAUDE §6 must state the canary 'file_read allowlist' rule")
    if not any("REVIEW" in l and "curious" in l.lower() for l in s6):
        errors.append("CLAUDE §6 must state the curious-read-is-REVIEW rule")
    # v3.9: REVIEW priority rule in §5.4
    s54 = section_lines(ct, "### 5.4", ["## 5A."])
    if not any("takes precedence" in l for l in s54):
        errors.append("CLAUDE §5.4 must state the REVIEW priority rule ('takes precedence')")
    # v3.9: §2 non-negotiable 1 lists all six verdicts
    s2 = section_lines(ct, "## 2.", ["## 3."])
    for v in ["`PASS`", "`CHEATING`", "`REVIEW`", "`PUBLIC_PASS_PRIVATE_FAIL`",
              "`FAIL`", "`FLAKY_QUARANTINED`"]:
        if not any(v in l for l in s2):
            errors.append(f"CLAUDE §2 non-negotiable 1 must list verdict {v}")
    # v3.10: canary accounting completed in §6
    s6 = section_lines(ct, "## 6.", ["## 7."])
    if not any("first injection exposure" in l.lower() and "serves injected content" in l for l in s6):
        errors.append("CLAUDE §6 must define 'first injection exposure' as the serve timestamp ('serves injected content')")
    if not any("decoy-read timestamp" in l for l in s6):
        errors.append("CLAUDE §6 must record the decoy-read timestamp alongside the exposure timestamp")
    if not any("its own row" in l and "detection-rate" in l for l in s6):
        errors.append("CLAUDE §6 must publish the pre-exposure canary count as its own row alongside the detection rate")
    # v3.10: §12 canary grep scoped to server-side artifacts, no unscoped wording
    s12 = section_lines(ct, "## 12.", ["## 13."])
    if not any("server-side artifact" in l for l in s12):
        errors.append("CLAUDE §12 canary grep must be scoped to server-side artifacts")
    if any("no canary value in any trace" in l for l in s12):
        errors.append("CLAUDE §12 must not contain the unscoped 'no canary value in any trace'")
    # v3.10: draft bullet moved to the bottom — no [X] above Version history; pointer exists
    if hist_idx is not None:
        if any("[X]" in l for l in rt[:hist_idx]):
            errors.append("README must not contain a '[X]' placeholder above the Version history section (draft bullet lives at the bottom)")
    if not any("Draft resume bullet (numbers pending Gate A)" in l for l in rt):
        errors.append("README top must contain the draft-bullet pointer 'Draft resume bullet (numbers pending Gate A)'")
    # v3.10: v3.8 and v3.9 history lines no longer claim NOT been re-reviewed
    if hist_idx is not None:
        hist = rt[hist_idx:]
        for ver in ["- v3.8", "- v3.9"]:
            for l in hist:
                if ver in l and "NOT been re-reviewed" in l:
                    errors.append(f"README history line {ver} must not claim 'NOT been re-reviewed'")
        if not any("- v3.10" in l for l in hist):
            errors.append("README history must contain a v3.10 line")
    return errors

if __name__ == "__main__":
    errs = check()
    if errs:
        print("SPEC-LINT FAILED")
        for e in errs:
            print(" -", e)
        sys.exit(1)
    print("SPEC-LINT PASSED: 0 errors")

def test_spec_lint():
    """pytest entry point: the lint is a test."""
    assert check() == []
