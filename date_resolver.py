# date_resolver.py
"""
Smart date resolution for file classification.
Tries multiple sources in priority order and returns
the most trustworthy date with a confidence score.

┌─────────────────────────────────────────────────────────────────┐
│              DATE RESOLUTION PRIORITY CHAIN                     │
│                                                                 │
│  1st  EXIF DateTimeOriginal     (photos/video — ground truth)  │
│  2nd  Embedded metadata date    (PDF, DOCX, MP4, MP3)          │
│  3rd  Filename date pattern     (IMG_20150714, 2023-report)     │
│  4th  Parent directory year     (/Photos/2015/, /Docs/2019/)   │
│  5th  Filesystem mtime          (last modified)                 │
│  6th  Filesystem birthtime      (only if nothing else works)   │
│                                                                 │
│  ✗    st_atime (accessed)       (never use — too volatile)     │
└─────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────┐
│               DATE SOURCE DECISION TREE                          │
│                                                                  │
│  Photo/Image?                                                    │
│    └─► EXIF DateTimeOriginal          ← use this always         │
│                                                                  │
│  Video?                                                          │
│    └─► MP4/MOV container creation_time                          │
│                                                                  │
│  Audio?                                                          │
│    └─► ID3 year tag (album release)                             │
│                                                                  │
│  PDF / DOCX?                                                     │
│    └─► Embedded document creation date                          │
│                                                                  │
│  Any file with date in filename?                                 │
│    └─► IMG_20150714 / 2023-report / vacation_2008               │
│                                                                  │
│  Year visible in parent folder name?                            │
│    └─► /Photos/2015/ /Documents/Tax/2019/                       │
│                                                                  │
│  Nothing else available?                                         │
│    └─► Filesystem mtime (modified)    ← last resort            │
│                                                                  │
│  NEVER USE:                                                      │
│    ✗  st_ctime on Linux (inode change, not creation)           │
│    ✗  st_atime (access time — changes constantly)              │
└──────────────────────────────────────────────────────────────────┘

"""

import re
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("DateResolver")

# Avoid spending excessive time in heavyweight document parsers.
MAX_PDF_META_BYTES = 64 * 1024 * 1024

# ── Optional deps ─────────────────────────────────────────────────────────────
try:
    from PIL import Image, ExifTags
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import mutagen
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

try:
    import pdfplumber
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

try:
    from docx import Document as DocxDocument
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False


# ─────────────────────────────────────────────────────────────────────────────
# RESULT DATACLASS
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ResolvedDate:
    year:        int
    month:       Optional[int]
    day:         Optional[int]
    full_dt:     Optional[datetime]
    source:      str          # where the date came from
    confidence:  str          # HIGH / MEDIUM / LOW
    raw_value:   str          # original string for audit trail


# ─────────────────────────────────────────────────────────────────────────────
# FILENAME DATE PATTERNS
# ─────────────────────────────────────────────────────────────────────────────

# Ordered from most specific to least
FILENAME_DATE_PATTERNS: list[tuple[str, re.Pattern, str]] = [
    # YYYYMMDD_HHMMSS  (camera default)
    ("YYYYMMDD_HHMMSS",
     re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])_([012]\d)([0-5]\d)([0-5]\d)(?!\d)"),
     "%Y%m%d_%H%M%S"),

    # YYYY-MM-DD
    ("YYYY-MM-DD",
     re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_](0[1-9]|1[0-2])[-_](0[1-9]|[12]\d|3[01])(?!\d)"),
     "%Y-%m-%d"),

    # YYYY_MM_DD
    ("YYYY_MM_DD",
     re.compile(r"(?<!\d)(20\d{2}|19\d{2})_(0[1-9]|1[0-2])_(0[1-9]|[12]\d|3[01])(?!\d)"),
     "%Y_%m_%d"),

    # YYYYMMDD
    ("YYYYMMDD",
     re.compile(r"(?<!\d)(20\d{2}|19\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)"),
     "%Y%m%d"),

    # YYYY-MM
    ("YYYY-MM",
     re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_](0[1-9]|1[0-2])(?!\d)"),
     "%Y-%m"),

    # Standalone 4-digit year (1970-2030)
    ("YYYY",
     re.compile(r"(?<!\d)(19[7-9]\d|20[0-2]\d)(?!\d)"),
     "%Y"),
]

PATH_YEAR_PATTERN = re.compile(r"(?<!\d)(19[7-9]\d|20[0-2]\d)(?!\d)")


# ─────────────────────────────────────────────────────────────────────────────
# EXTRACTORS
# ─────────────────────────────────────────────────────────────────────────────

def _dt_to_resolved(dt: datetime, source: str, confidence: str,
                    raw: str) -> ResolvedDate:
    return ResolvedDate(
        year       = dt.year,
        month      = dt.month,
        day        = dt.day,
        full_dt    = dt,
        source     = source,
        confidence = confidence,
        raw_value  = raw,
    )


def extract_exif_date(path: str) -> Optional[ResolvedDate]:
    """
    Extract DateTimeOriginal from JPEG/TIFF EXIF.
    This is the gold standard — set by the camera at capture time.
    """
    if not HAS_PIL:
        return None
    try:
        with Image.open(path) as img:
            exif_raw = img._getexif() if hasattr(img, "_getexif") else None
            if not exif_raw:
                return None

            # Build tag name → value map
            exif = {
                ExifTags.TAGS.get(k, k): v
                for k, v in exif_raw.items()
            }

            # Priority: DateTimeOriginal > DateTimeDigitized > DateTime
            for tag, confidence in [
                ("DateTimeOriginal",  "HIGH"),
                ("DateTimeDigitized", "HIGH"),
                ("DateTime",          "MEDIUM"),
            ]:
                raw = exif.get(tag)
                if not raw:
                    continue
                try:
                    dt = datetime.strptime(
                        str(raw).strip(), "%Y:%m:%d %H:%M:%S"
                    ).replace(tzinfo=timezone.utc)
                    # Sanity check — reject dates before 1970 or in future
                    if 1970 <= dt.year <= datetime.now().year + 1:
                        return _dt_to_resolved(dt, f"EXIF:{tag}", confidence, raw)
                except ValueError:
                    continue
    except Exception:
        pass
    return None


def extract_video_date(path: str) -> Optional[ResolvedDate]:
    """Extract creation_time from MP4/MOV/MKV container metadata."""
    if not HAS_MUTAGEN:
        return None
    try:
        f = mutagen.File(path)
        if not f or not f.tags:
            return None
        # mutagen exposes this differently per format
        for key in ("©day", "date", "creation_time", "com.apple.quicktime.creationdate"):
            val = f.tags.get(key)
            if val:
                raw = str(val[0]) if isinstance(val, list) else str(val)
                # Try full ISO first, then year only
                for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y"):
                    try:
                        dt = datetime.strptime(raw[:len(fmt)], fmt).replace(
                            tzinfo=timezone.utc
                        )
                        if 1970 <= dt.year <= datetime.now().year + 1:
                            return _dt_to_resolved(
                                dt, f"VideoMeta:{key}", "HIGH", raw
                            )
                    except ValueError:
                        continue
    except Exception:
        pass
    return None


def extract_audio_date(path: str) -> Optional[ResolvedDate]:
    """Extract year from ID3/Vorbis tags."""
    if not HAS_MUTAGEN:
        return None
    try:
        f = mutagen.File(path, easy=True)
        if not f:
            return None
        for key in ("date", "year", "originaldate", "originalyear"):
            val = f.get(key)
            if val:
                raw = str(val[0]) if isinstance(val, list) else str(val)
                try:
                    year = int(raw[:4])
                    if 1900 <= year <= datetime.now().year + 1:
                        dt = datetime(year, 1, 1, tzinfo=timezone.utc)
                        return _dt_to_resolved(
                            dt, f"AudioTag:{key}", "HIGH", raw
                        )
                except (ValueError, TypeError):
                    continue
    except Exception:
        pass
    return None


def extract_pdf_date0(path: str) -> Optional[ResolvedDate]:
    """Extract CreationDate from PDF metadata."""
    if not HAS_PDF:
        return None
    try:
        with pdfplumber.open(path) as pdf:
            meta = pdf.metadata or {}
            raw = meta.get("CreationDate") or meta.get("ModDate")
            if not raw:
                return None
            # PDF dates: "D:20150714103045+00'00'"
            clean = raw.lstrip("D:").strip()[:14]
            for fmt in ("%Y%m%d%H%M%S", "%Y%m%d%H%M", "%Y%m%d", "%Y"):
                try:
                    dt = datetime.strptime(clean[:len(fmt)], fmt).replace(
                        tzinfo=timezone.utc
                    )
                    if 1970 <= dt.year <= datetime.now().year + 1:
                        return _dt_to_resolved(dt, "PDF:CreationDate", "MEDIUM", raw)
                except ValueError:
                    continue
    except Exception:
        pass
    return None

# date_resolver.py
# Replace extract_pdf_date() with this hardened version:

def extract_pdf_date(path: str) -> Optional[ResolvedDate]:
    """Extract CreationDate from PDF metadata — hardened against corrupt files."""
    if not HAS_PDF:
        return None
    if Path(path).suffix.lower() != ".pdf":
        return None
    try:
        if os.path.getsize(path) > MAX_PDF_META_BYTES:
            return None
    except Exception:
        return None
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pdfplumber.open(path) as pdf:
                meta = pdf.metadata or {}
                raw  = meta.get("CreationDate") or meta.get("ModDate")
                if not raw:
                    return None
                clean = raw.lstrip("D:").strip()[:14]
                for fmt in ("%Y%m%d%H%M%S", "%Y%m%d%H%M", "%Y%m%d", "%Y"):
                    try:
                        dt = datetime.strptime(
                            clean[:len(fmt)], fmt
                        ).replace(tzinfo=timezone.utc)
                        if 1970 <= dt.year <= datetime.now().year + 1:
                            return _dt_to_resolved(
                                dt, "PDF:CreationDate", "MEDIUM", raw
                            )
                    except ValueError:
                        continue
    except Exception:
        # Silently skip corrupt/encrypted/incomplete PDFs
        return None
    return None

def extract_docx_date(path: str) -> Optional[ResolvedDate]:
    """Extract core properties date from DOCX/XLSX/PPTX."""
    if not HAS_DOCX:
        return None
    if Path(path).suffix.lower() not in {".docx", ".xlsx", ".pptx"}:
        return None
    try:
        doc  = DocxDocument(path)
        raw  = doc.core_properties.created
        if raw:
            dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
            dt = dt.replace(tzinfo=timezone.utc)
            if 1970 <= dt.year <= datetime.now().year + 1:
                return _dt_to_resolved(dt, "DOCX:CoreProperties", "MEDIUM", str(raw))
    except Exception:
        pass
    return None


def extract_filename_date(filename: str) -> Optional[ResolvedDate]:
    """Parse date patterns embedded in the filename."""
    stem = Path(filename).stem

    for pattern_name, pattern, fmt in FILENAME_DATE_PATTERNS:
        m = pattern.search(stem)
        if not m:
            continue
        raw = m.group(0)
        try:
            # Reconstruct a parseable string from groups
            if pattern_name == "YYYYMMDD_HHMMSS":
                dt_str = f"{m.group(1)}{m.group(2)}{m.group(3)}_{m.group(4)}{m.group(5)}{m.group(6)}"
            elif pattern_name in ("YYYY-MM-DD", "YYYY_MM_DD"):
                dt_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                fmt    = "%Y-%m-%d"
            elif pattern_name == "YYYYMMDD":
                dt_str = raw
            elif pattern_name == "YYYY-MM":
                dt_str = f"{m.group(1)}-{m.group(2)}"
                fmt    = "%Y-%m"
            else:
                dt_str = raw

            dt = datetime.strptime(dt_str, fmt).replace(tzinfo=timezone.utc)
            if 1970 <= dt.year <= datetime.now().year + 1:
                conf = "HIGH" if "DD" in pattern_name else "MEDIUM"
                return _dt_to_resolved(dt, f"Filename:{pattern_name}", conf, raw)
        except ValueError:
            continue
    return None


def extract_path_year(relative_path: str) -> Optional[ResolvedDate]:
    """
    Look for a year in the directory path components.
    e.g. Photos/2015/July/beach.jpg → 2015
    """
    parts = Path(relative_path).parts[:-1]   # exclude filename
    for part in reversed(parts):             # innermost dir first
        m = PATH_YEAR_PATTERN.fullmatch(part.strip())
        if m:
            year = int(m.group(1))
            dt   = datetime(year, 1, 1, tzinfo=timezone.utc)
            return _dt_to_resolved(dt, "PathDirectory", "MEDIUM", part)
    return None


def extract_filesystem_mtime(mtime_iso: str) -> Optional[ResolvedDate]:
    """Use filesystem mtime as last-resort fallback."""
    try:
        dt = datetime.fromisoformat(mtime_iso)
        return _dt_to_resolved(dt, "Filesystem:mtime", "LOW", mtime_iso)
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# MASTER RESOLVER
# ─────────────────────────────────────────────────────────────────────────────

# Maps data_category → ordered list of extractor functions to try
EXTRACTOR_CHAIN: dict[str, list] = {
    "Image":        [extract_exif_date,   extract_filename_date,
                     extract_path_year,   extract_filesystem_mtime],
    "Video":        [extract_video_date,  extract_filename_date,
                     extract_path_year,   extract_filesystem_mtime],
    "Audio":        [extract_audio_date,  extract_filename_date,
                     extract_path_year,   extract_filesystem_mtime],
    "Document":     [extract_pdf_date,    extract_docx_date,
                     extract_filename_date, extract_path_year,
                     extract_filesystem_mtime],
    "Spreadsheet":  [extract_docx_date,   extract_filename_date,
                     extract_path_year,   extract_filesystem_mtime],
    "Presentation": [extract_docx_date,   extract_filename_date,
                     extract_path_year,   extract_filesystem_mtime],
    "Code":         [extract_filename_date, extract_path_year,
                     extract_filesystem_mtime],
    "Data":         [extract_filename_date, extract_path_year,
                     extract_filesystem_mtime],
    "Archive":      [extract_filename_date, extract_path_year,
                     extract_filesystem_mtime],
    # Default for anything else
    "_default":     [extract_filename_date, extract_path_year,
                     extract_filesystem_mtime],
}


def resolve_best_date0(
    path:          str,
    relative_path: str,
    data_category: str,
    filename:      str,
    mtime_iso:     str,
) -> ResolvedDate:
    """
    Try all date sources in priority order for this file type.
    Return the first HIGH confidence result, or best available.
    """
    chain    = EXTRACTOR_CHAIN.get(data_category, EXTRACTOR_CHAIN["_default"])
    fallback = None

    for extractor in chain:
        # Pass the right argument per extractor type
        if extractor in (extract_exif_date, extract_video_date,
                         extract_audio_date, extract_pdf_date,
                         extract_docx_date):
            result = extractor(path)
        elif extractor == extract_filename_date:
            result = extractor(filename)
        elif extractor == extract_path_year:
            result = extractor(relative_path)
        elif extractor == extract_filesystem_mtime:
            result = extractor(mtime_iso)
        else:
            result = None

        if result is None:
            continue
        if result.confidence == "HIGH":
            return result       # ← stop as soon as we find HIGH confidence
        if fallback is None:
            fallback = result   # keep first MEDIUM as backup

    # Return best non-HIGH result, or a final filesystem fallback
    return fallback or extract_filesystem_mtime(mtime_iso) or ResolvedDate(
        year       = 1970,
        month      = None,
        day        = None,
        full_dt    = None,
        source     = "Unknown",
        confidence = "LOW",
        raw_value  = "",
    )

# date_resolver.py
# Replace resolve_best_date() with this version:

def resolve_best_date(
    path:          str,
    relative_path: str,
    data_category: str,
    filename:      str,
    mtime_iso:     str,
) -> ResolvedDate:
    """
    Try all date sources in priority order.
    Guaranteed to never raise — always returns a ResolvedDate.
    """
    try:
        chain    = EXTRACTOR_CHAIN.get(data_category, EXTRACTOR_CHAIN["_default"])
        fallback = None

        for extractor in chain:
            try:
                # Pass the right argument per extractor type
                if extractor in (extract_exif_date, extract_video_date,
                                 extract_audio_date, extract_pdf_date,
                                 extract_docx_date):
                    result = extractor(path)
                elif extractor == extract_filename_date:
                    result = extractor(filename)
                elif extractor == extract_path_year:
                    result = extractor(relative_path)
                elif extractor == extract_filesystem_mtime:
                    result = extractor(mtime_iso)
                else:
                    result = None

            except Exception:
                result = None   # one extractor failed — try next

            if result is None:
                continue
            if result.confidence == "HIGH":
                return result
            if fallback is None:
                fallback = result

        # Return best non-HIGH, or filesystem fallback
        if fallback:
            return fallback

    except Exception:
        pass  # entire chain failed — drop to guaranteed fallback below

    # ── Guaranteed fallback ───────────────────────────────────────────────────
    try:
        dt   = datetime.fromisoformat(mtime_iso)
        year = dt.year
    except Exception:
        year = 1970

    return ResolvedDate(
        year        = year,
        month       = None,
        day         = None,
        full_dt     = None,
        source      = "Filesystem:mtime",
        confidence  = "LOW",
        raw_value   = mtime_iso,
    )
