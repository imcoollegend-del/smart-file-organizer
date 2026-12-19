"""Offline keyword search (exact + fuzzy, filename + content) & targeted file collector.

Lets you search 1,000+ files for a term like 'Dholka' (including nearby
spellings like 'Dholaka' and text inside .txt/.md/.csv/.docx/.pdf files),
then snatch (move or copy) matches into a single custom folder organized by
any combination of Keyword, Financial Year, Category, Date, and Timestamp.
"""

from __future__ import annotations

import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from core.contracts import ActionType, AppConfig
from core.engine import OrganizerEngine
from modules.classifier.document_classifier import (
    DocumentClassifier,
    extract_text_offline,
)
from modules.executor.file_ops import safe_move
from modules.organizer.rules import (
    compute_financial_year,
    get_reference_date,
    should_ignore_file,
)
from modules.scanner.deduplicator import compute_sha256
from modules.scanner.version_detector import normalize_version_key

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


@dataclass
class SearchParams:
    query: str
    sources: list[Path]
    recursive: bool = True
    search_filename: bool = True
    search_content: bool = True
    fuzzy: bool = True
    fuzzy_threshold: float = 0.78  # 0.0 - 1.0 (higher = stricter nearby match)
    extensions: list[str] = field(default_factory=list)  # e.g. [".pdf", ".docx"]
    date_from: datetime | None = None
    date_to: datetime | None = None
    min_size_bytes: int | None = None
    max_size_bytes: int | None = None
    fy_filter: str | None = None  # e.g. "FY 2025-26"


@dataclass(frozen=True)
class SearchResult:
    path: Path
    match_type: str  # "name_exact", "name_fuzzy", "content_exact", "content_fuzzy"
    score: float
    snippet: str
    category: str
    financial_year: str
    is_financial_related: bool
    file_size: int
    modified_at: datetime


@dataclass
class CollectParams:
    query_label: str
    target_folder: Path
    target_folders: list[Path] = field(default_factory=list)
    group_by_keyword: bool = True
    include_fy: bool = True
    include_category: bool = False
    date_folder_format: str = "month_day"  # "none", "month", "month_day", "day_only"
    prefix_timestamp: bool = False
    copy_only: bool = False
    skip_duplicates: bool = False

    def resolved_targets(self) -> list[Path]:
        if self.target_folders:
            deduped: list[Path] = []
            for p in self.target_folders:
                rp = p.expanduser().resolve()
                if rp not in deduped:
                    deduped.append(rp)
            return deduped
        return [self.target_folder.expanduser().resolve()]


@dataclass(frozen=True)
class CollectOutcome:
    source: Path
    destination: Path
    action: str  # "MOVED", "COPIED", "DRY:MOVE", "DRY:COPY", "ERROR"
    reason: str


def _best_fuzzy_token(query_lower: str, text: str, threshold: float) -> tuple[float, str | None]:
    """Return (best_ratio, matched_token) for nearby spellings in tokenized text."""
    if not query_lower or not text:
        return 0.0, None
    best_ratio = 0.0
    best_tok: str | None = None
    q_len = len(query_lower)
    seen: set[str] = set()

    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0)
        tok_lower = tok.lower()
        if tok_lower in seen:
            continue
        seen.add(tok_lower)
        # Skip wildly different token lengths for speed & precision
        if abs(len(tok_lower) - q_len) > max(2, q_len // 2):
            continue
        ratio = SequenceMatcher(None, query_lower, tok_lower).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_tok = tok
        if best_ratio >= 0.99:
            break

    if best_ratio >= threshold:
        return round(best_ratio, 2), best_tok
    return 0.0, None


def _make_snippet(text: str, needle: str, radius: int = 45) -> str:
    if not text or not needle:
        return ""
    idx = text.lower().find(needle.lower())
    if idx < 0:
        return text[: radius * 2].replace("\n", " ").strip()
    start = max(0, idx - radius)
    end = min(len(text), idx + len(needle) + radius)
    excerpt = text[start:end].replace("\n", " ").replace("\r", " ")
    excerpt = re.sub(r"\s+", " ", excerpt).strip()
    if start > 0:
        excerpt = "..." + excerpt
    if end < len(text):
        excerpt = excerpt + "..."
    return excerpt


def _sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name).strip().strip(".")
    return cleaned or "Search_Results"


def search_files(cfg: AppConfig, params: SearchParams) -> list[SearchResult]:
    """Search one or more folders for exact & nearby matches in filenames and content."""
    query = params.query.strip()
    if not query:
        return []
    query_lower = query.lower()
    allowed_exts = {
        e.lower() if e.startswith(".") else f".{e.lower()}"
        for e in params.extensions
        if e.strip()
    }
    classifier = DocumentClassifier(cfg)
    results: list[SearchResult] = []
    seen_paths: set[Path] = set()

    for src_dir in params.sources:
        resolved_dir = src_dir.expanduser().resolve()
        if not resolved_dir.exists():
            continue
        iterator = resolved_dir.rglob("*") if params.recursive else resolved_dir.iterdir()

        for entry in iterator:
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)

            ignored, _ = should_ignore_file(entry, cfg)
            if ignored:
                continue

            if allowed_exts and entry.suffix.lower() not in allowed_exts:
                continue

            try:
                stat = entry.stat()
            except OSError:
                continue

            if params.min_size_bytes is not None and stat.st_size < params.min_size_bytes:
                continue
            if params.max_size_bytes is not None and stat.st_size > params.max_size_bytes:
                continue

            ref_dt = get_reference_date(entry, cfg.date_source)
            if params.date_from is not None and ref_dt < params.date_from:
                continue
            if params.date_to is not None and ref_dt > params.date_to:
                continue

            match_type: str | None = None
            score = 0.0
            snippet = ""
            body_text: str | None = None

            # 1. Filename matching (fastest)
            if params.search_filename:
                if query_lower in entry.name.lower():
                    match_type = "name_exact"
                    score = 1.0
                    snippet = f"Filename match: {entry.name}"
                elif params.fuzzy:
                    ratio, tok = _best_fuzzy_token(query_lower, entry.stem, params.fuzzy_threshold)
                    if ratio > 0 and tok:
                        match_type = "name_fuzzy"
                        score = ratio * 0.95
                        snippet = f"Nearby filename match: '{tok}' ({int(ratio * 100)}%)"

            # 2. Document content matching (only if needed or higher confidence desired)
            if params.search_content and match_type is None:
                body_text = extract_text_offline(entry, cfg.max_text_read_bytes)
                if body_text:
                    if query_lower in body_text.lower():
                        match_type = "content_exact"
                        score = 0.92
                        snippet = _make_snippet(body_text, query)
                    elif params.fuzzy:
                        ratio, tok = _best_fuzzy_token(query_lower, body_text, params.fuzzy_threshold)
                        if ratio > 0 and tok:
                            match_type = "content_fuzzy"
                            score = ratio * 0.85
                            snippet = f"~'{tok}' ({int(ratio * 100)}%): " + _make_snippet(body_text, tok)

            if match_type is None:
                continue

            classification = classifier.classify(entry)
            fy_label = classification.detected_fy or compute_financial_year(ref_dt, cfg.fy_start_month)

            if params.fy_filter and params.fy_filter.strip():
                if fy_label.lower() != params.fy_filter.strip().lower():
                    continue

            results.append(
                SearchResult(
                    path=resolved,
                    match_type=match_type,
                    score=round(score, 3),
                    snippet=snippet,
                    category=classification.category,
                    financial_year=fy_label,
                    is_financial_related=classification.is_financial_related,
                    file_size=stat.st_size,
                    modified_at=ref_dt,
                )
            )

    results.sort(key=lambda r: (-r.score, r.path.name.lower()))
    return results


def build_collected_destination(
    result: SearchResult,
    params: CollectParams,
    target_root: Path | None = None,
) -> Path:
    parts: list[str] = []
    if params.group_by_keyword:
        parts.append(_sanitize_folder_name(params.query_label))
    if params.include_fy:
        parts.append(result.financial_year)
    if params.include_category:
        parts.append(_sanitize_folder_name(result.category))
    if params.date_folder_format == "month":
        parts.append(result.modified_at.strftime("%Y-%m (%b)"))
    elif params.date_folder_format == "month_day":
        parts.append(result.modified_at.strftime("%Y-%m (%b)"))
        parts.append(result.modified_at.strftime("%Y-%m-%d"))
    elif params.date_folder_format == "day_only":
        parts.append(result.modified_at.strftime("%Y-%m-%d"))

    filename = result.path.name
    if params.prefix_timestamp:
        stamp = result.modified_at.strftime("%Y-%m-%d_%H%M%S_")
        if not filename.startswith(stamp[:10]):
            filename = f"{stamp}{filename}"

    root = (target_root or params.target_folder).expanduser().resolve()
    dest_dir = root.joinpath(*parts)
    return dest_dir / filename


def collect_matches(
    engine: OrganizerEngine,
    results: list[SearchResult],
    params: CollectParams,
    dry_run: bool = False,
) -> tuple[str, list[CollectOutcome]]:
    """Move or copy matched files into one OR multiple target folders with full audit/undo logging."""
    batch_id = f"collect-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    outcomes: list[CollectOutcome] = []
    seen_hashes: set[tuple[int, str]] = set()
    targets = params.resolved_targets()

    for res in results:
        primary_root = targets[0]
        dest = build_collected_destination(res, params, target_root=primary_root)
        if not res.path.exists():
            outcomes.append(CollectOutcome(res.path, dest, "ERROR", "Source file no longer exists"))
            continue

        sha256: str | None = None
        if params.skip_duplicates or not params.copy_only:
            sha256 = compute_sha256(res.path)
            if params.skip_duplicates:
                key = (res.file_size, sha256)
                if key in seen_hashes:
                    outcomes.append(CollectOutcome(res.path, dest, "SKIP_DUP", "Duplicate inside selection"))
                    continue
                seen_hashes.add(key)

        if dry_run:
            act = "DRY:COPY" if params.copy_only else "DRY:MOVE"
            outcomes.append(CollectOutcome(res.path, dest, act, res.match_type))
            for extra_root in targets[1:]:
                extra_dest = build_collected_destination(res, params, target_root=extra_root)
                outcomes.append(CollectOutcome(res.path, extra_dest, "DRY:COPY", f"Mirror -> {extra_root.name}"))
            continue

        try:
            if params.copy_only:
                dest.parent.mkdir(parents=True, exist_ok=True)
                final_dest = dest
                counter = 1
                while final_dest.exists():
                    final_dest = dest.parent / f"{dest.stem}_{counter}{dest.suffix}"
                    counter += 1
                shutil.copy2(str(res.path), str(final_dest))
                engine.store.log_action(
                    batch_id=batch_id,
                    action=ActionType.MIRROR_COPY,
                    source=res.path,
                    destination=final_dest,
                    file_size=res.file_size,
                    sha256=sha256,
                    reason=f"Collected copy for query '{params.query_label}' ({res.match_type})",
                )
                outcomes.append(CollectOutcome(res.path, final_dest, "COPIED", res.match_type))
            else:
                final_dest = safe_move(res.path, dest)
                if sha256 is not None:
                    engine.store.upsert_indexed_file(
                        sha256=sha256,
                        file_size=res.file_size,
                        current_path=final_dest,
                        original_name=res.path.name,
                        financial_year=res.financial_year if params.include_fy else None,
                        category=res.category,
                        version_key=normalize_version_key(res.path),
                    )
                engine.store.log_action(
                    batch_id=batch_id,
                    action=ActionType.ORGANIZE,
                    source=res.path,
                    destination=final_dest,
                    file_size=res.file_size,
                    sha256=sha256,
                    reason=f"Collected for query '{params.query_label}' ({res.match_type})",
                )
                outcomes.append(CollectOutcome(res.path, final_dest, "MOVED", res.match_type))

            # Copy into any additional target folders in the list
            for extra_root in targets[1:]:
                extra_dest = build_collected_destination(res, params, target_root=extra_root)
                extra_dest.parent.mkdir(parents=True, exist_ok=True)
                mirror_final = extra_dest
                counter = 1
                while mirror_final.exists():
                    mirror_final = extra_dest.parent / f"{extra_dest.stem}_{counter}{extra_dest.suffix}"
                    counter += 1
                shutil.copy2(str(final_dest), str(mirror_final))
                engine.store.log_action(
                    batch_id=batch_id,
                    action=ActionType.MIRROR_COPY,
                    source=final_dest,
                    destination=mirror_final,
                    file_size=res.file_size,
                    sha256=sha256,
                    reason=f"Mirrored to extra target folder {extra_root.name}",
                )
                outcomes.append(CollectOutcome(final_dest, mirror_final, "COPIED", f"Mirror -> {extra_root.name}"))
        except Exception as exc:
            outcomes.append(CollectOutcome(res.path, dest, "ERROR", str(exc)))

    return batch_id, outcomes
