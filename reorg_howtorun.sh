# ── Option A: Scan fresh + plan ──────────────────────────────
python reorg_main.py \
    --scan /Volumes/ext4-201804-3Tb/ \
    --proposed-root /Volumes/Organized/ \
    --output-dir ./reorg_reports

# ── Option B: Reuse existing index JSON ──────────────────────
python reorg_main.py \
    --index-json ./reports/master_index_20240315.json \
    --proposed-root /Volumes/Organized/ \
    --output-dir ./reorg_reports

# ── Option C: Execute the moves (careful!) ───────────────────
python reorg_main.py \
    --index-json ./reports/master_index_20240315.json \
    --proposed-root /Volumes/Organized/ \
    --execute

#  Organized/
# ├── Cloud Era (2013-2017)/
# │   ├── Creative/
# │   │   ├── Photography/
# │   │   │   └── Image/
# │   │   └── Video/
# │   │       └── Video/
# │   └── Personal/
# │       ├── Family/
# │       │   └── Image/
# │       └── Finance/
# │           └── Document/
# ├── AI & Streaming Era (2018-2022)/
# │   ├── Technology/
# │   │   ├── Data/
# │   │   └── Software/
# │   │       └── Code/
# │   └── Work/
# │       └── Projects/
# │           └── Document/
# └── Generative AI Era (2023-)/
#     └── Technology/
#         └── Data/
#             └── Data/   

# ┌─────────────────────────────────────────────────────────────────┐
# │                    UPDATED PIPELINE                             │
# │                                                                 │
# │  scanner.py                                                     │
# │    └── FileScanner._build_record()                             │
# │          │                                                      │
# │          ├── (OLD) creation_year = mtime year   ← replace this │
# │          │                                                      │
# │          └── (NEW) date_resolver.resolve_best_date()  ← add   │
# │                │                                                │
# │                └── returns ResolvedDate with:                  │
# │                      .year        → used for era lookup        │
# │                      .source      → audit trail                │
# │                      .confidence  → HIGH/MEDIUM/LOW            │
# │                                                                 │
# │  Everything downstream (indexer, reorganizer) stays the same   │
# └─────────────────────────────────────────────────────────────────┘

# Master index scan (now uses smart dates)
python main.py /Volumes/ext4-201804-3Tb/ \
    --output-dir ./reports \
    --formats json md csv \
    --skip-hidden

# Reorganization plan (picks up smart dates from index)
python reorg_main.py \
    --index-json ./reports/master_index_YYYYMMDD.json \
    --proposed-root /Volumes/Organized/
