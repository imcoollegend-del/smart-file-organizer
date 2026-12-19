"""Core orchestration engine connecting classifier, duplicate/version detectors,
organizer rules, quarantine review gate, executor, and SQLite storage.
"""

from __future__ import annotations

import logging
import re
import shutil
import uuid
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

from core.contracts import (
    ActionType,
    AppConfig,
    DuplicatePolicy,
    MovePlan,
    QuarantineItem,
    ReviewDecision,
)
from core.event_bus import EventBus
from modules.classifier.document_classifier import (
    DocumentClassifier,
    extract_text_offline,
)
from modules.executor.file_ops import resolve_collision, safe_move, send_to_recycle_bin
from modules.organizer.rules import (
    FinancialYearOrganizer,
    build_hierarchy_destination,
    compute_financial_year,
    create_named_target_folders,
    get_reference_date,
    should_ignore_file,
)
from modules.scanner.deduplicator import DuplicateDetector, compute_sha256
from modules.scanner.version_detector import VersionDetector, normalize_version_key
from storage.db import LocalStore

logger = logging.getLogger(__name__)
CategoryPrompter = Callable[[Path, str, str | None, str], str]


def _new_batch_id() -> str:
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def _safe_delete_after_confirmation(path: Path) -> str:
    """Delete a file ONLY after explicit user confirmation.
    Uses Recycle Bin if send2trash is available; otherwise unlinks."""
    if not path.exists():
        return "already_missing"
    if send_to_recycle_bin(path):
        return "recycle_bin"
    path.unlink()
    return "deleted"


class OrganizerEngine:
    def __init__(
        self,
        cfg: AppConfig,
        store: LocalStore,
        event_bus: EventBus | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.event_bus = event_bus or EventBus()
        self.classifier = DocumentClassifier(cfg)
        self.deduplicator = DuplicateDetector(store)
        self.version_detector = VersionDetector(store)
        self.organizer = FinancialYearOrganizer(cfg)

    def _is_inside_excluded(self, path: Path, current_source_dir: Path | None = None) -> bool:
        resolved = path.resolve()
        # Always exclude internal safety/state folders
        for always_excluded in (
            self.cfg.resolved_duplicates_folder(),
            self.cfg.resolved_versions_archive_folder(),
            (self.cfg.resolved_target_folder() / "data").resolve(),
        ):
            try:
                resolved.relative_to(always_excluded)
                return True
            except ValueError:
                pass

        resolved_src = current_source_dir.resolve() if current_source_dir else None
        for target_root in self.cfg.resolved_target_folders():
            try:
                resolved.relative_to(target_root)
            except ValueError:
                continue
            # Special case: in-place organizing (source folder == target folder).
            # Loose files sitting directly at the root MUST be processed & routed
            # into their respective subfolders; files already inside subfolders
            # stay untouched to prevent re-moving or infinite loops.
            if resolved_src is not None and resolved_src == target_root:
                if resolved.parent == target_root:
                    return False
                return True
            return True
        return False

    def _fuzzy_match_folder(self, folder_label: str, text: str) -> float:
        """Return best similarity ratio >= threshold if folder_label matches near a token/phrase in text."""
        key_norm = re.sub(r"[\s_\-]+", " ", folder_label.lower()).strip()
        if not key_norm or not text:
            return 0.0
        # For single-word folder names, compare against word tokens
        if " " not in key_norm:
            threshold = self.cfg.named_folder_fuzzy_threshold
            k_len = len(key_norm)
            best = 0.0
            seen: set[str] = set()
            for tok in re.findall(r"[A-Za-z0-9]+", text.lower()):
                if tok in seen:
                    continue
                seen.add(tok)
                if abs(len(tok) - k_len) > max(2, k_len // 2):
                    continue
                ratio = SequenceMatcher(None, key_norm, tok).ratio()
                if ratio > best:
                    best = ratio
                if best >= 0.99:
                    break
            return round(best, 2) if best >= threshold else 0.0
        # For multi-word folder names, match phrase words presence
        words = [w for w in key_norm.split() if len(w) >= 2]
        if words and all(w in text.lower() for w in words):
            return 0.90
        return 0.0

    def _discover_existing_target_folders(self) -> list[Path]:
        """Discover already-existing real subfolders inside target_root so incoming
        files prefer matching them FIRST before creating or asking for new folders."""
        target_root = self.cfg.resolved_target_folder()
        try:
            if not target_root.exists():
                return []
            entries = sorted(target_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            logger.warning("Cannot inspect target folder right now: %s", target_root)
            return []
        excluded = {
            self.cfg.resolved_duplicates_folder(),
            self.cfg.resolved_versions_archive_folder(),
        }
        discovered: list[Path] = []
        for entry in entries:
            if not entry.is_dir():
                continue
            if entry.name.startswith(".") or entry.name.startswith("_"):
                continue
            if entry.name.lower() == "data":
                continue
            resolved = entry.resolve()
            if resolved in excluded:
                continue
            discovered.append(resolved)
        return discovered

    def _collect_smart_route_candidates(self) -> list[Path]:
        candidates: list[Path] = []
        seen: set[Path] = set()
        target_root = self.cfg.resolved_target_folder()

        # Priority 1: Already-existing subfolders inside target_root
        if self.cfg.prefer_existing_target_folders:
            for existing in self._discover_existing_target_folders():
                if existing not in seen:
                    seen.add(existing)
                    candidates.append(existing)

        # Priority 2: Explicit named folders created/configured by the user
        for name in self.cfg.named_folders:
            cleaned = name.strip()
            if cleaned:
                p = (target_root / cleaned).resolve()
                if p not in seen:
                    seen.add(p)
                    candidates.append(p)

        # Priority 3: Extra target folder paths listed in target_folders[1:]
        for extra in self.cfg.resolved_target_folders()[1:]:
            if extra not in seen:
                seen.add(extra)
                candidates.append(extra)
        return candidates

    def _match_specific_target_folder(self, source: Path) -> tuple[Path | None, str | None]:
        """In 'smart_route' mode, check exact AND nearby/fuzzy match against named
        target folders (filename first, then inside document content). Returns
        (None, None) if unrelated so the file uses the default target & standard rules."""
        if self.cfg.target_mode != "smart_route":
            return None, None
        candidates = self._collect_smart_route_candidates()
        if not candidates:
            return None, None

        name_norm = re.sub(r"[\s_\-]+", " ", source.stem.lower()).strip()

        # Pass 1: Exact filename match (highest priority)
        for candidate in candidates:
            folder_label = candidate.name.strip()
            key_norm = re.sub(r"[\s_\-]+", " ", folder_label.lower()).strip()
            if key_norm and key_norm in name_norm:
                return candidate, f"Matched folder '{folder_label}' (filename)"

        # Pass 2: Fuzzy / nearby filename match
        best_cand: Path | None = None
        best_score = 0.0
        for candidate in candidates:
            score = self._fuzzy_match_folder(candidate.name.strip(), name_norm)
            if score > best_score:
                best_score = score
                best_cand = candidate
        if best_cand is not None:
            return best_cand, f"Nearby match folder '{best_cand.name}' (filename {int(best_score * 100)}%)"

        # Pass 3: Exact content match
        raw_text = extract_text_offline(source, self.cfg.max_text_read_bytes)
        if not raw_text:
            return None, None
        body_norm = re.sub(r"[\s_\-]+", " ", raw_text.lower())

        for candidate in candidates:
            folder_label = candidate.name.strip()
            key_norm = re.sub(r"[\s_\-]+", " ", folder_label.lower()).strip()
            if key_norm and key_norm in body_norm:
                return candidate, f"Matched folder '{folder_label}' (content)"

        # Pass 4: Fuzzy / nearby content match
        best_cand = None
        best_score = 0.0
        for candidate in candidates:
            score = self._fuzzy_match_folder(candidate.name.strip(), body_norm)
            if score > best_score:
                best_score = score
                best_cand = candidate
        if best_cand is not None:
            return best_cand, f"Nearby match folder '{best_cand.name}' (content {int(best_score * 100)}%)"

        return None, None

    def plan_file(
        self,
        source: Path,
        category_prompter: CategoryPrompter | None = None,
    ) -> MovePlan:
        if not source.exists() or not source.is_file():
            return MovePlan(
                source=source,
                destination=source,
                action=ActionType.SKIP_MISSING,
                reason="File does not exist",
            )

        ignored, reason = should_ignore_file(source, self.cfg)
        if ignored:
            return MovePlan(
                source=source,
                destination=source,
                action=ActionType.SKIP_TEMP,
                reason=reason,
            )

        file_size = source.stat().st_size
        ref_date = get_reference_date(source, self.cfg.date_source)
        classification = self.classifier.classify(source)
        category = classification.category

        # Allow interactive direction when user wants to choose/create a folder name
        if category_prompter is not None:
            category = category_prompter(
                source,
                classification.category,
                classification.detected_fy,
                classification.reason,
            )

        # Stage 1 & 2 exact duplicate check (size -> SHA-256)
        sha256, existing_original = self.deduplicator.check_duplicate(source, file_size)

        if existing_original is not None:
            dup_dest, fy_label = self.organizer.build_duplicate_destination(
                source,
                ref_date=ref_date,
                category=category,
                is_financial_related=classification.is_financial_related,
                detected_fy=classification.detected_fy,
            )
            return MovePlan(
                source=source,
                destination=dup_dest,
                action=ActionType.QUARANTINE_DUPLICATE,
                reason=f"Exact duplicate of {existing_original.name} (SHA-256 match) - held for review",
                file_size=file_size,
                sha256=sha256,
                duplicate_of=existing_original,
                financial_year=fy_label,
                category=category,
                is_financial_related=classification.is_financial_related,
            )

        # Stage 3: Check for version / upgrade of an earlier file (different content)
        version_match = None
        if self.cfg.detect_version_upgrades:
            version_match = self.version_detector.check_upgrade(source, sha256)

        # Smart target routing: if user listed specific named target folders,
        # route matching documents to THAT specific folder (preserving FY/Category/Date inside it);
        # all other files fall back cleanly to the primary target folder.
        matched_target, target_reason = self._match_specific_target_folder(source)

        # If user asked to hold unmatched files for manual decision, keep them untouched
        if (
            self.cfg.hold_unmatched_for_decision
            and self.cfg.target_mode == "smart_route"
            and matched_target is None
        ):
            fy_hint = classification.detected_fy or compute_financial_year(
                ref_date, self.cfg.fy_start_month
            )
            return MovePlan(
                source=source,
                destination=source,
                action=ActionType.SKIP_UNMATCHED,
                reason="No existing or listed folder matched — awaiting your instruction",
                file_size=file_size,
                sha256=sha256,
                financial_year=fy_hint,
                category=category,
                is_financial_related=classification.is_financial_related,
            )

        active_levels = [lvl for lvl in self.cfg.hierarchy_levels if lvl and lvl != "none"]
        if active_levels:
            fy_label: str | None = classification.detected_fy or compute_financial_year(
                ref_date, self.cfg.fy_start_month
            )
            matched_folder_name: str | None = None
            target_root = self.cfg.resolved_target_folder()

            if matched_target is not None:
                # If matched target lives inside target_root, use its folder name for 'named_folder'
                try:
                    matched_target.resolve().relative_to(target_root)
                    matched_folder_name = matched_target.name
                except ValueError:
                    # External custom path: root inside that external path directly
                    target_root = matched_target.resolve()
                    matched_folder_name = None

            dest = build_hierarchy_destination(
                source=source,
                target_root=target_root,
                levels=active_levels,
                ref_date=ref_date,
                fy_label=fy_label,
                category=category,
                matched_folder_name=matched_folder_name,
                prefix_timestamp=self.cfg.prefix_timestamp_on_name,
            )
            if "financial_year" not in active_levels:
                fy_label = None
        else:
            dest, fy_label = self.organizer.build_destination(
                source,
                ref_date=ref_date,
                category=category,
                is_financial_related=classification.is_financial_related,
                detected_fy=classification.detected_fy,
                target_root_override=matched_target,
            )

        if source.resolve() == dest.resolve():
            return MovePlan(
                source=source,
                destination=dest,
                action=ActionType.SKIP_SAME_PATH,
                reason="Already at destination path",
                file_size=file_size,
                sha256=sha256,
                financial_year=fy_label,
                category=category,
                is_financial_related=classification.is_financial_related,
            )

        if version_match is not None:
            status_word = "newer upgrade" if version_match.is_newer else "older revision"
            fy_note = f" | {fy_label}" if fy_label else ""
            return MovePlan(
                source=source,
                destination=dest,
                action=ActionType.ORGANIZE_VERSION_UPGRADE,
                reason=f"Detected {status_word} of {version_match.existing_path.name} ({category}{fy_note})",
                file_size=file_size,
                sha256=sha256,
                financial_year=fy_label,
                category=category,
                is_financial_related=classification.is_financial_related,
                version_of=version_match.existing_path,
                is_newer_version=version_match.is_newer,
            )

        fy_note = f" / {fy_label}" if fy_label else ""
        route_note = f"{target_reason} | " if target_reason else ""
        return MovePlan(
            source=source,
            destination=dest,
            action=ActionType.ORGANIZE,
            reason=f"{route_note}{category}{fy_note} ({classification.reason})",
            file_size=file_size,
            sha256=sha256,
            financial_year=fy_label,
            category=category,
            is_financial_related=classification.is_financial_related,
        )

    def execute_plan(
        self,
        plan: MovePlan,
        batch_id: str,
        dry_run: bool = False,
    ) -> MovePlan:
        executable = {
            ActionType.ORGANIZE,
            ActionType.ORGANIZE_VERSION_UPGRADE,
            ActionType.QUARANTINE_DUPLICATE,
        }
        if plan.action not in executable:
            return plan

        if dry_run:
            self.event_bus.publish("file.planned", {"plan": plan, "dry_run": True})
            return plan

        try:
            if plan.action == ActionType.QUARANTINE_DUPLICATE:
                if self.cfg.duplicate_policy == DuplicatePolicy.SKIP.value:
                    logger.info("Skipping duplicate: %s", plan.source)
                    return plan

                # Compute proposed target path BEFORE moving the source file out
                proposed_dest, _ = self.organizer.build_destination(
                    plan.source,
                    category=plan.category,
                    is_financial_related=plan.is_financial_related,
                    detected_fy=plan.financial_year,
                )
                # Always quarantine first so the user explicitly reviews & approves deletion
                final_dest = safe_move(plan.source, plan.destination)
                review_id = self.store.add_quarantine_review(
                    batch_id=batch_id,
                    quarantined_path=final_dest,
                    original_source_path=plan.source,
                    existing_original_path=plan.duplicate_of or plan.source,
                    proposed_destination=proposed_dest,
                    file_size=plan.file_size,
                    sha256=plan.sha256 or "",
                    category=plan.category or self.cfg.default_category,
                    financial_year=plan.financial_year,
                    is_financial_related=plan.is_financial_related,
                    reason=plan.reason,
                )
                self.store.log_action(
                    batch_id=batch_id,
                    action=ActionType.QUARANTINE_DUPLICATE,
                    source=plan.source,
                    destination=final_dest,
                    file_size=plan.file_size,
                    sha256=plan.sha256,
                    reason=f"{plan.reason} [review #{review_id}]",
                )
                executed = MovePlan(
                    source=plan.source,
                    destination=final_dest,
                    action=plan.action,
                    reason=f"{plan.reason} [review #{review_id}]",
                    file_size=plan.file_size,
                    sha256=plan.sha256,
                    duplicate_of=plan.duplicate_of,
                    financial_year=plan.financial_year,
                    category=plan.category,
                    is_financial_related=plan.is_financial_related,
                )
                self.event_bus.publish("file.duplicate", {"plan": executed, "review_id": review_id})
                return executed

            # Version upgrade: archive the older existing copy cleanly if configured
            if (
                plan.action == ActionType.ORGANIZE_VERSION_UPGRADE
                and plan.is_newer_version
                and plan.version_of is not None
                and plan.version_of.exists()
                and self.cfg.archive_old_versions
            ):
                arch_dest = self.organizer.build_version_archive_destination(
                    plan.version_of,
                    fy_label=plan.financial_year,
                    category=plan.category,
                )
                archived_path = safe_move(plan.version_of, arch_dest)
                self.store.remove_indexed_path(plan.version_of)
                self.store.log_action(
                    batch_id=batch_id,
                    action=ActionType.ORGANIZE_VERSION_UPGRADE,
                    source=plan.version_of,
                    destination=archived_path,
                    file_size=archived_path.stat().st_size,
                    sha256=None,
                    reason=f"Archived older version superseded by {plan.source.name}",
                )
                self.event_bus.publish(
                    "file.version_archived",
                    {"from": str(plan.version_of), "to": str(archived_path)},
                )

            final_dest = safe_move(plan.source, plan.destination)
            if plan.sha256 is not None:
                self.store.upsert_indexed_file(
                    sha256=plan.sha256,
                    file_size=plan.file_size,
                    current_path=final_dest,
                    original_name=plan.source.name,
                    financial_year=plan.financial_year,
                    category=plan.category,
                    version_key=normalize_version_key(plan.source),
                )
            self.store.log_action(
                batch_id=batch_id,
                action=plan.action,
                source=plan.source,
                destination=final_dest,
                file_size=plan.file_size,
                sha256=plan.sha256,
                reason=plan.reason,
            )

            # Mirror copy into any additional configured target folders
            if self.cfg.target_mode == "mirror_to_all":
                all_targets = self.cfg.resolved_target_folders()
                if len(all_targets) > 1:
                    primary_root = all_targets[0]
                    try:
                        rel_path = final_dest.relative_to(primary_root)
                    except ValueError:
                        rel_path = Path(final_dest.name)
                    for extra_target in all_targets[1:]:
                        mirror_candidate = extra_target / rel_path
                        mirror_candidate.parent.mkdir(parents=True, exist_ok=True)
                        mirror_final = resolve_collision(mirror_candidate)
                        shutil.copy2(str(final_dest), str(mirror_final))
                        self.store.log_action(
                            batch_id=batch_id,
                            action=ActionType.MIRROR_COPY,
                            source=final_dest,
                            destination=mirror_final,
                            file_size=plan.file_size,
                            sha256=plan.sha256,
                            reason=f"Mirrored to extra target folder {extra_target.name}",
                        )
                        self.event_bus.publish(
                            "file.mirrored",
                            {"from": str(final_dest), "to": str(mirror_final)},
                        )

            executed = MovePlan(
                source=plan.source,
                destination=final_dest,
                action=plan.action,
                reason=plan.reason,
                file_size=plan.file_size,
                sha256=plan.sha256,
                financial_year=plan.financial_year,
                category=plan.category,
                is_financial_related=plan.is_financial_related,
                version_of=plan.version_of,
                is_newer_version=plan.is_newer_version,
            )
            event_name = (
                "file.upgraded"
                if plan.action == ActionType.ORGANIZE_VERSION_UPGRADE
                else "file.organized"
            )
            self.event_bus.publish(event_name, {"plan": executed})
            return executed
        except Exception as exc:
            logger.exception("Failed executing plan for %s", plan.source)
            self.store.log_action(
                batch_id=batch_id,
                action=ActionType.ERROR,
                source=plan.source,
                destination=plan.destination,
                file_size=plan.file_size,
                sha256=plan.sha256,
                reason=str(exc),
            )
            return MovePlan(
                source=plan.source,
                destination=plan.destination,
                action=ActionType.ERROR,
                reason=str(exc),
                file_size=plan.file_size,
                sha256=plan.sha256,
            )

    def route_files_to_folder(
        self,
        paths: list[Path],
        folder_name: str,
        batch_id: str | None = None,
    ) -> tuple[str, list[MovePlan]]:
        """Create target_root/<folder_name> and route the given unmatched files into it,
        applying active Hierarchy Steps / FY / Category / Date organization inside it."""
        b_id = batch_id or _new_batch_id()
        target_root = self.cfg.resolved_target_folder()
        created = create_named_target_folders(target_root, [folder_name])
        chosen_folder = created[0] if created else (target_root / folder_name.strip())
        outcomes: list[MovePlan] = []

        for src in paths:
            if not src.exists() or not src.is_file():
                continue
            ref_date = get_reference_date(src, self.cfg.date_source)
            classification = self.classifier.classify(src)
            file_size = src.stat().st_size
            sha256 = compute_sha256(src)
            active_levels = [lvl for lvl in self.cfg.hierarchy_levels if lvl and lvl != "none"]
            if active_levels:
                fy_label = classification.detected_fy or compute_financial_year(
                    ref_date, self.cfg.fy_start_month
                )
                dest = build_hierarchy_destination(
                    source=src,
                    target_root=target_root,
                    levels=active_levels,
                    ref_date=ref_date,
                    fy_label=fy_label,
                    category=classification.category,
                    matched_folder_name=chosen_folder.name,
                    prefix_timestamp=self.cfg.prefix_timestamp_on_name,
                )
            else:
                dest, fy_label = self.organizer.build_destination(
                    src,
                    ref_date=ref_date,
                    category=classification.category,
                    is_financial_related=classification.is_financial_related,
                    detected_fy=classification.detected_fy,
                    target_root_override=chosen_folder,
                )
            plan = MovePlan(
                source=src,
                destination=dest,
                action=ActionType.ORGANIZE,
                reason=f"User-directed folder '{chosen_folder.name}'",
                file_size=file_size,
                sha256=sha256,
                financial_year=fy_label,
                category=classification.category,
                is_financial_related=classification.is_financial_related,
            )
            outcomes.append(self.execute_plan(plan, b_id, dry_run=False))

        return b_id, outcomes

    def place_files_openly_in_target(
        self,
        paths: list[Path],
        batch_id: str | None = None,
    ) -> tuple[str, list[MovePlan]]:
        """Place unmatched files openly directly inside target_root (no subfolder) so
        the user can inspect and sort each file manually."""
        b_id = batch_id or _new_batch_id()
        target_root = self.cfg.resolved_target_folder()
        target_root.mkdir(parents=True, exist_ok=True)
        outcomes: list[MovePlan] = []

        for src in paths:
            if not src.exists() or not src.is_file():
                continue
            file_size = src.stat().st_size
            sha256 = compute_sha256(src)
            dest = target_root / src.name
            plan = MovePlan(
                source=src,
                destination=dest,
                action=ActionType.ORGANIZE,
                reason="Placed openly in target root for manual sorting",
                file_size=file_size,
                sha256=sha256,
            )
            outcomes.append(self.execute_plan(plan, b_id, dry_run=False))

        return b_id, outcomes

    def process_file(
        self,
        source: Path,
        dry_run: bool = False,
        batch_id: str | None = None,
        category_prompter: CategoryPrompter | None = None,
    ) -> MovePlan:
        plan = self.plan_file(source, category_prompter=category_prompter)
        return self.execute_plan(plan, batch_id or _new_batch_id(), dry_run=dry_run)

    def scan_and_organize(
        self,
        dry_run: bool = False,
        sources: list[Path] | None = None,
        category_prompter: CategoryPrompter | None = None,
    ) -> tuple[str, list[MovePlan]]:
        source_dirs = self.cfg.resolved_source_folders(sources)
        missing = [d for d in source_dirs if not d.exists()]
        if missing:
            raise FileNotFoundError(
                "Source folder(s) do not exist: " + ", ".join(str(m) for m in missing)
            )

        # Ensure any configured named folders exist on disk before organizing (non-dry-run)
        if not dry_run and self.cfg.target_mode == "smart_route" and self.cfg.named_folders:
            create_named_target_folders(self.cfg.resolved_target_folder(), self.cfg.named_folders)

        batch_id = _new_batch_id()
        results: list[MovePlan] = []
        seen_hashes: dict[tuple[int, str], Path] = {}

        for src_dir in source_dirs:
            iterator = src_dir.rglob("*") if self.cfg.recursive_scan else src_dir.iterdir()
            for entry in sorted(iterator, key=lambda p: p.name.lower()):
                if not entry.is_file():
                    continue
                if self._is_inside_excluded(entry, current_source_dir=src_dir):
                    continue

                plan = self.plan_file(entry, category_prompter=category_prompter)
                # Ensure dry-run also catches duplicates within the same batch
                if (
                    dry_run
                    and plan.action in {ActionType.ORGANIZE, ActionType.ORGANIZE_VERSION_UPGRADE}
                    and plan.sha256 is not None
                ):
                    key = (plan.file_size, plan.sha256)
                    if key in seen_hashes:
                        dup_dest, fy_label = self.organizer.build_duplicate_destination(
                            entry,
                            category=plan.category,
                            is_financial_related=plan.is_financial_related,
                            detected_fy=plan.financial_year,
                        )
                        plan = MovePlan(
                            source=entry,
                            destination=dup_dest,
                            action=ActionType.QUARANTINE_DUPLICATE,
                            reason=f"Duplicate of {seen_hashes[key].name} (same batch) - held for review",
                            file_size=plan.file_size,
                            sha256=plan.sha256,
                            duplicate_of=seen_hashes[key],
                            financial_year=fy_label,
                            category=plan.category,
                            is_financial_related=plan.is_financial_related,
                        )
                    else:
                        seen_hashes[key] = entry

                results.append(self.execute_plan(plan, batch_id, dry_run=dry_run))

        return batch_id, results

    def apply_review_decision(
        self,
        review_id: int,
        decision: ReviewDecision,
    ) -> tuple[QuarantineItem, str]:
        """Resolve a quarantined duplicate ONLY on explicit user instruction."""
        item = self.store.get_review_by_id(review_id)
        if item is None:
            raise ValueError(f"Review item #{review_id} not found.")

        q_path = Path(item.quarantined_path)
        orig_path = Path(item.existing_original_path)
        proposed_dest = Path(item.proposed_destination)
        batch_id = _new_batch_id()

        if decision == ReviewDecision.KEEP_ORIGINAL_DELETE_DUP:
            method = _safe_delete_after_confirmation(q_path)
            self.store.resolve_review(review_id, decision)
            self.store.log_action(
                batch_id=batch_id,
                action=ActionType.QUARANTINE_DUPLICATE,
                source=q_path,
                destination=Path(method.upper()),
                file_size=item.file_size,
                sha256=item.sha256,
                reason=f"Confirmed review #{review_id}: kept original {orig_path.name}, deleted duplicate ({method})",
            )
            return item, f"Kept original '{orig_path.name}' and removed duplicate ({method})."

        if decision == ReviewDecision.PROMOTE_DUP_AS_ORIGINAL:
            if not q_path.exists():
                raise FileNotFoundError(f"Quarantined file is missing: {q_path}")
            # Remove the old original ONLY on explicit user approval
            if orig_path.exists() and orig_path.resolve() != q_path.resolve():
                _safe_delete_after_confirmation(orig_path)
                self.store.remove_indexed_path(orig_path)
            final_dest = safe_move(q_path, proposed_dest)
            self.store.upsert_indexed_file(
                sha256=item.sha256,
                file_size=item.file_size,
                current_path=final_dest,
                original_name=Path(item.original_source_path).name,
                financial_year=item.financial_year,
                category=item.category,
                version_key=normalize_version_key(final_dest),
            )
            self.store.resolve_review(review_id, decision)
            self.store.log_action(
                batch_id=batch_id,
                action=ActionType.ORGANIZE,
                source=q_path,
                destination=final_dest,
                file_size=item.file_size,
                sha256=item.sha256,
                reason=f"Confirmed review #{review_id}: promoted duplicate as official original",
            )
            return item, f"Promoted quarantined copy as original -> '{final_dest}'."

        # KEEP_BOTH
        if not q_path.exists():
            raise FileNotFoundError(f"Quarantined file is missing: {q_path}")
        final_dest = safe_move(q_path, proposed_dest)
        self.store.upsert_indexed_file(
            sha256=item.sha256,
            file_size=item.file_size,
            current_path=final_dest,
            original_name=Path(item.original_source_path).name,
            financial_year=item.financial_year,
            category=item.category,
            version_key=normalize_version_key(final_dest),
        )
        self.store.resolve_review(review_id, decision)
        self.store.log_action(
            batch_id=batch_id,
            action=ActionType.ORGANIZE,
            source=q_path,
            destination=final_dest,
            file_size=item.file_size,
            sha256=item.sha256,
            reason=f"Confirmed review #{review_id}: kept both copies",
        )
        return item, f"Released duplicate and saved both -> '{final_dest}'."

    def rebuild_index(self) -> int:
        """Scan target_folder and index existing files so future runs detect duplicates & upgrades."""
        target_dir = self.cfg.resolved_target_folder()
        if not target_dir.exists():
            return 0
        excluded_dirs = (
            self.cfg.resolved_duplicates_folder(),
            self.cfg.resolved_versions_archive_folder(),
        )
        count = 0
        for entry in target_dir.rglob("*"):
            if not entry.is_file():
                continue
            skip = False
            for exc in excluded_dirs:
                try:
                    entry.resolve().relative_to(exc)
                    skip = True
                    break
                except ValueError:
                    pass
            if skip:
                continue
            stat = entry.stat()
            sha256 = compute_sha256(entry)
            classification = self.classifier.classify(entry)
            ref_date = get_reference_date(entry, self.cfg.date_source)
            fy = (
                classification.detected_fy
                or compute_financial_year(ref_date, self.cfg.fy_start_month)
                if classification.is_financial_related
                else None
            )
            self.store.upsert_indexed_file(
                sha256=sha256,
                file_size=stat.st_size,
                current_path=entry.resolve(),
                original_name=entry.name,
                financial_year=fy,
                category=classification.category,
                version_key=normalize_version_key(entry),
            )
            count += 1
        return count

    def undo_last_batch(self) -> tuple[str | None, int, list[str]]:
        batch_id = self.store.get_latest_batch_id()
        if not batch_id:
            return None, 0, []
        reverted, errors = self.undo_batch(batch_id)
        return batch_id, reverted, errors

    def undo_batch(self, batch_id: str) -> tuple[int, list[str]]:
        actions = self.store.get_batch_actions(batch_id)
        reverted = 0
        errors: list[str] = []

        for record in actions:
            if record.action not in {
                ActionType.ORGANIZE,
                ActionType.ORGANIZE_VERSION_UPGRADE,
                ActionType.MIRROR_COPY,
                ActionType.QUARANTINE_DUPLICATE,
            }:
                continue
            dest = Path(record.destination)
            src = Path(record.source)
            if str(dest) in {"RECYCLE_BIN", "DELETED", "ALREADY_MISSING"}:
                errors.append(
                    f"Cannot auto-restore confirmed deletion: {src.name} (restore from Recycle Bin if available)."
                )
                continue
            if not dest.exists():
                errors.append(f"Missing destination file, skipped undo: {dest}")
                continue
            try:
                if record.action == ActionType.MIRROR_COPY:
                    dest.unlink()
                    if record.action_id is not None:
                        self.store.mark_reverted(record.action_id)
                    reverted += 1
                    self.event_bus.publish(
                        "file.reverted",
                        {"from": str(dest), "to": "(removed mirror copy)"},
                    )
                    continue
                restored_path = safe_move(dest, src)
                if record.action in {ActionType.ORGANIZE, ActionType.ORGANIZE_VERSION_UPGRADE}:
                    self.store.remove_indexed_path(dest)
                if record.action_id is not None:
                    self.store.mark_reverted(record.action_id)
                reverted += 1
                self.event_bus.publish(
                    "file.reverted",
                    {"from": str(dest), "to": str(restored_path)},
                )
            except Exception as exc:
                errors.append(f"Failed reverting {dest} -> {src}: {exc}")

        return reverted, errors
