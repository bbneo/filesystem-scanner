# Scanning and reorganization workflows

This document describes practical workflows for `main.py` (scan + index) and `reorg_main.py` (reorganization plans and execution).

---

## 1. Small or medium tree (simple path)

In-memory scan, then master index under `./fs_index`:

```bash
python main.py "/path/to/root" --output-dir ./fs_index --formats json md
```

Reorganization (dry-run) from that summary JSON:

```bash
python reorg_main.py --index-json ./fs_index/master_index_YYYYMMDD_HHMMSS.json \
  --proposed-root "/path/to/organized_tree" --output-dir ./reorg_reports
```

---

## 2. Large tree (recommended): stream scan → index → keep JSONL

One pass: write JSONL internally, build the index from it, optionally keep the line file for later reorg:

```bash
python main.py "/path/to/root" \
  --output-dir ./fs_index \
  --stream-index \
  --keep-jsonl \
  --workers 4 \
  --formats json md
```

- Omit `--keep-jsonl` if you do not need `scan_records_*.jsonl` after the run (the temporary file is removed).
- Use `--include-files-in-index` or `--include-group-paths` only if you need those structures in the JSON output (higher memory use).

Reorganization from the **JSONL** you kept (use `--index-jsonl`, not `--index-json`):

```bash
python reorg_main.py --index-jsonl ./fs_index/scan_records_YYYYMMDD_HHMMSS.jsonl \
  --proposed-root "/path/to/organized_tree" --output-dir ./reorg_reports
```

---

## 3. Huge tree: scan only, then follow up later

If you only want the record stream first (no index reports in that run):

```bash
python main.py "/path/to/root" \
  --scan-only \
  --keep-jsonl \
  --output-dir ./fs_index \
  --workers 4
```

You can run reorg directly from the JSONL without rebuilding the master index:

```bash
python reorg_main.py --index-jsonl ./fs_index/scan_records_YYYYMMDD_HHMMSS.jsonl \
  --proposed-root "/path/to/organized_tree" --output-dir ./reorg_reports
```

To also produce `master_index_*.json` / `.md` in a later run, use `--stream-index` (and optionally `--keep-jsonl`) as in workflow 2.

---

## 4. Reorg without a new scan

Pick one input source:

| Input | Flag | Typical file |
|--------|------|----------------|
| Built summary | `--index-json` | `master_index_*.json` |
| Scanner stream | `--index-jsonl` | `scan_records_*.jsonl` |
| Fresh walk | `--scan` | root directory path |

Examples:

```bash
python reorg_main.py --index-json ./fs_index/master_index_20260409_094259.json \
  --proposed-root "/path/to/organized_tree" --output-dir ./reorg_reports
```

```bash
python reorg_main.py --index-jsonl ./fs_index/scan_records_20260409_094245.jsonl \
  --proposed-root "/path/to/organized_tree" --output-dir ./reorg_reports
```

Default is **dry-run**: no files are moved. Inspect `./reorg_reports/reorg_plan_*` before executing.

---

## 5. Execute moves (destructive)

After you trust the plan:

```bash
python reorg_main.py --index-jsonl ./fs_index/scan_records_....jsonl \
  --proposed-root "/path/to/organized_tree" \
  --execute
```

You will be prompted to type `YES` to confirm.

---

## 6. JSON vs JSONL

- **`master_index_*.json`** — one JSON document (totals, breakdowns, optional file lists). Use with `--index-json`.
- **`scan_records_*.jsonl`** — one JSON object per line (raw scan records). Use with `--index-jsonl`.

Using `--index-json` on a `.jsonl` file will fail with a parse error (“Extra data”), because `json.load()` expects a single document.

---

## 7. Operational notes

- **`--tmp-dir`** — directory for the temporary streaming file during `--stream-index` or `--scan-only`; needs enough free disk space.
- **`--workers`** — `0` means auto (all CPU cores). Lower values reduce concurrent I/O load (useful on slow or sensitive volumes).
- For maximum stability on macOS, prefer scanning **APFS** roots; third-party filesystem drivers can kernel-panic under heavy parallel reads. Adjust `--workers` accordingly.

---

## Baseline tag

The streaming scan/index and JSONL reorg inputs are marked in git as:

`streaming-baseline`
