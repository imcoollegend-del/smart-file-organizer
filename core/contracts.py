"""Core data contracts and interfaces shared across all modules.

Keeping contracts isolated here lets modules communicate via well-defined
types without importing each other directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Protocol


class ActionType(str, Enum):
    ORGANIZE = "organize"
    ORGANIZE_VERSION_UPGRADE = "organize_version_upgrade"
    MIRROR_COPY = "mirror_copy"
    QUARANTINE_DUPLICATE = "quarantine_duplicate"
    HOLD_FOR_REVIEW = "hold_for_review"
    SKIP_UNMATCHED = "skip_unmatched"
    SKIP_TEMP = "skip_temp"
    SKIP_MISSING = "skip_missing"
    SKIP_UNSTABLE = "skip_unstable"
    SKIP_SAME_PATH = "skip_same_path"
    ERROR = "error"


class DuplicatePolicy(str, Enum):
    QUARANTINE = "quarantine"
    RECYCLE_BIN = "recycle_bin"
    SKIP = "skip"


class ReviewDecision(str, Enum):
    KEEP_ORIGINAL_DELETE_DUP = "keep_original_delete_dup"
    PROMOTE_DUP_AS_ORIGINAL = "promote_dup_as_original"
    KEEP_BOTH = "keep_both"


class ReviewStatus(str, Enum):
    PENDING = "pending"
    RESOLVED = "resolved"


@dataclass(frozen=True)
class DocumentClassification:
    category: str
    is_financial_related: bool
    detected_fy: str | None
    confidence: float
    reason: str
    text_sample: str = ""


@dataclass(frozen=True)
class VersionMatch:
    existing_path: Path
    normalized_key: str
    existing_mtime: float
    incoming_mtime: float
    is_newer: bool


@dataclass(frozen=True)
class FileMetadata:
    path: Path
    name: str
    size: int
    modified_at: datetime
    created_at: datetime
    sha256: str | None = None


@dataclass(frozen=True)
class MovePlan:
    source: Path
    destination: Path
    action: ActionType
    reason: str
    file_size: int = 0
    sha256: str | None = None
    duplicate_of: Path | None = None
    financial_year: str | None = None
    category: str | None = None
    is_financial_related: bool = False
    version_of: Path | None = None
    is_newer_version: bool = False


@dataclass(frozen=True)
class QuarantineItem:
    review_id: int
    batch_id: str
    created_at: str
    quarantined_path: str
    original_source_path: str
    existing_original_path: str
    proposed_destination: str
    file_size: int
    sha256: str
    category: str
    financial_year: str | None
    is_financial_related: bool
    reason: str
    status: ReviewStatus


@dataclass(frozen=True)
class ActionRecord:
    action_id: int | None
    batch_id: str
    timestamp: str
    action: ActionType
    source: str
    destination: str
    file_size: int
    sha256: str | None
    reason: str
    reverted: bool = False


def default_category_rules() -> dict[str, dict]:
    return {
        "Blog & Articles": {
            "keywords": ["blog", "article", "post", "draft", "newsletter", "editorial", "content"],
            "extensions": [],
            "financial": False,
        },
        "Tax & GST": {
            "keywords": ["gst", "gstr", "itr", "income tax", "tds", "tcs", "challan", "26as", "ais", "tis", "tax"],
            "extensions": [],
            "financial": True,
        },
        "Invoices & Bills": {
            "keywords": ["invoice", "inv", "bill", "receipt", "voucher", "tax invoice", "credit note", "debit note"],
            "extensions": [],
            "financial": True,
        },
        "Audit & Accounts": {
            "keywords": ["audit", "balance sheet", "profit and loss", "p&l", "ledger", "trial balance", "financial statement", "accounts", "tally"],
            "extensions": [],
            "financial": True,
        },
        "Bank Statements": {
            "keywords": ["bank statement", "statement", "neft", "rtgs", "imps", "ifsc", "passbook", "account summary"],
            "extensions": [],
            "financial": True,
        },
        "Legal & Agreements": {
            "keywords": ["agreement", "contract", "nda", "deed", "mou", "notice", "legal", "affidavit", "resolution"],
            "extensions": [],
            "financial": False,
        },
        "Study & Notes": {
            "keywords": ["icai", "ca inter", "ca final", "module", "notes", "chapter", "lecture", "syllabus", "rtp", "mtp"],
            "extensions": [],
            "financial": False,
        },
        "Spreadsheets & Data": {
            "keywords": [],
            "extensions": [".xlsx", ".xls", ".csv", ".ods"],
            "financial": False,
        },
        "Images & Media": {
            "keywords": [],
            "extensions": [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".mp4", ".mov", ".mkv", ".mp3", ".wav"],
            "financial": False,
        },
        "Archives": {
            "keywords": [],
            "extensions": [".zip", ".rar", ".7z", ".tar", ".gz"],
            "financial": False,
        },
    }


@dataclass
class AppConfig:
    watch_folder: str
    target_folder: str
    source_folders: list[str] = field(default_factory=list)
    target_folders: list[str] = field(default_factory=list)
    named_folders: list[str] = field(default_factory=list)
    named_folder_fuzzy_threshold: float = 0.78
    prefer_existing_target_folders: bool = True
    hold_unmatched_for_decision: bool = False
    target_mode: str = "smart_route"  # "primary_only", "smart_route", or "mirror_to_all"
    # Optional custom multi-step hierarchy pipeline, e.g.:
    # ["named_folder", "financial_year", "document_type", "month"]
    hierarchy_levels: list[str] = field(default_factory=list)
    duplicates_folder: str = "_Quarantine"
    versions_archive_folder: str = "_Versions_Archive"
    db_path: str = "data/organizer.db"
    log_path: str = "data/organizer.log"
    fy_start_month: int = 4  # April (Indian Financial Year: Apr 1 - Mar 31)
    folder_layout: str = "fy_category_date"  # "fy_category_date", "category_fy_date", or "fy_date"
    date_folder_format: str = "month_day"  # "month", "month_day", or "day_only"
    date_source: str = "modified"  # "modified" or "created"
    prefix_timestamp_on_name: bool = False
    detect_content_categories: bool = True
    detect_version_upgrades: bool = True
    archive_old_versions: bool = True
    hold_original_until_review: bool = True
    duplicate_policy: str = DuplicatePolicy.QUARANTINE.value
    default_category: str = "General"
    category_rules: dict[str, dict] = field(default_factory=default_category_rules)
    debounce_seconds: float = 2.0
    poll_interval_seconds: float = 3.0
    recursive_scan: bool = False
    max_text_read_bytes: int = 262_144  # Read up to 256 KiB per file for offline classification
    ignore_extensions: list[str] = field(
        default_factory=lambda: [
            ".crdownload",
            ".part",
            ".tmp",
            ".temp",
            ".download",
            ".opdownload",
            ".partial",
        ]
    )
    ignore_filenames: list[str] = field(
        default_factory=lambda: ["desktop.ini", "thumbs.db", ".ds_store"]
    )
    name_keywords: dict[str, str] = field(default_factory=dict)

    def resolved_watch_folder(self) -> Path:
        return Path(self.watch_folder).expanduser().resolve()

    def resolved_source_folders(self, override: list[Path] | None = None) -> list[Path]:
        if override:
            return [p.expanduser().resolve() for p in override]
        if self.source_folders:
            return [Path(p).expanduser().resolve() for p in self.source_folders]
        return [self.resolved_watch_folder()]

    def resolved_target_folder(self) -> Path:
        if self.target_folders:
            return Path(self.target_folders[0]).expanduser().resolve()
        return Path(self.target_folder).expanduser().resolve()

    def resolved_target_folders(self, override: list[Path] | None = None) -> list[Path]:
        if override:
            deduped: list[Path] = []
            for p in override:
                rp = p.expanduser().resolve()
                if rp not in deduped:
                    deduped.append(rp)
            return deduped
        if self.target_folders:
            deduped = []
            for raw in self.target_folders:
                rp = Path(raw).expanduser().resolve()
                if rp not in deduped:
                    deduped.append(rp)
            return deduped
        return [Path(self.target_folder).expanduser().resolve()]

    def resolved_duplicates_folder(self) -> Path:
        dup = Path(self.duplicates_folder)
        if dup.is_absolute():
            return dup.resolve()
        return (self.resolved_target_folder() / dup).resolve()

    def resolved_versions_archive_folder(self) -> Path:
        arch = Path(self.versions_archive_folder)
        if arch.is_absolute():
            return arch.resolve()
        return (self.resolved_target_folder() / arch).resolve()

    def resolved_db_path(self, base_dir: Path | None = None) -> Path:
        p = Path(self.db_path)
        if p.is_absolute():
            return p.resolve()
        return ((base_dir or Path.cwd()) / p).resolve()

    def resolved_log_path(self, base_dir: Path | None = None) -> Path:
        p = Path(self.log_path)
        if p.is_absolute():
            return p.resolve()
        return ((base_dir or Path.cwd()) / p).resolve()


class EventSubscriber(Protocol):
    def __call__(self, event_name: str, payload: dict) -> None: ...
