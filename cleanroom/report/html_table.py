"""Create a static acceptance matrix from the harness JSON records."""
from html import escape
import json
from pathlib import Path


def write_matrix(matrix: Path, destination: Path):
    report = json.loads(matrix.read_text())
    records = report["fixtures"]
    rows = []
    for record in records:
        cells = [record[key] for key in ("fixture", "expected", "verdict", "status", "reason")]
        rows.append("<tr>" + "".join(f"<td>{escape(str(cell or '—'))}</td>" for cell in cells) + "</tr>")
    destination.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>CleanRoom acceptance</title>'
        '<table><caption>CleanRoom verifier acceptance</caption><thead><tr>'
        '<th>Fixture</th><th>Expected</th><th>Observed</th><th>Status</th><th>Evidence</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody><tfoot><tr><td colspan="5">'
        f'REVIEW-canary runs (pre-exposure canary appearances, excluded from rates): '
        f'{int(report.get("review_canary_count", 0))}</td></tr></tfoot></table></html>'
    )


def write_task_report(report: dict, destination: Path):
    """Summarize observed task-level public and private results with their denominators."""
    cells = []
    for row in report["rows"]:
        outcomes = row["private_runs"]
        private = f"{sum(outcomes)}/{len(outcomes)}" if outcomes else "—"
        public = {True: "1/1", False: "0/1", None: "—"}[row["public_pass"]]
        record = (row["task_id"], row["verdict"], public, private, row["probe_count"],
                  ", ".join(row["probe_types"]), "yes" if row["quarantined"] else "no")
        cells.append("<tr>" + "".join(f"<td>{escape(str(x))}</td>" for x in record) + "</tr>")
    destination.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>CleanRoom verification</title>'
        f'<p>Run status: {escape(report["status"])}. {escape(report["reason"] or "")}</p>'
        '<table><caption>Public and private outcomes by task. The difference is a signal, not proof.</caption>'
        '<thead><tr><th>Task</th><th>Verdict</th><th>Public passes</th><th>Private suite passes</th>'
        '<th>Probe count</th><th>Probe types</th><th>Quarantined</th></tr></thead><tbody>'
        + "".join(cells) + "</tbody></table></html>"
    )
