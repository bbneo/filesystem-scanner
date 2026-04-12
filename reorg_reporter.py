# reorg_reporter.py
"""
Generates human-readable reorganization reports
in Markdown, JSON, and shell-script formats.
"""

import json
import logging
from pathlib import Path
from dataclasses import asdict
from collections import defaultdict

from reorganizer import ReorgPlan, MoveOperation
from file_agent import ERAS

log = logging.getLogger("ReorgReporter")


# ─────────────────────────────────────────────────────────────────────────────
# MARKDOWN REPORT
# ─────────────────────────────────────────────────────────────────────────────

def save_reorg_markdown(plan: ReorgPlan, output_path: str, *, copy: bool = False) -> None:
    lines = []
    add   = lines.append

    add("# 🗂️ File System Reorganization Plan")
    add("")
    add("> ⚠️ **This is a DRY-RUN proposal. No files have been moved.**")
    add("> Review carefully before executing.")
    add("")
    add(f"| | |")
    add(f"|---|---|")
    add(f"| **Scan Root** | `{plan.scan_root}` |")
    add(f"| **Proposed Root** | `{plan.proposed_root}` |")
    add(f"| **Generated** | {plan.generated_at} |")
    add(f"| **Total Operations** | {plan.total_operations:,} |")
    add(f"| **Total Data** | {plan.statistics.get('total_size_human')} |")
    add(f"| **Conflicts** | {plan.statistics.get('conflict_count')} |")
    add("")

    # ── Proposed Tree ─────────────────────────────────────────────────────────
    add("## 🌳 Proposed Directory Structure")
    add("")
    add("```")
    add(f"{Path(plan.proposed_root).name}/")
    _render_tree(plan.new_tree, lines, prefix="  ")
    add("```")
    add("")

    # ── Era Breakdown ─────────────────────────────────────────────────────────
    add("## 🕰️ Moves by Era")
    add("")
    add("| Era | Files to Move |")
    add("|-----|-------------:|")
    for era in [e["name"] for e in ERAS]:
        count = plan.statistics["by_era"].get(era, 0)
        if count:
            add(f"| {era} | {count:,} |")
    add("")

    # ── Subject Breakdown ─────────────────────────────────────────────────────
    add("## 🏷️ Top Subjects Identified")
    add("")
    add("| Subject | Files |")
    add("|---------|------:|")
    for subj, cnt in plan.statistics.get("top_subjects", []):
        add(f"| {subj} | {cnt:,} |")
    add("")

    # ── Era × Subject Detail ──────────────────────────────────────────────────
    add("## 📋 Detailed Move Plan (Era × Subject)")
    add("")

    era_subject: dict[str, dict[str, list[MoveOperation]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for op in plan.operations:
        era_subject[op.era][op.subject].append(op)

    for era in [e["name"] for e in ERAS]:
        if era not in era_subject:
            continue
        add(f"### 🕰️ {era}")
        add("")
        for subject in sorted(era_subject[era]):
            ops = era_subject[era][subject]
            add(f"<details>")
            add(f"<summary>📁 {subject} &nbsp;({len(ops):,} files)</summary>")
            add("")
            add("| Current Location | Proposed Location | Type | Size |")
            add("|------------------|-------------------|------|-----:|")
            for op in ops[:200]:  # cap at 200 rows per section
                from scanner import human_size
                add(
                    f"| `{op.relative_src}` "
                    f"| `{op.relative_dst}` "
                    f"| {op.data_category} "
                    f"| {human_size(op.size_bytes)} |"
                )
            if len(ops) > 200:
                add(f"")
                add(f"> … and {len(ops)-200:,} more files")
            add("")
            add("</details>")
            add("")

    # ── Conflicts ─────────────────────────────────────────────────────────────
    if plan.conflicts:
        add("## ⚡ Conflicts (Auto-Resolved)")
        add("")
        add("These files had naming conflicts and were auto-renamed:")
        add("")
        add("| Original | Resolved Destination | Note |")
        add("|----------|----------------------|------|")
        for op in plan.conflicts:
            add(f"| `{op.relative_src}` | `{op.relative_dst}` | {op.conflict_note} |")
        add("")

    # ── How to Execute ────────────────────────────────────────────────────────
    add("## ▶️ How to Execute This Plan")
    add("")
    add("```bash")
    add("# Option 1: Execute via the agent (recommended)")
    add("python reorg_main.py \\")
    add(f"    --index-json <path-to-master-index.json> \\")
    add(f"    --proposed-root {plan.proposed_root} \\")
    if copy:
        add(f"    --execute --copy   # copy only; originals stay in place")
    else:
        add(f"    --execute   # moves files; add --copy to preserve originals")
    add("")
    add("# Option 2: Run the generated shell script")
    add("bash reorg_moves.sh")
    add("```")
    add("")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log.info("Markdown report saved → %s", output_path)


def _render_tree(
    tree: dict,
    lines: list,
    prefix: str = "",
    is_last: bool = True,
) -> None:
    """Recursively render a tree dict as ASCII art."""
    items = [(k, v) for k, v in tree.items() if k != "__files__"]
    files = tree.get("__files__", [])

    for i, (key, subtree) in enumerate(items):
        connector = "└── " if (i == len(items) - 1 and not files) else "├── "
        lines.append(f"{prefix}{connector}{key}/")
        ext = "    " if connector.startswith("└") else "│   "
        _render_tree(subtree, lines, prefix + ext)

    if files:
        shown = files[:3]
        for j, fname in enumerate(shown):
            connector = "└── " if j == len(shown) - 1 and len(files) <= 3 else "├── "
            lines.append(f"{prefix}{connector}{fname}")
        if len(files) > 3:
            lines.append(f"{prefix}└── … ({len(files)} files total)")


# ─────────────────────────────────────────────────────────────────────────────
# JSON REPORT
# ─────────────────────────────────────────────────────────────────────────────

def save_reorg_json(plan: ReorgPlan, output_path: str) -> None:
    data = {
        "scan_root":        plan.scan_root,
        "proposed_root":    plan.proposed_root,
        "generated_at":     plan.generated_at,
        "total_operations": plan.total_operations,
        "statistics":       plan.statistics,
        "conflicts":        [asdict(op) for op in plan.conflicts],
        "operations": [
            {
                "source":       op.source,
                "destination":  op.destination,
                "era":          op.era,
                "subject":      op.subject,
                "data_category":op.data_category,
                "size_bytes":   op.size_bytes,
                "reason":       op.reason,
                "conflict":     op.conflict,
            }
            for op in plan.operations
        ],
    }
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    log.info("JSON plan saved → %s", output_path)


# ─────────────────────────────────────────────────────────────────────────────
# SHELL SCRIPT
# ─────────────────────────────────────────────────────────────────────────────

def save_shell_script(plan: ReorgPlan, output_path: str, *, copy: bool = False) -> None:
    lines = []
    add   = lines.append

    add("#!/usr/bin/env bash")
    add("# ════════════════════════════════════════════════════")
    add("# File System Reorganization Script")
    add(f"# Generated : {plan.generated_at}")
    add(f"# Scan root : {plan.scan_root}")
    add(f"# New root  : {plan.proposed_root}")
    add(f"# Operations: {plan.total_operations:,}")
    if copy:
        add("# Mode: COPY (originals preserved; uses cp -pn — no overwrite if dest exists)")
    else:
        add("# Mode: MOVE (originals leave scan tree; uses mv -n)")
    add("# ════════════════════════════════════════════════════")
    add("# ⚠️  REVIEW BEFORE RUNNING")
    add("# Run with: bash reorg_moves.sh")
    add("")
    add("set -euo pipefail")
    add(f'NEW_ROOT="{plan.proposed_root}"')
    add('echo "Starting reorganization …"')
    add("")

    current_era = None
    for op in plan.operations:
        if op.era != current_era:
            add(f"")
            add(f"# ── {op.era} ──────────────────────────────────────")
            current_era = op.era

        dest_dir = str(Path(op.destination).parent)
        add(f'mkdir -p "{dest_dir}"')
        if copy:
            add(f'cp -pn "{op.source}" "{op.destination}"')
        else:
            add(f'mv -n "{op.source}" "{op.destination}"')

    add("")
    add('echo "✅ Reorganization complete!"')

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    # Make executable
    import os
    os.chmod(output_path, 0o755)
    log.info("Shell script saved → %s", output_path)