"""Build a static, validated report from the editor matrix artifacts."""
from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parent.parent
EDITORS = json.loads((ROOT / "config/editors.lock.json").read_text())
WORKLOADS = ("plain", "ansi", "seq")
NUMBERS = ("bytes", "shellSeconds", "settleSeconds", "endToEndSeconds", "throughputMiBps",
           "editorCpuSeconds", "editorCpuPercent")


def _finite(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def validate_result(data: dict, editor_id: str) -> dict:
    """Reject incomplete measurements instead of interpreting them as zero."""
    if not isinstance(data, dict) or not isinstance(data.get("editor"), dict) or data["editor"].get("id") != editor_id:
        raise ValueError(f"{editor_id}: result has the wrong editor identity")
    trials = data.get("trials")
    if not isinstance(trials, list) or not trials:
        raise ValueError(f"{editor_id}: result has no trials")
    for index, trial in enumerate(trials, 1):
        if not isinstance(trial, dict) or trial.get("valid") is not True:
            raise ValueError(f"{editor_id}: trial {index} is invalid")
        workloads = trial.get("workloads")
        if not isinstance(workloads, list) or [w.get("name") for w in workloads] != list(WORKLOADS):
            raise ValueError(f"{editor_id}: trial {index} does not contain every workload")
        for workload in workloads:
            for key in NUMBERS:
                if not _finite(workload.get(key)) or workload[key] < 0:
                    raise ValueError(f"{editor_id}: trial {index} {workload['name']} has invalid {key}")
            if workload["endToEndSeconds"] <= 0 or workload["bytes"] <= 0:
                raise ValueError(f"{editor_id}: trial {index} {workload['name']} has an empty interval")
            if workload["endToEndSeconds"] + 1e-9 < workload["shellSeconds"]:
                raise ValueError(f"{editor_id}: trial {index} {workload['name']} ends before the shell finished")
    if not isinstance(data.get("protocol"), dict) or not isinstance(data.get("host"), dict):
        raise ValueError(f"{editor_id}: result is missing protocol or host metadata")
    return data


def load_results(results_root: Path, editors: list[dict] = EDITORS) -> list[dict]:
    """Load exactly one valid result for every editor in the checked-in matrix."""
    found: dict[str, Path] = {}
    for path in results_root.glob("terminal-*/results.json"):
        try:
            editor_id = json.loads(path.read_text())["editor"]["id"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as error:
            raise ValueError(f"malformed benchmark artifact {path}: {error}") from error
        if path.parent.name != f"terminal-{editor_id}":
            raise ValueError(f"artifact directory does not match editor {editor_id}: {path}")
        if editor_id in found:
            raise ValueError(f"duplicate benchmark artifact for {editor_id}")
        found[editor_id] = path
    expected = {editor["id"] for editor in editors}
    if found.keys() != expected:
        raise ValueError(f"editor artifacts do not match the matrix (missing: {sorted(expected - found.keys())}; "
                         f"extra: {sorted(found.keys() - expected)})")
    return [{"editor": editor, "data": validate_result(json.loads(found[editor["id"]].read_text()), editor["id"])}
            for editor in editors]


def summarize(data: dict) -> dict:
    """Median of every metric per workload across trials."""
    summary = {}
    for name in WORKLOADS:
        rows = [next(w for w in trial["workloads"] if w["name"] == name) for trial in data["trials"]]
        summary[name] = {key: statistics.median(row[key] for row in rows) for key in NUMBERS}
        peaks = [row["peakPssBytes"] for row in rows if _finite(row.get("peakPssBytes"))]
        summary[name]["peakPssBytes"] = statistics.median(peaks) if peaks else None
    return summary


def build_bar_chart(entries: list[dict], workload: str) -> str:
    """Horizontal bars of median end-to-end seconds; shorter is faster."""
    ordered = sorted(entries, key=lambda e: e["summary"][workload]["endToEndSeconds"])
    width, row, left, right, top = 900, 30, 230, 90, 30
    height = top + row * len(ordered) + 20
    maximum = max(e["summary"][workload]["endToEndSeconds"] for e in ordered) or 1
    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" xmlns="http://www.w3.org/2000/svg" '
             f'aria-label="Median end-to-end seconds for the {workload} workload, shorter is faster">',
             f'<text class="axis-label" x="{left}" y="18">Median end-to-end seconds (shorter is faster)</text>']
    for index, entry in enumerate(ordered):
        value = entry["summary"][workload]["endToEndSeconds"]
        y = top + index * row
        bar = max(1.0, (width - left - right) * value / maximum)
        kind = "standalone" if entry["kind"] == "standalone" else "integrated"
        parts.append(f'<text class="editor" x="{left - 10}" y="{y + 19}" text-anchor="end">{html.escape(entry["name"])}</text>')
        parts.append(f'<rect class="bar {kind}" x="{left}" y="{y + 6}" width="{bar:.1f}" height="{row - 12}" rx="3">'
                     f'<title>{html.escape(entry["name"])}: {value:.2f} s</title></rect>')
        parts.append(f'<text class="value" x="{left + bar + 6:.1f}" y="{y + 19}">{value:.2f} s</text>')
    parts.append("</svg>")
    return "".join(parts)


def _mib(value) -> str:
    return "–" if value is None else f"{value / 1048576:.0f} MiB"


def build_report(results: list[dict], output: Path, run_url: str, commit: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    raw_dir = output / "raw"
    raw_dir.mkdir(exist_ok=True)
    entries = []
    for item in results:
        editor, data = item["editor"], item["data"]
        filename = f"{editor['id']}.json"
        (raw_dir / filename).write_text(json.dumps(data, indent=2) + "\n")
        entries.append({"id": editor["id"], "name": editor["name"], "version": editor["version"],
                        "kind": editor["terminal"]["kind"], "summary": summarize(data),
                        "trials": len(data["trials"]), "raw": f"raw/{filename}",
                        "terminalSizes": sorted({t["readiness"].get("terminalSize") or "?" for t in data["trials"]})})
    report = {"complete": True, "runUrl": run_url, "commit": commit, "editors": entries}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    descriptions = {w["name"]: w["description"] for w in results[0]["data"]["trials"][0]["workloads"]}
    sizes = {w["name"]: w["bytes"] for w in results[0]["data"]["trials"][0]["workloads"]}
    sections = []
    for workload in WORKLOADS:
        rows = []
        for entry in sorted(entries, key=lambda e: e["summary"][workload]["endToEndSeconds"]):
            s = entry["summary"][workload]
            rows.append(
                f"<tr><th scope=\"row\">{html.escape(entry['name'])}</th><td>{html.escape(entry['version'])}</td>"
                f"<td>{s['endToEndSeconds']:.2f} s</td><td>{s['throughputMiBps']:.1f}</td>"
                f"<td>{s['shellSeconds']:.2f} s</td><td>{s['settleSeconds']:.2f} s</td>"
                f"<td>{s['editorCpuSeconds']:.2f} s</td><td>{_mib(s['peakPssBytes'])}</td>"
                f"<td>{html.escape(', '.join(entry['terminalSizes']))}</td>"
                f"<td><a href=\"{html.escape(entry['raw'])}\" download>JSON</a></td></tr>")
        sections.append(
            f"<section><h2>{workload}: {html.escape(descriptions[workload])}</h2>"
            f"<p>{sizes[workload] / 1048576:.1f} MiB of output.</p>"
            f"<div class=\"chart-scroll\">{build_bar_chart(entries, workload)}</div>"
            "<div class=\"scroll\"><table><thead><tr><th>Terminal</th><th>Version</th><th>End-to-end</th>"
            "<th>MiB/s</th><th>Shell finished</th><th>Settle after</th><th>Editor CPU</th><th>Peak PSS</th>"
            "<th>Rows×cols</th><th>Raw</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>")
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LVCE terminal benchmark</title><style>
:root{{font:16px/1.5 system-ui,sans-serif;color:#17212b;background:#f4f7fa}}body{{max-width:1150px;margin:3rem auto;padding:0 1rem}}
.note{{padding:1rem;background:#e8f1fa;border-radius:.5rem}}.scroll,.chart-scroll{{overflow-x:auto}}
table{{border-collapse:collapse;width:100%;background:white;margin:1rem 0 2.5rem}}th,td{{padding:.55rem;border-bottom:1px solid #d7e0e8;text-align:left}}
th{{background:#e8f1fa}}code{{overflow-wrap:anywhere}}a{{color:#0759a5}}
.chart-scroll{{background:white;border:1px solid #d7e0e8;border-radius:.5rem}}.chart{{display:block;width:100%;min-width:700px;height:auto}}
.editor,.value,.axis-label{{font:12px system-ui,sans-serif;fill:#17212b}}.axis-label{{font-weight:600}}
.bar.integrated{{fill:#0759a5}}.bar.standalone{{fill:#8a9aa9}}
</style></head><body><main><h1>LVCE terminal benchmark</h1>
<p>Latest complete run: <a href="{html.escape(run_url, quote=True)}">GitHub Actions run</a> · commit <code>{html.escape(commit)}</code></p>
<p class="note">Each workload runs inside the terminal's own shell, so the shell only finishes when the terminal has consumed the output.
<b>End-to-end</b> adds the time until the editor process tree is quiet again (below the configured CPU threshold), which captures
rendering that continues after the shell is done. <b>Editor CPU</b> covers the editor process tree over the end-to-end interval,
excluding the shell and the command it runs. Values are medians of the trials. Blue bars are editor-integrated terminals, grey bars are
standalone terminals included as a reference. All runs use Xvfb with software rendering, so GPU-accelerated renderers do not get a GPU.</p>
{''.join(sections)}
<p><a href="report.json">Download complete report JSON</a></p></main></body></html>
"""
    (output / "index.html").write_text(page)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "results/editors")
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp/pages")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--commit", default="")
    args = parser.parse_args()
    results = load_results(args.input)
    build_report(results, args.output, args.run_url, args.commit)
    print(f"Built a complete report for {len(results)} terminals at {args.output}")


if __name__ == "__main__":
    main()
