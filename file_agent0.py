"""
File System Analysis Agent
Analyzes files and creates a master index by era and data type.
"""

import os
import json
import hashlib
import mimetypes
import platform
import logging
import argparse
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import dataclass, field, asdict
from typing import Optional
from collections import defaultdict
import stat

# ── optional heavy deps (graceful fallback) ──────────────────────────────────
try:
    import magic          # python-magic
    HAS_MAGIC = True
except ImportError:
    HAS_MAGIC = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import mutagen
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

# ── logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("FileAgent")


# ─────────────────────────────────────────────────────────────────────────────
# ERA DEFINITIONS
# ─────────────────────────────────────────────────────────────────────────────

ERAS: list[dict] = [
    {"name": "Pre-Digital Age",       "start": 0,    "end": 1979},
    {"name": "Early Digital Age",     "start": 1980, "end": 1989},
    {"name": "Personal Computing Era","start": 1990, "end": 1999},
    {"name": "Internet Era",          "start": 2000, "end": 2007},
    {"name": "Social Media Era",      "start": 2008, "end": 2012},
    {"name": "Cloud Era",             "start": 2013, "end": 2017},
    {"name": "AI & Streaming Era",    "start": 2018, "end": 2022},
    {"name": "Generative AI Era",     "start": 2023, "end": 9999},
]

def get_era(year: int) -> str:
    for era in ERAS:
        if era["start"] <= year <= era["end"]:
            return era["name"]
    return "Unknown Era"


# ─────────────────────────────────────────────────────────────────────────────
# DATA-TYPE TAXONOMY
# ─────────────────────────────────────────────────────────────────────────────

EXTENSION_MAP: dict[str, str] = {
    # Documents
    ".txt":  "Document/PlainText",   ".md":   "Document/Markdown",
    ".pdf":  "Document/PDF",         ".doc":  "Document/Word",
    ".docx": "Document/Word",        ".odt":  "Document/OpenDocument",
    ".rtf":  "Document/RichText",    ".tex":  "Document/LaTeX",
    ".epub": "Document/eBook",       ".mobi": "Document/eBook",

    # Spreadsheets
    ".xls":  "Spreadsheet/Excel",    ".xlsx": "Spreadsheet/Excel",
    ".csv":  "Spreadsheet/CSV",      ".ods":  "Spreadsheet/OpenDocument",
    ".tsv":  "Spreadsheet/TSV",

    # Presentations
    ".ppt":  "Presentation/PowerPoint", ".pptx": "Presentation/PowerPoint",
    ".odp":  "Presentation/OpenDocument",

    # Images
    ".jpg":  "Image/JPEG",  ".jpeg": "Image/JPEG",
    ".png":  "Image/PNG",   ".gif":  "Image/GIF",
    ".bmp":  "Image/Bitmap",".tiff": "Image/TIFF",  ".tif": "Image/TIFF",
    ".svg":  "Image/SVG",   ".webp": "Image/WebP",
    ".heic": "Image/HEIC",  ".raw":  "Image/RAW",
    ".ico":  "Image/Icon",  ".psd":  "Image/Photoshop",
    ".ai":   "Image/Illustrator",

    # Audio
    ".mp3":  "Audio/MP3",   ".wav":  "Audio/WAV",
    ".flac": "Audio/FLAC",  ".aac":  "Audio/AAC",
    ".ogg":  "Audio/OGG",   ".m4a":  "Audio/M4A",
    ".wma":  "Audio/WMA",   ".aiff": "Audio/AIFF",

    # Video
    ".mp4":  "Video/MP4",   ".mkv":  "Video/MKV",
    ".avi":  "Video/AVI",   ".mov":  "Video/QuickTime",
    ".wmv":  "Video/WMV",   ".flv":  "Video/Flash",
    ".webm": "Video/WebM",  ".m4v":  "Video/M4V",
    ".mpeg": "Video/MPEG",  ".mpg":  "Video/MPEG",

    # Code / Scripts
    ".py":   "Code/Python", ".js":   "Code/JavaScript",
    ".ts":   "Code/TypeScript", ".jsx": "Code/React",
    ".tsx":  "Code/React",  ".html": "Code/HTML",
    ".htm":  "Code/HTML",   ".css":  "Code/CSS",
    ".scss": "Code/SCSS",   ".java": "Code/Java",
    ".c":    "Code/C",      ".cpp":  "Code/C++",
    ".h":    "Code/CHeader",".cs":   "Code/CSharp",
    ".go":   "Code/Go",     ".rs":   "Code/Rust",
    ".rb":   "Code/Ruby",   ".php":  "Code/PHP",
    ".sh":   "Code/Shell",  ".bash": "Code/Shell",
    ".ps1":  "Code/PowerShell", ".bat": "Code/Batch",
    ".r":    "Code/R",      ".m":    "Code/MATLAB",
    ".sql":  "Code/SQL",    ".swift":"Code/Swift",
    ".kt":   "Code/Kotlin", ".dart": "Code/Dart",

    # Data / Config
    ".json": "Data/JSON",   ".xml":  "Data/XML",
    ".yaml": "Data/YAML",   ".yml":  "Data/YAML",
    ".toml": "Data/TOML",   ".ini":  "Data/Config",
    ".cfg":  "Data/Config", ".conf": "Data/Config",
    ".env":  "Data/Environment", ".db": "Data/Database",
    ".sqlite":"Data/Database",  ".parquet":"Data/Parquet",
    ".arrow":"Data/Arrow",

    # Archives
    ".zip":  "Archive/ZIP", ".tar":  "Archive/TAR",
    ".gz":   "Archive/GZip",".bz2":  "Archive/BZip2",
    ".xz":   "Archive/XZ",  ".7z":   "Archive/7Zip",
    ".rar":  "Archive/RAR",

    # Executables / Binaries
    ".exe":  "Executable/Windows", ".msi": "Executable/Windows",
    ".dmg":  "Executable/macOS",   ".app": "Executable/macOS",
    ".deb":  "Executable/Linux",   ".rpm": "Executable/Linux",
    ".apk":  "Executable/Android", ".ipa": "Executable/iOS",
    ".bin":  "Executable/Binary",  ".so":  "Executable/Library",
    ".dll":  "Executable/Library",

    # Fonts
    ".ttf":  "Font/TrueType", ".otf": "Font/OpenType",
    ".woff": "Font/WebFont",  ".woff2":"Font/WebFont",

    # 3D / CAD
    ".obj":  "3D/Wavefront",  ".stl": "3D/STL",
    ".fbx":  "3D/FBX",        ".blend":"3D/Blender",
    ".gltf": "3D/GLTF",       ".glb": "3D/GLB",

    # System / Misc
    ".log":  "System/Log",    ".tmp": "System/Temporary",
    ".bak":  "System/Backup", ".iso": "System/DiskImage",
    ".lnk":  "System/Shortcut",
}

def classify_extension(ext: str) -> str:
    return EXTENSION_MAP.get(ext.lower(), "Unknown/Unclassified")


# ─────────────────────────────────────────────────────────────────────────────
# DATA CLASSES
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class FileRecord0:
    # Identity
    name:           str
    extension:      str
    path:           str
    relative_path:  str

    # Classification
    data_type:      str
    data_category:  str       # top-level (Image, Audio, Code …)
    data_subtype:   str       # sub-level (JPEG, MP3, Python …)

    # Temporal
    created_time:   Optional[str]
    modified_time:  str
    accessed_time:  str
    creation_year:  int
    era:            str

    # ── ADD THESE 3 NEW FIELDS ──────────────────────────
    date_source:     str = "Unknown"      # where the year came from
    date_confidence: str = "LOW"          # HIGH / MEDIUM / LOW
    date_raw:        str = ""             # original raw date string
    # ────────────────────────────────────────────────────


    # Size
    size_bytes:     int
    size_human:     str

    # Meta
    mime_type:      str
    md5_hash:       Optional[str]
    is_hidden:      bool
    is_symlink:     bool
    permissions:    str

    # Rich metadata (populated when available)
    extra_meta:     dict = field(default_factory=dict)

@dataclass
class FileRecord:
    # ── Fields WITHOUT defaults (must come first) ─────────────────────────

    # Identity
    name:           str
    extension:      str
    path:           str
    relative_path:  str

    # Classification
    data_type:      str
    data_category:  str
    data_subtype:   str

    # Temporal
    created_time:   Optional[str]
    modified_time:  str
    accessed_time:  str
    creation_year:  int
    era:            str

    # Size
    size_bytes:     int
    size_human:     str

    # Meta
    mime_type:      str
    permissions:    str

    # ── Fields WITH defaults (must come last) ─────────────────────────────

    # Date provenance
    date_source:     str = "Unknown"
    date_confidence: str = "LOW"
    date_raw:        str = ""

    # Optional meta
    md5_hash:        Optional[str] = None
    is_hidden:       bool = False
    is_symlink:      bool = False
    extra_meta:      dict = field(default_factory=dict)

    
@dataclass
class MasterIndex:
    generated_at:   str
    root_path:      str
    agent_version:  str = "1.0.0"
    platform:       str = field(default_factory=platform.system)

    total_files:    int = 0
    total_dirs:     int = 0
    total_size:     int = 0

    by_era:         dict = field(default_factory=lambda: defaultdict(list))
    by_type:        dict = field(default_factory=lambda: defaultdict(list))
    by_category:    dict = field(default_factory=lambda: defaultdict(list))
    by_year:        dict = field(default_factory=lambda: defaultdict(list))

    statistics:     dict = field(default_factory=dict)
    files:          list[FileRecord] = field(default_factory=list)
    errors:         list[dict] = field(default_factory=list)

