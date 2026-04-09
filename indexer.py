# indexer.py
"""
Builds and serialises the MasterIndex from scanned FileRecords.
"""

import json
import logging
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from file_agent import FileRecord, MasterIndex, ERAS

log = logging.getLogger("Indexer")


class IndexBuilder:
    """Aggregate FileRecords into a MasterIndex."""

    def __init__(self, root: str):
        self.root = root
        self.index = MasterIndex(
            generated_at=datetime.now(tz=timezone.utc).isoformat(),
            root_path=str(Path(root).resolve()),
        )

    def build(
        self,
        records: list[FileRecord],
        errors:  list[dict],
        dir_count: int,
    ) -> MasterIndex:
        idx = self.index
        idx.total_files = len(records)
        idx.total_dirs  = dir_count
        idx.errors      = errors
        idx.files       = records

        for rec in records:
            idx.total_size += rec.size_bytes

            # ── group by era ──────────────────────────────────────────────────
            idx.by_era[rec.era].append(rec.relative_path)

            # ── group by full data type (e.g. Image/JPEG) ─────────────────────
            idx.by_type[rec.data_type].append(rec.relative_path)

            # ── group by top-level category (e.g. Image) ──────────────────────
            idx.by_category[rec.data_category].append(rec.relative_path)

            # ── group by year ─────────────────────────────────────────────────
            idx.by_year[str(rec.creation_year)].append(rec.relative_path)

        idx.statistics = self._compute_stats(records)
        log.info("Index built: %d files, %d dirs", idx.total_files, idx.total_dirs)
        return idx

    def build_from_jsonl(
        self,
        jsonl_path: str,
        errors: list[dict],
        dir_count: int,
        *,
        include_files: bool = False,
        include_group_paths: bool = False,
    ) -> MasterIndex:
        """
        Build index incrementally from a JSONL stream to keep RAM usage low.

        Args:
            jsonl_path: path to scanner JSONL output
            errors: scan errors gathered during scan
            dir_count: number of traversed directories
            include_files: store full FileRecord list in idx.files
            include_group_paths: store per-group relative path lists in by_* maps
        """
        idx = self.index
        idx.total_dirs = dir_count
        idx.errors = errors

        by_era = defaultdict(lambda: {"count": 0, "size": 0})
        by_cat = defaultdict(lambda: {"count": 0, "size": 0})
        by_ext = defaultdict(int)
        by_confidence: dict[str, int] = defaultdict(int)
        by_date_source: dict[str, int] = defaultdict(int)

        largest = 0
        smallest: Optional[int] = None
        total_size = 0
        total_files = 0

        valid_fields = set(FileRecord.__dataclass_fields__.keys())

        with open(jsonl_path, "r", encoding="utf-8") as f:
            for line_num, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    filtered = {k: v for k, v in raw.items() if k in valid_fields}
                    filtered.setdefault("extra_meta", {})
                    rec = FileRecord(**filtered)
                except Exception:
                    log.debug("Skipped malformed JSONL record on line %d", line_num)
                    continue

                total_files += 1
                total_size += rec.size_bytes
                largest = max(largest, rec.size_bytes)
                smallest = rec.size_bytes if smallest is None else min(smallest, rec.size_bytes)

                by_era[rec.era]["count"] += 1
                by_era[rec.era]["size"] += rec.size_bytes
                by_cat[rec.data_category]["count"] += 1
                by_cat[rec.data_category]["size"] += rec.size_bytes
                by_ext[rec.extension] += 1
                by_confidence[rec.date_confidence] += 1
                top_source = rec.date_source.split(":")[0] if rec.date_source else "Unknown"
                by_date_source[top_source] += 1

                if include_group_paths:
                    idx.by_era[rec.era].append(rec.relative_path)
                    idx.by_type[rec.data_type].append(rec.relative_path)
                    idx.by_category[rec.data_category].append(rec.relative_path)
                    idx.by_year[str(rec.creation_year)].append(rec.relative_path)

                if include_files:
                    idx.files.append(rec)

        from scanner import human_size
        top_ext = sorted(by_ext.items(), key=lambda x: x[1], reverse=True)[:10]

        idx.total_files = total_files
        idx.total_size = total_size
        idx.statistics = {
            "total_size_human": human_size(total_size),
            "largest_file": largest,
            "smallest_file": smallest or 0,
            "average_size": int(total_size / total_files) if total_files else 0,
            "era_breakdown": {
                era: {**v, "size_human": human_size(v["size"])}
                for era, v in by_era.items()
            },
            "category_breakdown": {
                cat: {**v, "size_human": human_size(v["size"])}
                for cat, v in by_cat.items()
            },
            "top_extensions": [
                {"extension": ext or "(no ext)", "count": cnt}
                for ext, cnt in top_ext
            ],
            "error_count": len(errors),
            "date_confidence": dict(by_confidence),
            "date_sources": dict(by_date_source),
        }
        log.info("Streaming index built: %d files, %d dirs", idx.total_files, idx.total_dirs)
        return idx

    # ── stats ─────────────────────────────────────────────────────────────────

    def _compute_stats(self, records: list[FileRecord]) -> dict:
        if not records:
            return {}

        sizes  = [r.size_bytes for r in records]
        by_era = defaultdict(lambda: {"count": 0, "size": 0})
        by_cat = defaultdict(lambda: {"count": 0, "size": 0})
        by_ext = defaultdict(int)

        for r in records:
            by_era[r.era]["count"] += 1
            by_era[r.era]["size"]  += r.size_bytes
            by_cat[r.data_category]["count"] += 1
            by_cat[r.data_category]["size"]  += r.size_bytes
            by_ext[r.extension] += 1

    # In _compute_stats(), ADD this block before the return statement:

        # ── Date source confidence breakdown ──────────────────
        by_confidence: dict[str, int] = defaultdict(int)
        by_date_source: dict[str, int] = defaultdict(int)

        for r in records:
            by_confidence[r.date_confidence] += 1
            # Simplify source to top-level (e.g. "EXIF:DateTimeOriginal" → "EXIF")
            top_source = r.date_source.split(":")[0]
            by_date_source[top_source] += 1

        # Add to the returned dict:
        return {
        }

        from scanner import human_size

        top_ext = sorted(by_ext.items(), key=lambda x: x[1], reverse=True)[:10]

        return {
            "total_size_human": human_size(sum(sizes)),
            "largest_file":     max(sizes),
            "smallest_file":    min(sizes),
            "average_size":     int(sum(sizes) / len(sizes)),
            "era_breakdown":    {
                era: {**v, "size_human": human_size(v["size"])}
                for era, v in by_era.items()
            },
            "category_breakdown": {
                cat: {**v, "size_human": human_size(v["size"])}
                for cat, v in by_cat.items()
            },
            "top_extensions": [
                {"extension": ext or "(no ext)", "count": cnt}
                for ext, cnt in top_ext
            ],
            "error_count": len(self.index.errors),
                        # ... existing keys ...
            "date_confidence": dict(by_confidence),
            "date_sources":    dict(by_date_source)
        }


# ─────────────────────────────────────────────────────────────────────────────
# SERIALISERS
# ─────────────────────────────────────────────────────────────────────────────

def _index_to_dict(idx: MasterIndex) -> dict:
    """Convert MasterIndex to a plain dict (JSON-safe)."""

    # ── Convert defaultdicts to plain dicts BEFORE asdict() sees them ─────────
    # asdict() calls type(obj)(...) on nested types which breaks defaultdict(lambda)
    idx_copy_fields = {}

    for f_name in idx.__dataclass_fields__:
        val = getattr(idx, f_name)

        if isinstance(val, defaultdict):
            # Convert defaultdict → plain dict, lists stay as lists
            idx_copy_fields[f_name] = {k: list(v) for k, v in val.items()}

        elif f_name == "files":
            # Convert list[FileRecord] → list[dict]
            idx_copy_fields[f_name] = [asdict(rec) for rec in val]

        elif isinstance(val, list) and val and hasattr(val[0], "__dataclass_fields__"):
            # Any other list of dataclasses
            idx_copy_fields[f_name] = [asdict(item) for item in val]

        else:
            # Scalars, strings, plain dicts, etc.
            idx_copy_fields[f_name] = val

    return idx_copy_fields


def save_json(idx: MasterIndex, output_path: str, indent: int = 2) -> None:
    data = _index_to_dict(idx)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent, default=str, ensure_ascii=False)
    log.info("JSON index saved → %s", output_path)


def save_markdown(idx: MasterIndex, output_path: str) -> None:
    from scanner import human_size
    lines = []
    add = lines.append

    add(f"# 📁 File System Master Index")
    add(f"")
    add(f"> **Root:** `{idx.root_path}`  ")
    add(f"> **Generated:** {idx.generated_at}  ")
    add(f"> **Platform:** {idx.platform}  ")
    add(f"> **Agent Version:** {idx.agent_version}")
    add(f"")

    # ── Summary ───────────────────────────────────────────────────────────────
    add("## 📊 Summary")
    add("")
    add(f"| Metric | Value |")
    add(f"|--------|-------|")
    add(f"| Total Files | **{idx.total_files:,}** |")
    add(f"| Total Directories | **{idx.total_dirs:,}** |")
    add(f"| Total Size | **{idx.statistics.get('total_size_human', 'N/A')}** |")
    add(f"| Errors | {len(idx.errors)} |")
    add("")

    # ── Era Breakdown ─────────────────────────────────────────────────────────
    add("## 🕰️ Files by Era")
    add("")
    add("| Era | Files | Size |")
    add("|-----|------:|-----:|")
    era_data = idx.statistics.get("era_breakdown", {})
    for era_name in [e["name"] for e in __import__("file_agent").ERAS]:
        if era_name in era_data:
            e = era_data[era_name]
            add(f"| {era_name} | {e['count']:,} | {e['size_human']} |")
    add("")

    # ── Category Breakdown ────────────────────────────────────────────────────
    add("## 🗂️ Files by Category")
    add("")
    add("| Category | Files | Size |")
    add("|----------|------:|-----:|")
    cat_data = idx.statistics.get("category_breakdown", {})
    for cat, info in sorted(cat_data.items(), key=lambda x: x[1]["count"], reverse=True):
        add(f"| {cat} | {info['count']:,} | {info['size_human']} |")
    add("")

    # ── Top Extensions ────────────────────────────────────────────────────────
    add("## 🔝 Top Extensions")
    add("")
    add("| Extension | Count |")
    add("|-----------|------:|")
    for entry in idx.statistics.get("top_extensions", []):
        add(f"| `{entry['extension']}` | {entry['count']:,} |")
    add("")

    # ── Era Detail Sections ───────────────────────────────────────────────────
    if idx.files:
        add("## 📂 Era × Type Detail")
        add("")
        era_type: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        for rec in idx.files:
            era_type[rec.era][rec.data_category].append(rec.name)

        for era_name in [e["name"] for e in __import__("file_agent").ERAS]:
            if era_name not in era_type:
                continue
            add(f"### 🕰️ {era_name}")
            add("")
            for cat in sorted(era_type[era_name]):
                files = era_type[era_name][cat]
                add(f"<details><summary>📁 {cat} ({len(files):,} files)</summary>")
                add("")
                add("| File | Type |")
                add("|------|------|")
                for rec in idx.files:
                    if rec.era == era_name and rec.data_category == cat:
                        add(f"| `{rec.relative_path}` | {rec.data_subtype} |")
                add("")
                add("</details>")
                add("")
    else:
        add("## 📂 Era × Type Detail")
        add("")
        add("_Detail section omitted (streaming mode without full in-memory file list)._")
        add("")

    # ── Errors ────────────────────────────────────────────────────────────────
    if idx.errors:
        add("## ⚠️ Errors")
        add("")
        for err in idx.errors:
            add(f"- `{err['path']}` — {err['error']}")
        add("")

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log.info("Markdown index saved → %s", output_path)


def save_csv(idx: MasterIndex, output_path: str) -> None:
    import csv
    fields = [
        "name", "extension", "relative_path", "data_type",
        "data_category", "data_subtype", "era", "creation_year",
        "created_time", "modified_time", "size_bytes", "size_human",
        "mime_type", "md5_hash", "is_hidden", "is_symlink", "permissions",
    ]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for rec in idx.files:
            # asdict() is safe here because FileRecord has no defaultdict fields
            writer.writerow(asdict(rec))
    log.info("CSV index saved → %s", output_path)