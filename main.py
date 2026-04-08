# main.py — File System Analysis Agent – CLI
"""
Usage examples
--------------
# Basic scan, output JSON + Markdown
python main.py /path/to/scan

# Full options
python main.py /home/user/documents          \
    --output-dir ./reports                   \
    --formats json md csv                    \
    --hash                                   \
    --skip-hidden                            \
    --exclude-dirs .git __pycache__ venv     \
    --include-exts .py .md .txt              \
    --max-hash-size 50                       \
    --log-level DEBUG
"""

import argparse
import logging
import sys
import os
from pathlib import Path
from datetime import datetime


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="File System Analysis Agent — Era & Type Indexer",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("root", help="Root directory to scan")
    p.add_argument(
        "--output-dir", default="./fs_index",
        help="Directory where index files are written",
    )
    p.add_argument(
        "--formats", nargs="+", default=["json", "md"],
        choices=["json", "md", "csv"],
        help="Output formats to generate",
    )
    p.add_argument("--hash", action="store_true", help="Compute MD5 hashes")
    p.add_argument("--skip-hidden", action="store_true", help="Skip hidden files/dirs")
    p.add_argument(
        "--exclude-dirs", nargs="+",
        default=[".git", "__pycache__", "node_modules", ".venv", "venv"],
        help="Directory names to exclude",
    )
    p.add_argument("--include-exts", nargs="+", default=None,
                   help="Whitelist of extensions (e.g. .py .md)")
    p.add_argument("--exclude-exts", nargs="+", default=None,
                   help="Blacklist of extensions")
    p.add_argument("--max-hash-size", type=int, default=100,
                   help="Max file size (MB) to hash")
    p.add_argument("--log-level", default="INFO",
                   choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    # main.py — in parse_args(), add this line:
    p.add_argument(
        "--workers", type=int, default=0,
        help="Number of parallel scan workers (0 = auto, uses all CPU cores)",
    )
    # main.py — add to parse_args():
    p.add_argument(
        "--tmp-dir", default=".",
        help="Directory for temporary streaming file (needs free space)",
    )
    p.add_argument(
        "--scan-only", action="store_true",
        help="Only run scanner and keep streamed JSONL output; skip index building",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()

    # Configure logging
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    log = logging.getLogger("Agent")

    root = Path(args.root).resolve()
    if not root.exists():
        log.error("Root path does not exist: %s", root)
        sys.exit(1)

    # ── Banner ────────────────────────────────────────────────────────────────
    print("""
╔══════════════════════════════════════════════════════╗
║        📁  File System Analysis Agent  📁            ║
║         Era & Data-Type Master Indexer               ║
╚══════════════════════════════════════════════════════╝
""")
    log.info("Root path   : %s", root)
    log.info("Output dir  : %s", args.output_dir)
    log.info("Formats     : %s", args.formats)
    log.info("Compute hash: %s", args.hash)

    # ── Scan ──────────────────────────────────────────────────────────────────
    from scanner import FileScanner
    # scanner = FileScanner(
    #     str(root),
    #     compute_hash    = args.hash,
    #     skip_hidden     = args.skip_hidden,
    #     max_hash_size_mb= args.max_hash_size,
    #     exclude_dirs    = set(args.exclude_dirs),
    #     include_exts    = set(args.include_exts) if args.include_exts else None,
    #     exclude_exts    = set(args.exclude_exts) if args.exclude_exts else None,
    # )

    # main.py — in main(), update FileScanner construction:
    # scanner = FileScanner(
    #     str(root),
    #     compute_hash     = args.hash,
    #     skip_hidden      = args.skip_hidden,
    #     max_hash_size_mb = args.max_hash_size,
    #     exclude_dirs     = set(args.exclude_dirs),
    #     include_exts     = set(args.include_exts) if args.include_exts else None,
    #     exclude_exts     = set(args.exclude_exts) if args.exclude_exts else None,
    #     num_workers      = args.workers,    # ← ADD THIS LINE
    # )

    # main.py — update FileScanner construction:
    scanner = FileScanner(
        str(root),
        compute_hash     = args.hash,
        skip_hidden      = args.skip_hidden,
        max_hash_size_mb = args.max_hash_size,
        exclude_dirs     = set(args.exclude_dirs),
        include_exts     = set(args.include_exts) if args.include_exts else None,
        exclude_exts     = set(args.exclude_exts) if args.exclude_exts else None,
        num_workers      = args.workers,
        tmp_dir          = args.tmp_dir,
    )

    log.info("Scanning …")
    if args.scan_only:
        tmp_path, total_files, errors, dir_count = scanner.scan_to_jsonl()
        for e in errors:
            print(f"  ERROR: {e}")
        print("\n" + "═" * 56)
        print("  SCAN-ONLY COMPLETE")
        print("═" * 56)
        print(f"  Root          : {root}")
        print(f"  Total Files   : {total_files:,}")
        print(f"  Total Dirs    : {dir_count:,}")
        print(f"  Errors        : {len(errors)}")
        print(f"  JSONL output  : {tmp_path}")
        print("═" * 56 + "\n")
        return

    records, errors, dir_count = scanner.scan()

    # main.py — right after this line:
    #   records, errors, dir_count = scanner.scan()
    # ADD:
    for e in errors:
        print(f"  ERROR: {e}")

    log.info("Found %d files in %d directories (%d errors)",
             len(records), dir_count, len(errors))

    # ── Build Index ───────────────────────────────────────────────────────────
    from indexer import IndexBuilder, save_json, save_markdown, save_csv
    builder = IndexBuilder(str(root))
    index   = builder.build(records, errors, dir_count)

    # ── Output ────────────────────────────────────────────────────────────────
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    stamp   = datetime.now().strftime("%Y%m%d_%H%M%S")
    base    = out_dir / f"master_index_{stamp}"

    if "json" in args.formats:
        save_json(index, str(base) + ".json")
    if "md" in args.formats:
        save_markdown(index, str(base) + ".md")
    if "csv" in args.formats:
        save_csv(index, str(base) + ".csv")

    # ── Console Summary ───────────────────────────────────────────────────────
    print("\n" + "═" * 56)
    print("  MASTER INDEX SUMMARY")
    print("═" * 56)
    print(f"  Root          : {index.root_path}")
    print(f"  Total Files   : {index.total_files:,}")
    print(f"  Total Dirs    : {index.total_dirs:,}")
    print(f"  Total Size    : {index.statistics.get('total_size_human')}")
    print(f"  Errors        : {len(index.errors)}")
    print()
    print("  ERA BREAKDOWN")
    print("  " + "─" * 50)
    for era, info in index.statistics.get("era_breakdown", {}).items():
        bar_len  = int(info["count"] / max(index.total_files, 1) * 30)
        bar      = "█" * bar_len
        print(f"  {era:<28} {info['count']:>6,} files  {bar}")

    print()
    print("  CATEGORY BREAKDOWN")
    print("  " + "─" * 50)
    for cat, info in sorted(
        index.statistics.get("category_breakdown", {}).items(),
        key=lambda x: x[1]["count"], reverse=True
    ):
        print(f"  {cat:<20} {info['count']:>6,} files   {info['size_human']:>10}")

    print("\n" + "═" * 56)
    print(f"  Reports saved to: {out_dir}")
    print("═" * 56 + "\n")


if __name__ == "__main__":
    main()

