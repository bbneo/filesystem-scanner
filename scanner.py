# scanner.py
"""
Recursive file-system scanner with:
  - Rich metadata extraction
  - Smart date resolution
  - Parallel multiprocess scanning
  - Streaming results to disk (memory-safe)
  - Live progress display

## Summary of all changes

┌─────────────────────────────────────────────────────────────┐
│  Change                              Why                    │
├─────────────────────────────────────────────────────────────┤
│  mp.Manager().Queue() →  mp.Queue()  Manager process        │
│                                      crashes on macOS       │
│                                      under heavy load       │
│                                                             │
│  QUEUE_MAXSIZE = 2000 → 0            Unlimited queue        │
│                                      prevents put() blocks  │
│                                                             │
│  BATCH_SIZE = 500 → 100              Smaller pipe msgs      │
│                                      more reliable          │
│                                                             │
│  HEARTBEAT_EVERY = 50 → 25           More responsive        │
│                                      progress display       │
│                                                             │
│  Added drain loop after workers      Catches any msgs       │
│  finish                              left in queue          │
│                                                             │
│  Added queue.close()/join_thread()   Clean shutdown         │
│                                      prevents pipe leaks    │
│                                                             │
│  Catch mp.queues.Empty specifically  Cleaner timeout        │
│  instead of bare Exception           handling               │
└─────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│  THE PROBLEM                                                    │
│                                                                 │
│  macOS uses 'spawn' to create worker processes.                │
│  'spawn' starts a brand new Python interpreter —               │
│  it cannot share objects from the parent's memory.             │
│                                                                 │
│  Passing queue as a function argument to executor.submit()     │
│  means pickling it and sending it to the new process.          │
│  mp.Queue cannot be pickled — hence the error.                 │
│                                                                 │
│  THE FIX                                                        │
│                                                                 │
│  ProcessPoolExecutor(initializer=_worker_init,                 │
│                      initargs=(queue,))                        │
│                                                                 │
│  The initializer runs BEFORE any work starts, at the           │
│  moment the process is created — at that point the queue       │
│  CAN be inherited/passed. It is stored as a module-level       │
│  global so all tasks in that worker can use it.                │
│                                                                 │
│  CHANGES SUMMARY                                               │
│  ─────────────────────────────────────────────────────────     │
│  + _worker_queue global added at module level                  │
│  + _worker_init() function added                               │
│  - queue param removed from _scan_directory_chunk()           │
│  + initializer/initargs added to ProcessPoolExecutor          │
│  - queue removed from executor.submit() calls                 │
└─────────────────────────────────────────────────────────────────┘

"""

# scanner.py — add this RIGHT AT THE TOP before any local imports

import sys
import os

# Ensure worker subprocesses can find local modules
# (required on macOS which uses 'spawn' for multiprocessing)
_PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

import os
import stat
import hashlib
import mimetypes
import logging
import threading
import time
import multiprocessing as mp
import multiprocessing.queues
import tempfile
import json
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from file_agent import (
    FileRecord, classify_extension,
    get_era, HAS_MAGIC, HAS_PIL, HAS_MUTAGEN,
)

if HAS_MAGIC:
    try:
        import magic as libmagic
    except ImportError:
        HAS_MAGIC = False

if HAS_PIL:
    try:
        from PIL import Image, ExifTags
    except ImportError:
        HAS_PIL = False

if HAS_MUTAGEN:
    try:
        import mutagen
    except ImportError:
        HAS_MUTAGEN = False

log = logging.getLogger("Scanner")

# ── Tuning constants ──────────────────────────────────────────────────────────
BATCH_SIZE      = 100   # records per batch sent to main process
QUEUE_MAXSIZE   = 0     # 0 = unlimited (no blocking on put)
HEARTBEAT_EVERY = 25    # send progress heartbeat every N directories


# scanner.py
# 1. Add a module-level global to hold the queue in each worker process
_worker_queue: Optional[mp.Queue] = None

def _worker_init(queue: mp.Queue) -> None:
    """
    Called once when each worker process starts.
    Stores the queue as a global — this works on macOS spawn
    because the queue is passed at process creation time
    via the initializer, not via function arguments.
    """
    global _worker_queue
    _worker_queue = queue

# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def human_size(n: int) -> str:
    """Convert bytes to human-readable string."""
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} EB"


def safe_ts(ts: float) -> str:
    """Convert a Unix timestamp to ISO-8601 UTC string."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def creation_time(st: os.stat_result) -> Optional[float]:
    """
    Return best-guess creation timestamp.
    - Windows : st_ctime  (true creation time)
    - macOS   : st_birthtime
    - Linux   : None (not reliably available)
    """
    import platform
    system = platform.system()
    if system == "Windows":
        return st.st_ctime
    elif system == "Darwin":
        return getattr(st, "st_birthtime", None)
    return None


def file_md5(path: str, chunk: int = 65536) -> Optional[str]:
    """Compute MD5 hash of a file. Returns None on error."""
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            while data := f.read(chunk):
                h.update(data)
        return h.hexdigest()
    except (PermissionError, OSError):
        return None


def perm_string(mode: int) -> str:
    """Convert stat mode to rwxrwxrwx string."""
    return stat.filemode(mode)


def get_mime(path: str, ext: str) -> str:
    """Detect MIME type via libmagic or mimetypes fallback."""
    if HAS_MAGIC:
        try:
            return libmagic.from_file(path, mime=True)
        except Exception:
            pass
    mime, _ = mimetypes.guess_type(path)
    return mime or "application/octet-stream"


# ─────────────────────────────────────────────────────────────────────────────
# RICH METADATA EXTRACTORS
# ─────────────────────────────────────────────────────────────────────────────

def extract_image_meta(path: str) -> dict:
    """Extract EXIF and basic image properties via Pillow."""
    if not HAS_PIL:
        return {}
    try:
        with Image.open(path) as img:
            meta = {
                "width":  img.width,
                "height": img.height,
                "mode":   img.mode,
            }
            exif_raw = img._getexif() if hasattr(img, "_getexif") else None
            if exif_raw:
                exif = {
                    ExifTags.TAGS.get(k, k): str(v)
                    for k, v in exif_raw.items()
                    if k in ExifTags.TAGS
                }
                for key in ("DateTime", "Make", "Model",
                            "Software", "Artist", "Copyright"):
                    if key in exif:
                        meta[key] = exif[key]
        return meta
    except Exception:
        return {}


def extract_audio_meta(path: str) -> dict:
    """Extract ID3/Vorbis tags and duration via mutagen."""
    if not HAS_MUTAGEN:
        return {}
    try:
        f = mutagen.File(path, easy=True)
        if not f:
            return {}
        meta = {}
        for key in ("title", "artist", "album", "date",
                    "genre", "tracknumber"):
            val = f.get(key)
            if val:
                meta[key] = val[0] if isinstance(val, list) else str(val)
        if f.info:
            meta["duration_sec"] = round(f.info.length, 2)
            meta["bitrate"]      = getattr(f.info, "bitrate", None)
        return meta
    except Exception:
        return {}


EXTRA_EXTRACTORS: dict = {
    "Image": extract_image_meta,
    "Audio": extract_audio_meta,
}


# ─────────────────────────────────────────────────────────────────────────────
# SCAN CONFIG  (must be picklable for multiprocessing)
# ─────────────────────────────────────────────────────────────────────────────

class ScanConfig:
    """
    Immutable configuration passed to every worker process.
    Uses __slots__ to keep it lean and picklable.
    """
    __slots__ = (
        "root", "compute_hash", "skip_hidden",
        "max_hash_bytes", "exclude_dirs",
        "include_exts", "exclude_exts",
    )

    def __init__(
        self,
        root:           str,
        compute_hash:   bool = False,
        skip_hidden:    bool = False,
        max_hash_bytes: int  = 100 * 1024 * 1024,
        exclude_dirs:   set  = None,
        include_exts:   set  = None,
        exclude_exts:   set  = None,
    ):
        self.root           = root
        self.compute_hash   = compute_hash
        self.skip_hidden    = skip_hidden
        self.max_hash_bytes = max_hash_bytes
        self.exclude_dirs   = exclude_dirs or {
            ".git", "__pycache__", "node_modules",
            ".venv", "venv", ".idea", ".vscode",
        }
        self.include_exts   = include_exts
        self.exclude_exts   = exclude_exts or set()


# ─────────────────────────────────────────────────────────────────────────────
# SINGLE FILE RECORD BUILDER  (runs inside worker process)
# ─────────────────────────────────────────────────────────────────────────────

def _build_record(full_path: str, cfg: ScanConfig) -> Optional[FileRecord]:
    """
    Build a single FileRecord from a file path.
    Returns None if the file should be skipped.
    Never raises — all exceptions caught internally.
    """
    p   = Path(full_path)
    ext = p.suffix.lower()

    # ── Extension filters ─────────────────────────────────────────────────────
    if cfg.include_exts and ext not in cfg.include_exts:
        return None
    if ext in cfg.exclude_exts:
        return None

    # ── Stat ──────────────────────────────────────────────────────────────────
    try:
        st = p.stat(follow_symlinks=False)
    except (PermissionError, OSError):
        return None

    # Only process regular files and symlinks
    if not stat.S_ISREG(st.st_mode) and not p.is_symlink():
        return None

    # ── Classification ────────────────────────────────────────────────────────
    if ext:
        data_type = classify_extension(ext)
    else:
        data_type = "Unknown/NoExtension"

    parts    = data_type.split("/", 1)
    category = parts[0] if parts and parts[0] else "Unknown"
    subtype  = parts[1] if len(parts) == 2 and parts[1] else "Unclassified"

    # ── Timestamps ────────────────────────────────────────────────────────────
    ctime_ts  = creation_time(st)
    mtime_ts  = st.st_mtime
    atime_ts  = st.st_atime
    mtime_iso = safe_ts(mtime_ts)

    # ── Smart date resolution ─────────────────────────────────────────────────
    try:
        from date_resolver import resolve_best_date
        resolved        = resolve_best_date(
            path          = full_path,
            relative_path = str(p.relative_to(cfg.root)),
            data_category = category,
            filename      = p.name,
            mtime_iso     = mtime_iso,
        )
        year            = resolved.year
        date_source     = resolved.source
        date_confidence = resolved.confidence
        date_raw        = resolved.raw_value
    except Exception:
        year            = datetime.fromtimestamp(mtime_ts, tz=timezone.utc).year
        date_source     = "Filesystem:mtime"
        date_confidence = "LOW"
        date_raw        = mtime_iso

    # ── MD5 hash (optional, size-limited) ────────────────────────────────────
    md5 = None
    if cfg.compute_hash and st.st_size <= cfg.max_hash_bytes:
        md5 = file_md5(full_path)

    # ── Rich metadata ─────────────────────────────────────────────────────────
    extra     = {}
    extractor = EXTRA_EXTRACTORS.get(category)
    if extractor:
        try:
            extra = extractor(full_path)
        except Exception:
            extra = {}

    # ── Assemble record ───────────────────────────────────────────────────────
    try:
        return FileRecord(
            name            = p.name,
            extension       = ext,
            path            = full_path,
            relative_path   = str(p.relative_to(cfg.root)),
            data_type       = data_type,
            data_category   = category,
            data_subtype    = subtype,
            modified_time   = mtime_iso,
            accessed_time   = safe_ts(atime_ts),
            creation_year   = year,
            era             = get_era(year),
            size_bytes      = st.st_size,
            size_human      = human_size(st.st_size),
            mime_type       = get_mime(full_path, ext),
            permissions     = perm_string(st.st_mode),
            created_time    = safe_ts(ctime_ts) if ctime_ts else None,
            date_source     = date_source,
            date_confidence = date_confidence,
            date_raw        = date_raw,
            md5_hash        = md5,
            is_hidden       = p.name.startswith("."),
            is_symlink      = p.is_symlink(),
            extra_meta      = extra,
        )
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# WORKER ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def _scan_directory_chunk0(
    chunk:  list[str],
    cfg:    ScanConfig,
    queue:  mp.Queue,
) -> None:
    """
    Worker process entry point.

    Scans all directories in chunk and streams FileRecord batches
    back to the main process via queue. Never accumulates all records
    in memory — flushes every BATCH_SIZE files.

    Message types sent to queue:
      {"type": "batch",    "pid": ..., "records": [...],
                           "errors": [...], "dirs": ..., "files": ...}
      {"type": "progress", "pid": ..., "dir": ..., "files": ...,
                           "errors": ..., "dirs": ...}
      {"type": "done",     "pid": ..., "dirs": ..., "files": ...}
    """
    pid         = os.getpid()
    batch:      list[FileRecord] = []
    errors:     list[dict]       = []
    dir_count:  int              = 0
    file_count: int              = 0
    err_count:  int              = 0

    def _flush():
        """Serialise current batch to dicts and send to queue."""
        nonlocal batch, errors
        if not batch:
            return
        try:
            queue.put({
                "type":    "batch",
                "pid":     pid,
                "records": [asdict(r) for r in batch],
                "errors":  errors.copy(),
                "dirs":    dir_count,
                "files":   file_count,
            })
        except Exception as exc:
            log.warning("pid=%d failed to flush batch: %s", pid, exc)
        finally:
            batch  = []
            errors = []

    # ── Walk assigned directories ─────────────────────────────────────────────
    for start_dir in chunk:
        for dirpath, dirnames, filenames in os.walk(start_dir, topdown=True):

            # Prune excluded and hidden directories in-place
            dirnames[:] = [
                d for d in dirnames
                if d not in cfg.exclude_dirs
                and not (cfg.skip_hidden and d.startswith("."))
            ]
            dir_count += 1

            # Heartbeat: send progress without record data
            if dir_count % HEARTBEAT_EVERY == 0:
                try:
                    queue.put_nowait({
                        "type":   "progress",
                        "pid":    pid,
                        "dir":    dirpath,
                        "files":  file_count,
                        "errors": err_count,
                        "dirs":   dir_count,
                    })
                except Exception:
                    pass  # queue full — skip heartbeat, keep scanning

            # Process each file in this directory
            for fname in filenames:
                if cfg.skip_hidden and fname.startswith("."):
                    continue

                full_path = os.path.join(dirpath, fname)
                try:
                    rec = _build_record(full_path, cfg)
                    if rec:
                        batch.append(rec)
                        file_count += 1
                except Exception as exc:
                    errors.append({"path": full_path, "error": str(exc)})
                    err_count += 1

                # Flush when batch is full
                if len(batch) >= BATCH_SIZE:
                    _flush()

    # Final flush of any remaining records
    _flush()

    # Signal completion
    queue.put({
        "type":  "done",
        "pid":   pid,
        "dirs":  dir_count,
        "files": file_count,
    })


# 2. Update _scan_directory_chunk to use the global queue
#    instead of accepting it as a parameter

def _scan_directory_chunk(
    chunk: list[str],
    cfg:   ScanConfig,
) -> None:                          # ← queue parameter REMOVED
    """
    Worker process entry point.
    Uses module-level _worker_queue injected by _worker_init().
    """
    global _worker_queue
    queue = _worker_queue

    pid         = os.getpid()
    batch:      list[FileRecord] = []
    errors:     list[dict]       = []
    dir_count:  int              = 0
    file_count: int              = 0
    err_count:  int              = 0

    def _flush():
        nonlocal batch, errors
        if not batch:
            return
        try:
            queue.put({
                "type":    "batch",
                "pid":     pid,
                "records": [asdict(r) for r in batch],
                "errors":  errors.copy(),
                "dirs":    dir_count,
                "files":   file_count,
            })
        except Exception as exc:
            log.warning("pid=%d failed to flush batch: %s", pid, exc)
        finally:
            batch  = []
            errors = []

    for start_dir in chunk:
        for dirpath, dirnames, filenames in os.walk(start_dir, topdown=True):

            dirnames[:] = [
                d for d in dirnames
                if d not in cfg.exclude_dirs
                and not (cfg.skip_hidden and d.startswith("."))
            ]
            dir_count += 1

            if dir_count % HEARTBEAT_EVERY == 0:
                try:
                    queue.put_nowait({
                        "type":   "progress",
                        "pid":    pid,
                        "dir":    dirpath,
                        "files":  file_count,
                        "errors": err_count,
                        "dirs":   dir_count,
                    })
                except Exception:
                    pass

            for fname in filenames:
                if cfg.skip_hidden and fname.startswith("."):
                    continue

                full_path = os.path.join(dirpath, fname)
                try:
                    rec = _build_record(full_path, cfg)
                    if rec:
                        batch.append(rec)
                        file_count += 1
                except Exception as exc:
                    errors.append({"path": full_path, "error": str(exc)})
                    err_count += 1

                if len(batch) >= BATCH_SIZE:
                    _flush()

    _flush()

    queue.put({
        "type":  "done",
        "pid":   pid,
        "dirs":  dir_count,
        "files": file_count,
    })

# ─────────────────────────────────────────────────────────────────────────────
# DIRECTORY PARTITIONER
# ─────────────────────────────────────────────────────────────────────────────

def _partition_directories(
    root:        str,
    num_workers: int,
    cfg:         ScanConfig,
) -> list[list[str]]:
    """
    Split root's top-level subdirectories into balanced chunks.
    Uses entry count as a proxy for directory weight.
    Distributes via round-robin after sorting largest-first.
    """
    root_path = Path(root)

    try:
        top_level = [
            str(root_path / d)
            for d in os.listdir(root)
            if (root_path / d).is_dir()
            and d not in cfg.exclude_dirs
            and not (cfg.skip_hidden and d.startswith("."))
        ]
    except PermissionError:
        log.warning("Permission denied reading root: %s", root)
        return [[root]]

    if not top_level:
        return [[root]]

    # Estimate directory weight by entry count
    def _weight(d: str) -> int:
        try:
            return len(os.listdir(d))
        except Exception:
            return 0

    top_level.sort(key=_weight, reverse=True)

    # Round-robin into chunks
    chunks: list[list[str]] = [[] for _ in range(num_workers)]
    for i, d in enumerate(top_level):
        chunks[i % num_workers].append(d)

    # Chunk 0 also handles root-level files
    chunks[0].insert(0, root)

    # Drop empty chunks (fewer top-level dirs than workers)
    return [c for c in chunks if c]


# ─────────────────────────────────────────────────────────────────────────────
# PROGRESS DISPLAY
# ─────────────────────────────────────────────────────────────────────────────

class ProgressDisplay:
    """
    Renders a live multi-worker progress display in the terminal.
    Runs on a background thread in the main process.
    Uses ANSI escape codes to update in place.
    """

    SPINNERS = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]

    def __init__(self, num_workers: int):
        self.num_workers   = num_workers
        self.start_time    = time.time()
        self._running      = False
        self._thread       = None
        self._lock         = threading.Lock()
        self.worker_state: dict[int, dict] = {}
        self.total_files   = 0
        self.total_errors  = 0
        self.total_dirs    = 0
        self.total_written = 0
        self._spin_idx     = 0

    def update(self, pid: int, data: dict) -> None:
        """Update state for one worker. Thread-safe."""
        # Normalise errors to a numeric count; batch messages may carry a list.
        if isinstance(data.get("errors"), list):
            data = {**data, "errors": len(data["errors"])}
        with self._lock:
            prev = self.worker_state.get(pid, {})
            self.worker_state[pid] = {**prev, **data}
            self.total_files  = sum(
                w.get("files",  0) for w in self.worker_state.values()
            )
            self.total_errors = sum(
                w.get("errors", 0) for w in self.worker_state.values()
            )
            self.total_dirs   = sum(
                w.get("dirs",   0) for w in self.worker_state.values()
            )

    def set_written(self, n: int) -> None:
        """Update the count of records written to disk."""
        with self._lock:
            self.total_written = n

    def start(self) -> None:
        """Start the background render thread."""
        self._running = True
        self._thread  = threading.Thread(
            target=self._render_loop, daemon=True
        )
        # Reserve terminal lines: header + separator + workers + footer
        print("\n" * (self.num_workers + 3))
        self._thread.start()

    def stop(self) -> None:
        """Stop rendering and clear progress lines."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
        # Clear all reserved lines
        lines = self.num_workers + 4
        for _ in range(lines):
            print("\r\033[K", end="")
            print("\033[1A",  end="")
        print("\r\033[K", end="", flush=True)

    def _render_loop(self) -> None:
        while self._running:
            self._render()
            self._spin_idx += 1
            time.sleep(0.15)
        self._render()  # final frame

    def _render(self) -> None:
        elapsed    = time.time() - self.start_time
        mins, secs = divmod(int(elapsed), 60)
        rate       = self.total_files / elapsed if elapsed > 0 else 0
        spin       = self.SPINNERS[self._spin_idx % len(self.SPINNERS)]

        # Estimate in-flight RAM
        in_flight  = max(0, self.total_files - self.total_written)
        mem_est_mb = in_flight * 3 / 1024

        lines = self.num_workers + 4
        print(f"\033[{lines}A", end="")

        # ── Header row ────────────────────────────────────────────────────────
        print(
            f"\r\033[K  {spin}  "
            f"Dirs: \033[1m{self.total_dirs:>7,}\033[0m  │  "
            f"Scanned: \033[1m{self.total_files:>8,}\033[0m  │  "
            f"Written: \033[1m{self.total_written:>8,}\033[0m  │  "
            f"RAM≈\033[1m{mem_est_mb:>5.0f}MB\033[0m  │  "
            f"\033[1m{rate:>6.0f} f/s\033[0m  │  "
            f"\033[1m{mins:02d}:{secs:02d}\033[0m"
        )

        # ── Separator ─────────────────────────────────────────────────────────
        print(f"\r\033[K  {'─' * 78}")

        # ── Per-worker rows ───────────────────────────────────────────────────
        with self._lock:
            worker_items = list(self.worker_state.items())

        for slot in range(self.num_workers):
            if slot < len(worker_items):
                pid, state = worker_items[slot]
                cur_dir    = state.get("dir", "initialising…")
                if len(cur_dir) > 45:
                    cur_dir = "…" + cur_dir[-44:]
                done   = state.get("done", False)
                status = "✅" if done else "🔄"
                print(
                    f"\r\033[K  "
                    f"{status} W{slot+1:>2}  "
                    f"Files: {state.get('files',  0):>7,}  "
                    f"Err: {state.get('errors', 0):>4}  │  "
                    f"📂 {cur_dir}"
                )
            else:
                print(f"\r\033[K     W{slot+1:>2}  waiting for partition…")

        # ── Footer spacer ─────────────────────────────────────────────────────
        print(f"\r\033[K", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# STREAMING RESULT WRITER
# ─────────────────────────────────────────────────────────────────────────────

class StreamingResultWriter:
    """
    Receives record batches (as dicts) from the main queue drain loop
    and writes them to a JSONL file immediately.

    Keeps main-process RAM flat during the scan.
    Records are only loaded back into memory once at the end
    for index building.
    """

    def __init__(self, tmp_path: str):
        self.tmp_path      = tmp_path
        self.total_written = 0
        self.total_errors  = 0
        self._fh           = open(
            tmp_path, "w", encoding="utf-8",
            buffering=1024 * 1024,   # 1 MB write buffer
        )

    def write_batch(self, record_dicts: list[dict]) -> None:
        """Write a list of record dicts as JSONL — one JSON object per line."""
        for rd in record_dicts:
            try:
                self._fh.write(json.dumps(rd, default=str) + "\n")
            except Exception:
                pass
        self._fh.flush()
        self.total_written += len(record_dicts)

    def write_errors(self, errors: list[dict]) -> None:
        """Accumulate error count."""
        self.total_errors += len(errors)

    def close(self) -> None:
        """Flush and close the file handle."""
        try:
            self._fh.flush()
            self._fh.close()
        except Exception:
            pass

    def read_back(self) -> list[FileRecord]:
        """
        Read all JSONL records back from disk into FileRecord objects.
        Called exactly once after all workers are done.
        Handles missing/extra fields gracefully.
        """
        import dataclasses
        valid_fields = {f.name for f in dataclasses.fields(FileRecord)}

        records: list[FileRecord] = []
        skipped = 0

        with open(self.tmp_path, "r", encoding="utf-8") as f:
            for line_num, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)

                    # Keep only fields that exist in current FileRecord
                    filtered = {
                        k: v for k, v in d.items()
                        if k in valid_fields
                    }

                    # Ensure extra_meta is always a dict
                    if "extra_meta" not in filtered:
                        filtered["extra_meta"] = {}

                    records.append(FileRecord(**filtered))

                except json.JSONDecodeError:
                    skipped += 1
                    log.debug("Skipped invalid JSON on line %d", line_num)
                except TypeError as exc:
                    skipped += 1
                    log.debug(
                        "Skipped malformed record line %d: %s", line_num, exc
                    )
                except Exception as exc:
                    skipped += 1
                    log.debug("Skipped line %d: %s", line_num, exc)

        if skipped:
            log.warning(
                "Skipped %d malformed records during read-back", skipped
            )
        log.info(
            "Read back %d records from %s", len(records), self.tmp_path
        )
        return records

    def file_size_human(self) -> str:
        """Return human-readable size of the JSONL temp file."""
        try:
            return human_size(os.path.getsize(self.tmp_path))
        except Exception:
            return "unknown"


# ─────────────────────────────────────────────────────────────────────────────
# MAIN SCANNER CLASS
# ─────────────────────────────────────────────────────────────────────────────

class FileScanner:
    """
    Parallel streaming file system scanner.

    Architecture:
      - Splits root into top-level directory chunks
      - Each chunk processed by a worker subprocess
      - Workers stream FileRecord batches via mp.Queue
      - Main process writes batches to JSONL temp file immediately
      - RAM stays flat: only BATCH_SIZE records per worker in flight
      - At completion JSONL is read back once for index building
    """

    def __init__(
        self,
        root:             str,
        *,
        compute_hash:     bool           = False,
        skip_hidden:      bool           = False,
        max_hash_size_mb: int            = 100,
        exclude_dirs:     Optional[set]  = None,
        include_exts:     Optional[set]  = None,
        exclude_exts:     Optional[set]  = None,
        num_workers:      int            = 0,
        tmp_dir:          str            = "/tmp",
    ):
        self.root    = str(Path(root).resolve())
        self.tmp_dir = tmp_dir
        self.cfg     = ScanConfig(
            root            = self.root,
            compute_hash    = compute_hash,
            skip_hidden     = skip_hidden,
            max_hash_bytes  = max_hash_size_mb * 1024 * 1024,
            exclude_dirs    = exclude_dirs or {
                ".git", "__pycache__", "node_modules",
                ".venv", "venv", ".idea", ".vscode",
            },
            include_exts    = include_exts,
            exclude_exts    = exclude_exts or set(),
        )

        # Determine worker count
        cpu_count        = mp.cpu_count()
        self.num_workers = (
            min(max(num_workers, 1), cpu_count)
            if num_workers > 0
            else cpu_count
        )
        self._errors: list[dict] = []

    # ── Public API ────────────────────────────────────────────────────────────

    def scan0(self) -> tuple[list[FileRecord], list[dict], int]:
        """
        Run the parallel streaming scan.

        Returns:
            records   : list[FileRecord]  — all discovered files
            errors    : list[dict]        — files that failed processing
            dir_count : int               — total directories traversed
        """
        log.info(
            "Parallel streaming scan: %d workers | root=%s",
            self.num_workers, self.root,
        )

        # ── Partition top-level directories ───────────────────────────────────
        chunks         = _partition_directories(
            self.root, self.num_workers, self.cfg
        )
        actual_workers = len(chunks)
        log.info(
            "Partitioned %d top-level dirs into %d chunks",
            sum(len(c) for c in chunks), actual_workers,
        )

        # ── Create temp JSONL file ────────────────────────────────────────────
        Path(self.tmp_dir).mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            suffix=".jsonl",
            prefix="fsa_scan_",
            dir=self.tmp_dir,
        )
        os.close(tmp_fd)
        writer = StreamingResultWriter(tmp_path)
        log.info("Streaming output → %s", tmp_path)

        # ── Direct mp.Queue — more robust than Manager().Queue on macOS ───────
        queue = mp.Queue(maxsize=QUEUE_MAXSIZE)

        # ── Progress display ──────────────────────────────────────────────────
        display = ProgressDisplay(actual_workers)
        display.start()

        # ── Tracking state ────────────────────────────────────────────────────
        all_errors:  list[dict] = []
        total_dirs:  int        = 0
        done_count:  int        = 0

        # ── Launch worker processes ───────────────────────────────────────────
        with ProcessPoolExecutor(max_workers=actual_workers) as executor:
            futures = [
                executor.submit(
                    _scan_directory_chunk, chunk, self.cfg, queue
                )
                for chunk in chunks
            ]

            # ── Queue drain loop ──────────────────────────────────────────────
            # Runs in main process — receives all messages from workers
            while done_count < actual_workers:
                try:
                    msg = queue.get(timeout=2.0)

                except mp.queues.Empty:
                    # Normal timeout — check for dead workers
                    finished = sum(1 for f in futures if f.done())
                    if finished == actual_workers:
                        log.warning(
                            "All workers finished but only %d/%d "
                            "done signals received — exiting drain loop",
                            done_count, actual_workers,
                        )
                        break
                    continue

                except Exception as exc:
                    log.warning("Queue read error: %s", exc)
                    if all(f.done() for f in futures):
                        break
                    continue

                msg_type = msg.get("type")
                pid      = msg.get("pid")

                if msg_type == "batch":
                    # ── Core: write batch to disk immediately ─────────────────
                    record_dicts = msg.get("records", [])
                    writer.write_batch(record_dicts)
                    batch_errors = msg.get("errors", [])
                    all_errors.extend(batch_errors)
                    writer.write_errors(batch_errors)
                    display.update(pid, {
                        "files":  msg.get("files",  0),
                        "errors": len(batch_errors),
                        "dirs":   msg.get("dirs",   0),
                    })
                    display.set_written(writer.total_written)

                elif msg_type == "progress":
                    # ── Heartbeat — update display only, no data ──────────────
                    display.update(pid, {
                        "dir":    msg.get("dir",    ""),
                        "files":  msg.get("files",  0),
                        "errors": msg.get("errors", 0),
                        "dirs":   msg.get("dirs",   0),
                    })

                elif msg_type == "done":
                    # ── Worker finished all its directories ───────────────────
                    total_dirs += msg.get("dirs", 0)
                    display.update(pid, {
                        "files": msg.get("files", 0),
                        "dirs":  msg.get("dirs",  0),
                        "done":  True,
                        "dir":   "✅ complete",
                    })
                    done_count += 1
                    log.debug(
                        "Worker pid=%d done (%d/%d)",
                        pid, done_count, actual_workers,
                    )

            # ── Drain any messages left in queue after all workers done ───────
            drained = 0
            while True:
                try:
                    msg = queue.get_nowait()
                    if msg.get("type") == "batch":
                        writer.write_batch(msg.get("records", []))
                        display.set_written(writer.total_written)
                        drained += 1
                except Exception:
                    break
            if drained:
                log.info("Drained %d late batches from queue", drained)

            # ── Collect any worker exceptions ─────────────────────────────────
            for i, future in enumerate(futures):
                try:
                    future.result()
                except Exception as exc:
                    log.warning("Worker %d raised: %s", i, exc)
                    all_errors.append({
                        "path":  f"worker_{i}",
                        "error": str(exc),
                    })

        # ── Clean up queue ────────────────────────────────────────────────────
        try:
            queue.close()
            queue.join_thread()
        except Exception:
            pass

        # ── Shut down display ─────────────────────────────────────────────────
        writer.close()
        display.stop()

        # ── Final summary ─────────────────────────────────────────────────────
        elapsed    = time.time() - display.start_time
        mins, secs = divmod(int(elapsed), 60)
        rate       = writer.total_written / elapsed if elapsed > 0 else 0

        print(
            f"\n  ✅  Scan complete\n"
            f"      Dirs    : {total_dirs:,}\n"
            f"      Files   : {writer.total_written:,}\n"
            f"      Errors  : {len(all_errors)}\n"
            f"      Rate    : {rate:.0f} f/s avg\n"
            f"      Elapsed : {mins:02d}:{secs:02d}\n"
            f"      Tmp file: {tmp_path} ({writer.file_size_human()})\n",
            flush=True,
        )

        # ── Read records back from disk for index building ────────────────────
        log.info(
            "Reading %d records back from disk for indexing…",
            writer.total_written,
        )
        records = writer.read_back()

        # ── Remove temp file ──────────────────────────────────────────────────
        try:
            os.unlink(tmp_path)
            log.debug("Removed temp file: %s", tmp_path)
        except Exception as exc:
            log.warning("Could not remove temp file %s: %s", tmp_path, exc)

        self._errors = all_errors
        return records, all_errors, total_dirs
    
    def _run_scan_stream(self) -> tuple[str, int, list[dict], int]:

        log.info(
            "Parallel streaming scan: %d workers | root=%s",
            self.num_workers, self.root,
        )

        chunks         = _partition_directories(
            self.root, self.num_workers, self.cfg
        )
        actual_workers = len(chunks)
        log.info(
            "Partitioned %d top-level dirs into %d chunks",
            sum(len(c) for c in chunks), actual_workers,
        )

        Path(self.tmp_dir).mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            suffix=".jsonl",
            prefix="fsa_scan_",
            dir=self.tmp_dir,
        )
        os.close(tmp_fd)
        writer = StreamingResultWriter(tmp_path)
        log.info("Streaming output → %s", tmp_path)

        # ── mp.Queue passed via initializer — works on macOS spawn ────────────
        queue = mp.Queue(maxsize=QUEUE_MAXSIZE)

        display = ProgressDisplay(actual_workers)
        display.start()

        all_errors:  list[dict] = []
        total_dirs:  int        = 0
        done_count:  int        = 0

        with ProcessPoolExecutor(
            max_workers  = actual_workers,
            initializer  = _worker_init,      # ← inject queue at startup
            initargs     = (queue,),           # ← passed once, inherited
        ) as executor:
            futures = [
                executor.submit(
                    _scan_directory_chunk,
                    chunk,
                    self.cfg,
                    # ← queue NOT passed here anymore
                )
                for chunk in chunks
            ]

            while done_count < actual_workers:
                try:
                    msg = queue.get(timeout=2.0)

                except mp.queues.Empty:
                    finished = sum(1 for f in futures if f.done())
                    if finished == actual_workers:
                        log.warning(
                            "All workers finished but only %d/%d "
                            "done signals received",
                            done_count, actual_workers,
                        )
                        break
                    continue

                except Exception as exc:
                    log.warning("Queue read error: %s", exc)
                    if all(f.done() for f in futures):
                        break
                    continue

                msg_type = msg.get("type")
                pid      = msg.get("pid")

                if msg_type == "batch":
                    record_dicts = msg.get("records", [])
                    writer.write_batch(record_dicts)
                    batch_errors = msg.get("errors", [])
                    all_errors.extend(batch_errors)
                    writer.write_errors(batch_errors)
                    display.update(pid, {
                        "files":  msg.get("files",  0),
                        "errors": len(batch_errors),
                        "dirs":   msg.get("dirs",   0),
                    })
                    display.set_written(writer.total_written)

                elif msg_type == "progress":
                    display.update(pid, {
                        "dir":    msg.get("dir",    ""),
                        "files":  msg.get("files",  0),
                        "errors": msg.get("errors", 0),
                        "dirs":   msg.get("dirs",   0),
                    })

                elif msg_type == "done":
                    total_dirs += msg.get("dirs", 0)
                    display.update(pid, {
                        "files": msg.get("files", 0),
                        "dirs":  msg.get("dirs",  0),
                        "done":  True,
                        "dir":   "✅ complete",
                    })
                    done_count += 1
                    log.debug(
                        "Worker pid=%d done (%d/%d)",
                        pid, done_count, actual_workers,
                    )

            # Drain remaining messages
            drained = 0
            while True:
                try:
                    msg = queue.get_nowait()
                    if msg.get("type") == "batch":
                        writer.write_batch(msg.get("records", []))
                        display.set_written(writer.total_written)
                        drained += 1
                except Exception:
                    break
            if drained:
                log.info("Drained %d late batches", drained)

            for i, future in enumerate(futures):
                try:
                    future.result()
                except Exception as exc:
                    log.warning("Worker %d raised: %s", i, exc)
                    all_errors.append({
                        "path":  f"worker_{i}",
                        "error": str(exc),
                    })

        try:
            queue.close()
            queue.join_thread()
        except Exception:
            pass

        writer.close()
        display.stop()

        elapsed    = time.time() - display.start_time
        mins, secs = divmod(int(elapsed), 60)
        rate       = writer.total_written / elapsed if elapsed > 0 else 0

        print(
            f"\n  ✅  Scan complete\n"
            f"      Dirs    : {total_dirs:,}\n"
            f"      Files   : {writer.total_written:,}\n"
            f"      Errors  : {len(all_errors)}\n"
            f"      Rate    : {rate:.0f} f/s avg\n"
            f"      Elapsed : {mins:02d}:{secs:02d}\n"
            f"      Tmp file: {tmp_path} ({writer.file_size_human()})\n",
            flush=True,
        )

        self._errors = all_errors
        return tmp_path, writer.total_written, all_errors, total_dirs

    def scan_to_jsonl(self) -> tuple[str, int, list[dict], int]:
        """
        Run scan and keep results in a JSONL file.
        Useful for very large scans where loading all records into memory is costly.

        Returns:
            tmp_path    : path to JSONL output
            total_files : number of records written
            errors      : list of processing errors
            dir_count   : total traversed directories
        """
        return self._run_scan_stream()

    def scan(self) -> tuple[list[FileRecord], list[dict], int]:
        """
        Backward-compatible API: performs streaming scan, then loads all records.
        For large roots, prefer scan_to_jsonl().
        """
        tmp_path, total_files, all_errors, total_dirs = self._run_scan_stream()

        log.info("Reading %d records back from disk for indexing…", total_files)
        import dataclasses
        valid_fields = {f.name for f in dataclasses.fields(FileRecord)}
        records: list[FileRecord] = []
        with open(tmp_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    filtered = {k: v for k, v in d.items() if k in valid_fields}
                    filtered.setdefault("extra_meta", {})
                    records.append(FileRecord(**filtered))
                except Exception:
                    continue

        try:
            os.unlink(tmp_path)
            log.debug("Removed temp file: %s", tmp_path)
        except Exception as exc:
            log.warning("Could not remove temp file %s: %s", tmp_path, exc)

        return records, all_errors, total_dirs
