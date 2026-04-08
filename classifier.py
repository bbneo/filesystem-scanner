# classifier.py
"""
Subject-matter classifier for files.
Uses filename, path keywords, extension, and metadata
to assign subject tags to each FileRecord.
"""

import re
import logging
from pathlib import Path
from dataclasses import dataclass, field
from file_agent import FileRecord

log = logging.getLogger("Classifier")


# ─────────────────────────────────────────────────────────────────────────────
# SUBJECT TAXONOMY
# ─────────────────────────────────────────────────────────────────────────────

SUBJECT_RULES: list[dict] = [

    # ── Personal Life ─────────────────────────────────────────────────────────
    {
        "subject":  "Personal/Family",
        "keywords": ["family", "mom", "dad", "sister", "brother", "grandma",
                     "grandpa", "cousin", "aunt", "uncle", "wedding", "birthday",
                     "christmas", "thanksgiving", "holiday", "reunion", "baby",
                     "kid", "child", "children", "son", "daughter"],
    },
    {
        "subject":  "Personal/Travel",
        "keywords": ["travel", "trip", "vacation", "holiday", "tour", "journey",
                     "flight", "hotel", "airbnb", "passport", "visa", "beach",
                     "mountain", "hiking", "camping", "road_trip", "abroad",
                     "europe", "asia", "africa", "america", "australia"],
    },
    {
        "subject":  "Personal/Health",
        "keywords": ["health", "medical", "doctor", "hospital", "prescription",
                     "insurance", "dental", "vision", "xray", "mri", "scan",
                     "lab", "blood", "fitness", "workout", "gym", "diet",
                     "weight", "nutrition", "vaccine", "covid"],
    },
    {
        "subject":  "Personal/Finance",
        "keywords": ["finance", "financial", "bank", "invoice", "receipt",
                     "tax", "taxes", "irs", "w2", "1099", "budget", "expense",
                     "statement", "mortgage", "loan", "credit", "debit",
                     "investment", "401k", "ira", "stock", "dividend",
                     "paycheck", "salary", "payroll", "bill"],
    },
    {
        "subject":  "Personal/Legal",
        "keywords": ["legal", "contract", "agreement", "deed", "title",
                     "will", "trust", "estate", "notary", "court", "lawsuit",
                     "attorney", "lawyer", "license", "permit", "certificate",
                     "passport", "birth", "death", "marriage", "divorce"],
    },

    # ── Work & Career ─────────────────────────────────────────────────────────
    {
        "subject":  "Work/General",
        "keywords": ["work", "office", "job", "career", "employee", "employer",
                     "hr", "hiring", "onboarding", "review", "performance",
                     "meeting", "minutes", "agenda", "memo", "report",
                     "presentation", "proposal", "brief", "strategy"],
    },
    {
        "subject":  "Work/Projects",
        "keywords": ["project", "sprint", "milestone", "deadline", "deliverable",
                     "roadmap", "kanban", "jira", "ticket", "backlog",
                     "release", "launch", "deploy", "rollout"],
    },
    {
        "subject":  "Work/Clients",
        "keywords": ["client", "customer", "account", "sales", "crm",
                     "lead", "prospect", "deal", "quote", "proposal",
                     "invoice", "contract", "sow", "nda"],
    },

    # ── Education ─────────────────────────────────────────────────────────────
    {
        "subject":  "Education/Academic",
        "keywords": ["school", "college", "university", "class", "course",
                     "lecture", "syllabus", "assignment", "homework", "essay",
                     "thesis", "dissertation", "exam", "quiz", "grade",
                     "transcript", "diploma", "degree", "graduation",
                     "professor", "teacher", "student"],
    },
    {
        "subject":  "Education/Research",
        "keywords": ["research", "paper", "study", "analysis", "experiment",
                     "data", "results", "findings", "hypothesis", "abstract",
                     "citation", "reference", "bibliography", "journal",
                     "conference", "proceedings", "arxiv", "doi"],
    },
    {
        "subject":  "Education/Learning",
        "keywords": ["tutorial", "learn", "learning", "course", "lesson",
                     "training", "workshop", "webinar", "mooc", "udemy",
                     "coursera", "notes", "cheatsheet", "guide", "howto"],
    },

    # ── Technology ────────────────────────────────────────────────────────────
    {
        "subject":  "Technology/Software",
        "keywords": ["software", "app", "application", "program", "code",
                     "script", "dev", "develop", "development", "build",
                     "compile", "debug", "test", "deploy", "ci", "cd",
                     "git", "github", "gitlab", "bitbucket", "repo",
                     "library", "framework", "api", "sdk", "cli"],
    },
    {
        "subject":  "Technology/Data",
        "keywords": ["data", "dataset", "database", "sql", "nosql", "etl",
                     "pipeline", "analytics", "ml", "ai", "model", "training",
                     "inference", "neural", "deep_learning", "machine_learning",
                     "jupyter", "notebook", "pandas", "numpy", "tensorflow",
                     "pytorch", "spark", "hadoop", "kafka"],
    },
    {
        "subject":  "Technology/Infrastructure",
        "keywords": ["server", "cloud", "aws", "azure", "gcp", "docker",
                     "kubernetes", "k8s", "terraform", "ansible", "nginx",
                     "apache", "linux", "ubuntu", "debian", "centos",
                     "network", "firewall", "vpn", "dns", "ssl", "tls",
                     "backup", "restore", "disaster", "recovery"],
    },
    {
        "subject":  "Technology/Hardware",
        "keywords": ["hardware", "cpu", "gpu", "ram", "ssd", "hdd", "driver",
                     "firmware", "bios", "uefi", "motherboard", "raspberry",
                     "arduino", "iot", "embedded", "circuit", "schematic"],
    },

    # ── Creative ──────────────────────────────────────────────────────────────
    {
        "subject":  "Creative/Photography",
        "keywords": ["photo", "photos", "picture", "pictures", "photography",
                     "portrait", "landscape", "wildlife", "street", "studio",
                     "raw", "lightroom", "photoshop", "camera", "lens",
                     "exposure", "aperture", "shutter", "iso", "shoot",
                     "shoot", "session", "album"],
    },
    {
        "subject":  "Creative/Video",
        "keywords": ["video", "film", "movie", "footage", "recording",
                     "vlog", "youtube", "premiere", "finalcut", "davinci",
                     "edit", "clip", "reel", "timelapse", "slowmo",
                     "animation", "motion", "render", "export"],
    },
    {
        "subject":  "Creative/Music",
        "keywords": ["music", "audio", "song", "track", "album", "playlist",
                     "podcast", "recording", "studio", "mix", "master",
                     "beat", "instrument", "guitar", "piano", "drum",
                     "vocal", "lyrics", "composition", "score"],
    },
    {
        "subject":  "Creative/Art",
        "keywords": ["art", "design", "illustration", "sketch", "drawing",
                     "painting", "graphic", "logo", "brand", "branding",
                     "ui", "ux", "figma", "sketch", "illustrator",
                     "indesign", "typography", "color", "palette"],
    },
    {
        "subject":  "Creative/Writing",
        "keywords": ["writing", "write", "story", "novel", "book", "blog",
                     "article", "essay", "poem", "poetry", "journal",
                     "diary", "script", "screenplay", "draft", "manuscript"],
    },

    # ── Home & Life ───────────────────────────────────────────────────────────
    {
        "subject":  "Home/RealEstate",
        "keywords": ["house", "home", "property", "real_estate", "mortgage",
                     "rent", "lease", "landlord", "tenant", "apartment",
                     "condo", "renovation", "remodel", "floor_plan",
                     "blueprint", "inspection", "appraisal", "closing"],
    },
    {
        "subject":  "Home/Vehicles",
        "keywords": ["car", "auto", "vehicle", "truck", "motorcycle", "boat",
                     "rv", "insurance", "registration", "title", "vin",
                     "repair", "service", "maintenance", "oil", "tire"],
    },
    {
        "subject":  "Home/Utilities",
        "keywords": ["utility", "electric", "gas", "water", "internet",
                     "phone", "cable", "bill", "utility", "meter", "kwh"],
    },

    # ── Archives & Backups ────────────────────────────────────────────────────
    {
        "subject":  "Archive/SystemBackup",
        "keywords": ["backup", "restore", "snapshot", "image", "clone",
                     "mirror", "archive", "compress", "zip", "tar",
                     "acronis", "timemachine", "rsync", "sync"],
    },
    {
        "subject":  "Archive/OldSystem",
        "keywords": ["old", "legacy", "deprecated", "obsolete", "archive",
                     "vintage", "retro", "classic", "ancient", "historical",
                     "dos", "windows95", "win98", "winxp", "vista"],
    },

    # ── Catch-all ─────────────────────────────────────────────────────────────
    {
        "subject":  "Miscellaneous/Downloads",
        "keywords": ["download", "downloads", "torrent", "installer",
                     "setup", "update", "patch", "crack", "keygen"],
    },
    {
        "subject":  "Miscellaneous/Temp",
        "keywords": ["temp", "tmp", "temporary", "cache", "junk",
                     "trash", "delete", "old", "copy", "duplicate",
                     "test", "untitled", "new_folder"],
    },
]

# Pre-compile keyword patterns for speed
_COMPILED_RULES: list[tuple[str, re.Pattern]] = [
    (
        rule["subject"],
        re.compile(
            r"(?<![a-z])(" + "|".join(re.escape(k) for k in rule["keywords"]) + r")(?![a-z])",
            re.IGNORECASE,
        ),
    )
    for rule in SUBJECT_RULES
]


# ─────────────────────────────────────────────────────────────────────────────
# CLASSIFIER
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ClassifiedFile:
    record:    FileRecord
    subjects:  list[str] = field(default_factory=list)
    primary_subject: str = "Miscellaneous/Unsorted"
    confidence: float = 0.0


def _search_text(record: FileRecord) -> str:
    """Build a searchable text blob from all available file metadata."""
    parts = [
        record.name,
        record.relative_path,
        record.data_type,
    ]
    # Include EXIF/audio metadata strings
    for v in record.extra_meta.values():
        if isinstance(v, str):
            parts.append(v)
    return " ".join(parts).lower()


def classify_file(record: FileRecord) -> ClassifiedFile:
    """Assign subject tags to a single FileRecord."""
    text    = _search_text(record)
    matches: dict[str, int] = {}

    for subject, pattern in _COMPILED_RULES:
        found = pattern.findall(text)
        if found:
            matches[subject] = len(found)

    if not matches:
        return ClassifiedFile(
            record=record,
            subjects=["Miscellaneous/Unsorted"],
            primary_subject="Miscellaneous/Unsorted",
            confidence=0.0,
        )

    # Sort by match count descending
    ranked = sorted(matches.items(), key=lambda x: x[1], reverse=True)
    total  = sum(matches.values())

    return ClassifiedFile(
        record          = record,
        subjects        = [s for s, _ in ranked],
        primary_subject = ranked[0][0],
        confidence      = round(ranked[0][1] / total, 2),
    )


def classify_all(records: list[FileRecord]) -> list[ClassifiedFile]:
    log.info("Classifying %d files by subject matter …", len(records))
    results = [classify_file(r) for r in records]
    log.info("Classification complete.")
    return results