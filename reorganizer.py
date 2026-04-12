# reorganizer.py
"""
Proposes a new directory structure and generates
move operations to consolidate files by era + subject.
Produces a dry-run plan — NO files are moved until
the user explicitly approves and runs execute_plan().
"""

import os
import re
import logging
import hashlib
from pathlib import Path
from dataclasses import dataclass, field
from collections import defaultdict
from typing import Optional

from file_agent import FileRecord, get_era, ERAS
from classifier import ClassifiedFile

log = logging.getLogger("Reorganizer")


# ─────────────────────────────────────────────────────────────────────────────
# DATA CLASSES
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class MoveOperation:
    """A single proposed file move."""
    source:       str          # absolute current path
    destination:  str          # absolute proposed path
    relative_src: str          # relative to scan root
    relative_dst: str          # relative to new root
    era:          str
    subject:      str
    data_category:str
    size_bytes:   int
    reason:       str
    conflict:     bool = False
    conflict_note:str = ""


@dataclass
class ReorgPlan:
    """The complete reorganization proposal."""
    scan_root:        str
    proposed_root:    str
    generated_at:     str
    total_operations: int = 0
    total_size:       int = 0

    operations:       list[MoveOperation] = field(default_factory=list)
    new_tree:         dict                = field(default_factory=dict)
    conflicts:        list[MoveOperation] = field(default_factory=list)
    skipped:          list[dict]          = field(default_factory=list)
    statistics:       dict                = field(default_factory=dict)


# ─────────────────────────────────────────────────────────────────────────────
# PROPOSED DIRECTORY STRUCTURE TEMPLATE
# ─────────────────────────────────────────────────────────────────────────────

def build_proposed_path(
    new_root:      str,
    era:           str,
    subject:       str,
    data_category: str,
    filename:      str,
) -> str:
    """
    Build a clean destination path.

    Structure:
    <new_root>/
      <era>/
        <subject_top>/
          <subject_sub>/
            <data_category>/
              <filename>

    Example:
      Organized/
        Cloud Era (2013-2017)/
          Personal/
            Family/
              Image/
                birthday_2015.jpg
    """
    # Clean era name → safe directory name
    era_dir = _safe_dir(era)

    # Split subject (e.g. "Personal/Family" → ["Personal", "Family"])
    subject_parts = subject.split("/")
    subject_dirs  = [_safe_dir(p) for p in subject_parts]

    cat_dir  = _safe_dir(data_category)
    safe_fn  = _safe_filename(filename)

    parts = [new_root, era_dir] + subject_dirs + [cat_dir, safe_fn]
    return os.path.join(*parts)


def _safe_dir(name: str) -> str:
    """Make a string safe for use as a directory name."""
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    name = name.strip(". ")
    return name or "Unknown"


def _safe_filename(name: str) -> str:
    """Make a filename safe across platforms."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name)
    return name.strip() or "unnamed_file"


# ─────────────────────────────────────────────────────────────────────────────
# CONFLICT RESOLVER
# ─────────────────────────────────────────────────────────────────────────────

class ConflictResolver:
    """Tracks proposed destinations to detect and resolve conflicts."""

    def __init__(self):
        self._seen: dict[str, str] = {}   # dest_path → source_path

    def resolve(self, dest: str, source: str) -> tuple[str, bool, str]:
        """
        Returns (final_dest, is_conflict, note).
        If a conflict exists, appends a short hash suffix.
        """
        if dest not in self._seen:
            self._seen[dest] = source
            return dest, False, ""

        # Conflict — append hash suffix to filename
        p       = Path(dest)
        suffix  = hashlib.md5(source.encode()).hexdigest()[:6]
        new_dest = str(p.parent / f"{p.stem}_{suffix}{p.suffix}")
        self._seen[new_dest] = source
        note = f"Renamed to avoid collision with {self._seen[dest]}"
        return new_dest, True, note


# ─────────────────────────────────────────────────────────────────────────────
# PLAN BUILDER
# ─────────────────────────────────────────────────────────────────────────────

class ReorgPlanner:

    def __init__(
        self,
        scan_root:     str,
        proposed_root: str,
        *,
        skip_categories: Optional[set] = None,
        skip_eras:       Optional[set] = None,
        min_size_bytes:  int = 0,
    ):
        self.scan_root      = str(Path(scan_root).resolve())
        self.proposed_root  = str(Path(proposed_root).resolve())
        self.skip_categories= skip_categories or {"System", "Executable"}
        self.skip_eras      = skip_eras or set()
        self.min_size_bytes = min_size_bytes
        self._resolver      = ConflictResolver()

    # ── public ────────────────────────────────────────────────────────────────

    def build_plan(
        self,
        classified: list[ClassifiedFile],
    ) -> ReorgPlan:
        from datetime import datetime, timezone

        plan = ReorgPlan(
            scan_root     = self.scan_root,
            proposed_root = self.proposed_root,
            generated_at  = datetime.now(tz=timezone.utc).isoformat(),
        )

        for cf in classified:
            rec = cf.record
            op  = self._evaluate(cf)
            if op is None:
                continue

            plan.operations.append(op)
            plan.total_size += rec.size_bytes
            if op.conflict:
                plan.conflicts.append(op)

            # Build tree summary
            self._add_to_tree(plan.new_tree, op.relative_dst)

        plan.total_operations = len(plan.operations)
        plan.statistics       = self._compute_stats(plan)

        log.info(
            "Plan built: %d moves, %d conflicts, %d skipped",
            plan.total_operations, len(plan.conflicts), len(plan.skipped),
        )
        return plan

    # ── private ───────────────────────────────────────────────────────────────

    def _evaluate(self, cf: ClassifiedFile) -> Optional[MoveOperation]:
        rec = cf.record

        # Skip rules
        if rec.data_category in self.skip_categories:
            self._add_skip(rec, "Category excluded")
            return None
        if rec.era in self.skip_eras:
            self._add_skip(rec, "Era excluded")
            return None
        if rec.size_bytes < self.min_size_bytes:
            self._add_skip(rec, "Below minimum size")
            return None

        proposed = build_proposed_path(
            self.proposed_root,
            rec.era,
            cf.primary_subject,
            rec.data_category,
            rec.name,
        )

        final_dest, conflict, note = self._resolver.resolve(proposed, rec.path)
        rel_dst = str(Path(final_dest).relative_to(self.proposed_root))

        return MoveOperation(
            source        = rec.path,
            destination   = final_dest,
            relative_src  = rec.relative_path,
            relative_dst  = rel_dst,
            era           = rec.era,
            subject       = cf.primary_subject,
            data_category = rec.data_category,
            size_bytes    = rec.size_bytes,
            reason        = (
                f"Era={rec.era} | Subject={cf.primary_subject} "
                f"| Type={rec.data_type} | Confidence={cf.confidence:.0%}"
            ),
            conflict      = conflict,
            conflict_note = note,
        )

    def _add_skip(self, rec: FileRecord, reason: str) -> None:
        self.skipped_list = getattr(self, "skipped_list", [])
        self.skipped_list.append({"path": rec.relative_path, "reason": reason})

    def _add_to_tree(self, tree: dict, rel_path: str) -> None:
        parts = Path(rel_path).parts
        node  = tree
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node.setdefault("__files__", []).append(parts[-1])

    def _compute_stats(self, plan: ReorgPlan) -> dict:
        from scanner import human_size

        by_era:     dict[str, int] = defaultdict(int)
        by_subject: dict[str, int] = defaultdict(int)
        by_cat:     dict[str, int] = defaultdict(int)

        for op in plan.operations:
            by_era[op.era]             += 1
            by_subject[op.subject]     += 1
            by_cat[op.data_category]   += 1

        return {
            "total_moves":      plan.total_operations,
            "total_size_human": human_size(plan.total_size),
            "conflict_count":   len(plan.conflicts),
            "by_era":           dict(by_era),
            "by_subject":       dict(by_subject),
            "by_category":      dict(by_cat),
            "top_subjects":     sorted(
                by_subject.items(), key=lambda x: x[1], reverse=True
            )[:10],
        }


# ─────────────────────────────────────────────────────────────────────────────
# PLAN EXECUTOR  (dry-run by default — must pass execute=True explicitly)
# ─────────────────────────────────────────────────────────────────────────────

class PlanExecutor:

    def __init__(
        self,
        plan: ReorgPlan,
        *,
        dry_run: bool = True,
        copy: bool = False,
    ):
        self.plan    = plan
        self.dry_run = dry_run
        self.copy    = copy
        self._done:  list[str] = []
        self._failed:list[dict]= []

    def execute(self) -> tuple[list[str], list[dict]]:
        import shutil

        if self.dry_run:
            mode = "DRY-RUN"
        elif self.copy:
            mode = "LIVE-COPY"
        else:
            mode = "LIVE-MOVE"
        log.info("[%s] Executing %d operations …", mode, self.plan.total_operations)

        for op in self.plan.operations:
            try:
                if not self.dry_run:
                    dest_dir = Path(op.destination).parent
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    if self.copy:
                        shutil.copy2(op.source, op.destination)
                    else:
                        shutil.move(op.source, op.destination)
                log.debug("[%s] %s → %s", mode, op.relative_src, op.relative_dst)
                self._done.append(op.source)
            except Exception as exc:
                verb = "copy" if self.copy else "move"
                log.warning("Failed to %s %s: %s", verb, op.source, exc)
                self._failed.append({"source": op.source, "error": str(exc)})

        verb = "copied" if self.copy else "moved"
        log.info(
            "[%s] Complete — %d %s, %d failed",
            mode, len(self._done), verb, len(self._failed),
        )
        return self._done, self._failed