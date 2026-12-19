"""Version & upgrade detector for non-identical updated copies of earlier files."""

from __future__ import annotations

import re
from pathlib import Path

from core.contracts import VersionMatch
from storage.db import LocalStore

# Strip common duplicate/version suffixes from filename stems:
# e.g. "report (1)", "report_v2", "report-final", "report_updated", "report_2026-12-19"
_COPY_PAREN = re.compile(r"\s*\(\d+\)$")
_VERSION_SUFFIX = re.compile(
    r"[\s_\-]+(v\d+(\.\d+)*|ver\d+|rev\d+|copy|final|updated|edited|latest|new|draft\d*)$",
    re.IGNORECASE,
)
_COPY_NUMBER = re.compile(r"[\s_\-]+\d{1,2}$")
_DATE_PREFIX = re.compile(r"^\d{4}[-_]\d{2}[-_]\d{2}(?:[-_]\d{6})?[-_\s]+")
_DATE_SUFFIX = re.compile(r"[-_\s]+\d{4}[-_]\d{2}[-_]\d{2}$")


def normalize_version_key(path: Path) -> str:
    """Compute a normalized identity key combining stripped stem + lowercase extension."""
    stem = path.stem.strip()
    stem = _DATE_PREFIX.sub("", stem)
    # Iteratively strip stacked suffixes like "report_v2 (1)_final"
    prev = None
    while prev != stem:
        prev = stem
        stem = _COPY_PAREN.sub("", stem).strip()
        stem = _VERSION_SUFFIX.sub("", stem).strip()
        stem = _DATE_SUFFIX.sub("", stem).strip()
        stem = _COPY_NUMBER.sub("", stem).strip()
    stem = re.sub(r"[\s_\-]+", " ", stem).strip().lower()
    if not stem:
        stem = path.stem.strip().lower()
    return f"{stem}{path.suffix.lower()}"


class VersionDetector:
    def __init__(self, store: LocalStore) -> None:
        self.store = store

    def check_upgrade(self, path: Path, incoming_sha256: str) -> VersionMatch | None:
        """Return VersionMatch if an earlier indexed file shares the same normalized key
        but has DIFFERENT content (an updated or older version, NOT an exact duplicate)."""
        key = normalize_version_key(path)
        candidates = self.store.find_by_version_key(key)
        if not candidates:
            return None

        resolved_source = path.resolve()
        incoming_mtime = path.stat().st_mtime

        for candidate_path, candidate_sha256 in candidates:
            if candidate_path.resolve() == resolved_source:
                continue
            if candidate_sha256 == incoming_sha256:
                continue  # Exact duplicate handled by DuplicateDetector
            if not candidate_path.exists():
                self.store.remove_indexed_path(candidate_path)
                continue
            existing_mtime = candidate_path.stat().st_mtime
            return VersionMatch(
                existing_path=candidate_path,
                normalized_key=key,
                existing_mtime=existing_mtime,
                incoming_mtime=incoming_mtime,
                is_newer=incoming_mtime >= existing_mtime,
            )
        return None
