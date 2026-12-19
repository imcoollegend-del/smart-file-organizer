"""Two-stage duplicate detection (file size -> SHA-256 hash)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from storage.db import LocalStore

CHUNK_SIZE = 1024 * 1024  # 1 MiB chunks keep memory usage tiny even for large videos/ISOs


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class DuplicateDetector:
    def __init__(self, store: LocalStore) -> None:
        self.store = store

    def check_duplicate(self, path: Path, file_size: int) -> tuple[str, Path | None]:
        """Return (sha256, existing_original_path_if_duplicate)."""
        # Stage 1: only query matching hashes if another file has the same byte size
        if not self.store.has_size(file_size):
            sha256 = compute_sha256(path)
            return sha256, None

        # Stage 2: exact content verification via SHA-256
        sha256 = compute_sha256(path)
        candidates = self.store.find_by_hash(sha256, file_size)
        resolved_source = path.resolve()

        for candidate in candidates:
            if candidate.resolve() == resolved_source:
                continue
            if candidate.exists():
                return sha256, candidate
            # Prune stale index entries whose target file was manually deleted
            self.store.remove_indexed_path(candidate)

        return sha256, None
