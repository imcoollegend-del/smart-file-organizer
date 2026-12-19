"""SQLite persistence layer for file index, versions, duplicate review queue, and undo log."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Iterator

from core.contracts import (
    ActionRecord,
    ActionType,
    QuarantineItem,
    ReviewDecision,
    ReviewStatus,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LocalStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS file_index (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sha256 TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    current_path TEXT NOT NULL UNIQUE,
                    original_name TEXT NOT NULL,
                    financial_year TEXT,
                    category TEXT,
                    version_key TEXT,
                    indexed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_file_size ON file_index(file_size);
                CREATE INDEX IF NOT EXISTS idx_file_sha256 ON file_index(sha256);

                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    action TEXT NOT NULL,
                    source TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    sha256 TEXT,
                    reason TEXT NOT NULL,
                    reverted INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_action_batch ON action_log(batch_id);

                CREATE TABLE IF NOT EXISTS quarantine_review (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    quarantined_path TEXT NOT NULL,
                    original_source_path TEXT NOT NULL,
                    existing_original_path TEXT NOT NULL,
                    proposed_destination TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    category TEXT NOT NULL,
                    financial_year TEXT,
                    is_financial_related INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    decision TEXT,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_qr_status ON quarantine_review(status);
                """
            )
            # Safe migration for pre-existing databases created before category/version_key
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(file_index)").fetchall()
            }
            if "category" not in existing_cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN category TEXT")
            if "version_key" not in existing_cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN version_key TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_file_version_key ON file_index(version_key)"
            )

    def has_size(self, file_size: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM file_index WHERE file_size = ? LIMIT 1",
                (file_size,),
            ).fetchone()
            return row is not None

    def find_by_hash(self, sha256: str, file_size: int) -> list[Path]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT current_path FROM file_index WHERE sha256 = ? AND file_size = ?",
                (sha256, file_size),
            ).fetchall()
        return [Path(row["current_path"]) for row in rows]

    def find_by_version_key(self, version_key: str) -> list[tuple[Path, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT current_path, sha256 FROM file_index WHERE version_key = ? ORDER BY indexed_at DESC",
                (version_key,),
            ).fetchall()
        return [(Path(row["current_path"]), row["sha256"]) for row in rows]

    def upsert_indexed_file(
        self,
        sha256: str,
        file_size: int,
        current_path: Path,
        original_name: str,
        financial_year: str | None = None,
        category: str | None = None,
        version_key: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_index (sha256, file_size, current_path, original_name, financial_year, category, version_key, indexed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(current_path) DO UPDATE SET
                    sha256 = excluded.sha256,
                    file_size = excluded.file_size,
                    original_name = excluded.original_name,
                    financial_year = excluded.financial_year,
                    category = excluded.category,
                    version_key = excluded.version_key,
                    indexed_at = excluded.indexed_at
                """,
                (
                    sha256,
                    file_size,
                    str(current_path),
                    original_name,
                    financial_year,
                    category,
                    version_key,
                    _utc_now_iso(),
                ),
            )

    def remove_indexed_path(self, path: Path) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM file_index WHERE current_path = ?", (str(path),))

    def log_action(
        self,
        batch_id: str,
        action: ActionType,
        source: Path,
        destination: Path,
        file_size: int,
        sha256: str | None,
        reason: str,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO action_log (batch_id, timestamp, action, source, destination, file_size, sha256, reason, reverted)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    batch_id,
                    _utc_now_iso(),
                    action.value,
                    str(source),
                    str(destination),
                    file_size,
                    sha256,
                    reason,
                ),
            )
            return int(cur.lastrowid)

    def add_quarantine_review(
        self,
        batch_id: str,
        quarantined_path: Path,
        original_source_path: Path,
        existing_original_path: Path,
        proposed_destination: Path,
        file_size: int,
        sha256: str,
        category: str,
        financial_year: str | None,
        is_financial_related: bool,
        reason: str,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO quarantine_review (
                    batch_id, created_at, quarantined_path, original_source_path,
                    existing_original_path, proposed_destination, file_size, sha256,
                    category, financial_year, is_financial_related, reason, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    _utc_now_iso(),
                    str(quarantined_path),
                    str(original_source_path),
                    str(existing_original_path),
                    str(proposed_destination),
                    file_size,
                    sha256,
                    category,
                    financial_year,
                    1 if is_financial_related else 0,
                    reason,
                    ReviewStatus.PENDING.value,
                ),
            )
            return int(cur.lastrowid)

    def _row_to_quarantine(self, r: sqlite3.Row) -> QuarantineItem:
        return QuarantineItem(
            review_id=int(r["id"]),
            batch_id=r["batch_id"],
            created_at=r["created_at"],
            quarantined_path=r["quarantined_path"],
            original_source_path=r["original_source_path"],
            existing_original_path=r["existing_original_path"],
            proposed_destination=r["proposed_destination"],
            file_size=int(r["file_size"]),
            sha256=r["sha256"],
            category=r["category"],
            financial_year=r["financial_year"],
            is_financial_related=bool(r["is_financial_related"]),
            reason=r["reason"],
            status=ReviewStatus(r["status"]),
        )

    def get_pending_reviews(self) -> list[QuarantineItem]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM quarantine_review WHERE status = ? ORDER BY id ASC",
                (ReviewStatus.PENDING.value,),
            ).fetchall()
        return [self._row_to_quarantine(r) for r in rows]

    def get_review_by_id(self, review_id: int) -> QuarantineItem | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM quarantine_review WHERE id = ?",
                (review_id,),
            ).fetchone()
        return self._row_to_quarantine(row) if row else None

    def resolve_review(self, review_id: int, decision: ReviewDecision) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE quarantine_review
                SET status = ?, decision = ?, resolved_at = ?
                WHERE id = ?
                """,
                (ReviewStatus.RESOLVED.value, decision.value, _utc_now_iso(), review_id),
            )

    def get_latest_batch_id(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT batch_id FROM action_log
                WHERE reverted = 0 AND action IN (?, ?, ?)
                ORDER BY id DESC LIMIT 1
                """,
                (
                    ActionType.ORGANIZE.value,
                    ActionType.ORGANIZE_VERSION_UPGRADE.value,
                    ActionType.QUARANTINE_DUPLICATE.value,
                ),
            ).fetchone()
            return row["batch_id"] if row else None

    def get_batch_actions(self, batch_id: str) -> list[ActionRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, batch_id, timestamp, action, source, destination, file_size, sha256, reason, reverted
                FROM action_log
                WHERE batch_id = ? AND reverted = 0
                ORDER BY id DESC
                """,
                (batch_id,),
            ).fetchall()
        return [
            ActionRecord(
                action_id=int(r["id"]),
                batch_id=r["batch_id"],
                timestamp=r["timestamp"],
                action=ActionType(r["action"]),
                source=r["source"],
                destination=r["destination"],
                file_size=int(r["file_size"]),
                sha256=r["sha256"],
                reason=r["reason"],
                reverted=bool(r["reverted"]),
            )
            for r in rows
        ]

    def mark_reverted(self, action_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE action_log SET reverted = 1 WHERE id = ?",
                (action_id,),
            )

    def get_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            indexed = conn.execute("SELECT COUNT(*) AS c FROM file_index").fetchone()["c"]
            organized = conn.execute(
                "SELECT COUNT(*) AS c FROM action_log WHERE action IN (?, ?) AND reverted = 0",
                (ActionType.ORGANIZE.value, ActionType.ORGANIZE_VERSION_UPGRADE.value),
            ).fetchone()["c"]
            duplicates = conn.execute(
                "SELECT COUNT(*) AS c FROM action_log WHERE action = ? AND reverted = 0",
                (ActionType.QUARANTINE_DUPLICATE.value,),
            ).fetchone()["c"]
            pending_reviews = conn.execute(
                "SELECT COUNT(*) AS c FROM quarantine_review WHERE status = ?",
                (ReviewStatus.PENDING.value,),
            ).fetchone()["c"]
            reverted = conn.execute(
                "SELECT COUNT(*) AS c FROM action_log WHERE reverted = 1"
            ).fetchone()["c"]
        return {
            "indexed_files": int(indexed),
            "organized_active": int(organized),
            "duplicates_quarantined": int(duplicates),
            "pending_reviews": int(pending_reviews),
            "reverted_actions": int(reverted),
        }

    def get_recent_actions(self, limit: int = 10) -> list[ActionRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, batch_id, timestamp, action, source, destination, file_size, sha256, reason, reverted
                FROM action_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            ActionRecord(
                action_id=int(r["id"]),
                batch_id=r["batch_id"],
                timestamp=r["timestamp"],
                action=ActionType(r["action"]),
                source=r["source"],
                destination=r["destination"],
                file_size=int(r["file_size"]),
                sha256=r["sha256"],
                reason=r["reason"],
                reverted=bool(r["reverted"]),
            )
            for r in rows
        ]
