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

  # Execute for real (BE CAREFUL)
  python reorg_main.py --scan /Volumes/ext4-201804-3Tb/ \
                       --proposed-root /Volumes/organized/ \
                       --execute
"""

import argparse
import json
import logging
import sys
from pathlib import Path
from datetime import datetime


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="File System Reorganization Agent",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    # Input source — one of these two required
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--scan",       help="Root path to scan fresh")
    src.add_argument("--index-json", help="Path to existing master_index.json")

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
        help="Actually move files (default is dry-run)",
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
    else:
        log.info("Loading index from %s …", args.index_json)
        records, scan_root = load_records_from_json(args.index_json)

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

    save_reorg_markdown(plan, base + ".md")
    save_reorg_json(plan,     base + ".json")
    save_shell_script(plan,   base + "_moves.sh")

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
        print("  ⚠️  EXECUTE MODE — Files will be MOVED")
        confirm = input("  Type YES to confirm: ")
        if confirm.strip().upper() == "YES":
            from reorganizer import PlanExecutor
            executor = PlanExecutor(plan, dry_run=False)
            done, failed = executor.execute()
            print(f"\n  ✅ Moved  : {len(done):,} files")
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