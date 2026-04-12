#!/usr/bin/env python3
# reorg_main.py
"""
Reorganization Agent Entry Point

Usage:
  # Dry-run from a fresh scan
  python reorg_main.py --scan /Volumes/ext4-201804-3Tb/ \
                       --proposed-root /Volumes/organized/

  # Dry-run from an existing index JSON
  python reorg_main.py --index-json ./reports/master_index.json \
                       --proposed-root /Volumes/organized/

  # Dry-run from scanner JSONL (streaming scan output)
  python reorg_main.py --index-jsonl ./fs_index/scan_records_YYYYMMDD_HHMMSS.jsonl \
                       --proposed-root /Volumes/organized/

  # Execute for real (BE CAREFUL) — moves originals out of the scan tree
  python reorg_main.py --scan /Volumes/ext4-201804-3Tb/ \
                       --proposed-root /Volumes/organized/ \
                       --execute

  # Execute without removing originals (copy into proposed tree)
  python reorg_main.py --scan /Volumes/ext4-201804-3Tb/ \
                       --proposed-root /Volumes/organized/ \
                       --execute --copy
"""

import argparse
import json
import logging
import sys
import dataclasses
from pathlib import Path
from datetime import datetime


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="File System Reorganization Agent",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # Input source — one of these two required
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--scan",        help="Root path to scan fresh")
    src.add_argument("--index-json",  help="Path to existing master_index.json")
    src.add_argument("--index-jsonl", help="Path to streaming scanner JSONL records")

    p.add_argument(
        "--proposed-root", required=True,
        help="Root directory for the reorganized structure",
    )
    p.add_argument(
        "--output-dir", default="./reorg_reports",
        help="Where to write plan reports",
    )
    p.add_argument(
        "--execute", action="store_true",
        help="Apply the plan: move or copy files (default is dry-run)",
    )
    p.add_argument(
        "--copy", action="store_true",
        help="With --execute, copy files instead of moving (originals stay in place)",
    )
    p.add_argument(
        "--skip-categories", nargs="+",
        default=["System", "Executable"],
        help="File categories to leave in place",
    )
    p.add_argument(
        "--min-size-kb", type=int, default=0,
        help="Skip files smaller than this size (KB)",
    )
    p.add_argument(
        "--log-level", default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return p.parse_args()


def load_records_from_json(json_path: str):
    """Re-hydrate FileRecord objects from a saved master index JSON."""
    from file_agent import FileRecord
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    records = []
    for fd in data.get("files", []):
        fd.pop("extra_meta", None)  # avoid unexpected keys
        try:
            records.append(FileRecord(**fd))
        except TypeError:
            pass
    return records, data.get("root_path", "")


def load_records_from_jsonl(jsonl_path: str, scan_root: str | None = None):
    """Re-hydrate FileRecord objects from scanner JSONL output."""
    from file_agent import FileRecord

    valid_fields = {f.name for f in dataclasses.fields(FileRecord)}
    records = []
    with open(jsonl_path, encoding="utf-8") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                filtered = {k: v for k, v in data.items() if k in valid_fields}
                filtered.setdefault("extra_meta", {})
                records.append(FileRecord(**filtered))
            except Exception:
                log.debug("Skipped malformed JSONL record on line %d", line_num)
                continue

    detected_root = scan_root or ""
    if not detected_root and records:
        try:
            sample = Path(records[0].path)
            rel = Path(records[0].relative_path)
            detected_root = str(sample.parents[len(rel.parts) - 1]) if rel.parts else str(sample.parent)
        except Exception:
            detected_root = ""
    return records, detected_root


def main() -> None:
    args = parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    log = logging.getLogger("ReorgAgent")

    print("""
╔══════════════════════════════════════════════════════╗
║     🗂️  File System Reorganization Agent  🗂️          ║
║        Era × Subject Consolidation Planner           ║
╚══════════════════════════════════════════════════════╝
""")

    # ── Step 1: Get FileRecords ───────────────────────────────────────────────
    if args.scan:
        log.info("Scanning %s …", args.scan)
        from scanner import FileScanner
        scanner = FileScanner(args.scan, skip_hidden=True)
        records, errors, _ = scanner.scan()
        scan_root = args.scan
    elif args.index_json:
        log.info("Loading index from %s …", args.index_json)
        records, scan_root = load_records_from_json(args.index_json)
    else:
        log.info("Loading JSONL records from %s …", args.index_jsonl)
        records, scan_root = load_records_from_jsonl(args.index_jsonl)
        if not scan_root:
            log.warning(
                "Could not infer scan root from JSONL; using proposed root as fallback context."
            )
            scan_root = args.proposed_root

    log.info("Loaded %d file records.", len(records))

    # ── Step 2: Classify ──────────────────────────────────────────────────────
    from classifier import classify_all
    classified = classify_all(records)

    # ── Step 3: Build Plan ────────────────────────────────────────────────────
    from reorganizer import ReorgPlanner
    planner = ReorgPlanner(
        scan_root        = scan_root,
        proposed_root    = args.proposed_root,
        skip_categories  = set(args.skip_categories),
        min_size_bytes   = args.min_size_kb * 1024,
    )
    plan = planner.build_plan(classified)

    # ── Step 4: Save Reports ──────────────────────────────────────────────────
    from reorg_reporter import save_reorg_markdown, save_reorg_json, save_shell_script

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp   = datetime.now().strftime("%Y%m%d_%H%M%S")
    base    = str(out_dir / f"reorg_plan_{stamp}")

    save_reorg_markdown(plan, base + ".md", copy=args.copy)
    save_reorg_json(plan,     base + ".json")
    save_shell_script(plan,   base + "_moves.sh", copy=args.copy)

    # ── Step 5: Console Summary ───────────────────────────────────────────────
    print("\n" + "═" * 58)
    print("  REORGANIZATION PLAN SUMMARY")
    print("═" * 58)
    print(f"  Scan Root      : {plan.scan_root}")
    print(f"  Proposed Root  : {plan.proposed_root}")
    print(f"  Total Moves    : {plan.total_operations:,}")
    print(f"  Total Data     : {plan.statistics.get('total_size_human')}")
    print(f"  Conflicts      : {plan.statistics.get('conflict_count')}")
    print()
    print("  TOP SUBJECTS IDENTIFIED")
    print("  " + "─" * 50)
    for subj, cnt in plan.statistics.get("top_subjects", []):
        bar = "█" * int(cnt / max(plan.total_operations, 1) * 30)
        print(f"  {subj:<35} {cnt:>6,}  {bar}")
    print()
    print("  ERA BREAKDOWN")
    print("  " + "─" * 50)
    for era, cnt in sorted(
        plan.statistics["by_era"].items(),
        key=lambda x: x[1], reverse=True
    ):
        bar = "█" * int(cnt / max(plan.total_operations, 1) * 30)
        print(f"  {era:<30} {cnt:>6,}  {bar}")
    print()

    # ── Step 6: Execute (if requested) ───────────────────────────────────────
    if args.execute:
        if args.copy:
            print("  ⚠️  EXECUTE MODE — Files will be COPIED (originals preserved)")
        else:
            print("  ⚠️  EXECUTE MODE — Files will be MOVED from the scan tree")
        confirm = input("  Type YES to confirm: ")
        if confirm.strip().upper() == "YES":
            from reorganizer import PlanExecutor
            executor = PlanExecutor(plan, dry_run=False, copy=args.copy)
            done, failed = executor.execute()
            verb = "Copied " if args.copy else "Moved  "
            print(f"\n  ✅ {verb}: {len(done):,} files")
            print(f"  ❌ Failed : {len(failed)} files")
        else:
            print("  Cancelled.")
    else:
        print("  ℹ️  DRY-RUN — No files were moved.")
        print(f"  Reports saved to: {out_dir}")
        print("  To execute, re-run with --execute flag")

    print("═" * 58 + "\n")


if __name__ == "__main__":
    main()