"""JSON configuration loader, validator, and saver."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from core.contracts import AppConfig, DuplicatePolicy, default_category_rules


def default_config() -> AppConfig:
    downloads = Path.home() / "Downloads"
    target = downloads / "Organized"
    return AppConfig(
        watch_folder=str(downloads),
        target_folder=str(target),
        source_folders=[str(downloads)],
        target_folders=[str(target)],
        target_mode="smart_route",
        duplicates_folder="_Quarantine",
        versions_archive_folder="_Versions_Archive",
        db_path="data/organizer.db",
        log_path="data/organizer.log",
        fy_start_month=4,
        folder_layout="fy_category_date",
        date_folder_format="month_day",
        date_source="modified",
        prefix_timestamp_on_name=False,
        detect_content_categories=True,
        detect_version_upgrades=True,
        archive_old_versions=True,
        hold_original_until_review=True,
        duplicate_policy=DuplicatePolicy.QUARANTINE.value,
        default_category="General",
        category_rules=default_category_rules(),
        debounce_seconds=2.0,
        poll_interval_seconds=3.0,
        recursive_scan=False,
    )


def validate_config(cfg: AppConfig) -> AppConfig:
    if not 1 <= cfg.fy_start_month <= 12:
        raise ValueError(f"fy_start_month must be 1..12, got {cfg.fy_start_month}")
    if cfg.target_mode not in {"primary_only", "mirror_to_all", "smart_route"}:
        raise ValueError("target_mode must be 'primary_only', 'mirror_to_all', or 'smart_route'")
    valid_levels = {
        "none",
        "named_folder",
        "financial_year",
        "calendar_year",
        "month",
        "date",
        "document_type",
        "extension",
    }
    for lvl in cfg.hierarchy_levels:
        if lvl not in valid_levels:
            raise ValueError(f"Invalid hierarchy level '{lvl}'. Must be one of {sorted(valid_levels)}")
    if cfg.folder_layout not in {"fy_category_date", "category_fy_date", "fy_date"}:
        raise ValueError(
            "folder_layout must be one of: fy_category_date, category_fy_date, fy_date"
        )
    if cfg.date_folder_format not in {"month", "month_day", "day_only"}:
        raise ValueError(
            "date_folder_format must be one of: month, month_day, day_only"
        )
    if cfg.date_source not in {"modified", "created"}:
        raise ValueError("date_source must be 'modified' or 'created'")
    valid_policies = {p.value for p in DuplicatePolicy}
    if cfg.duplicate_policy not in valid_policies:
        raise ValueError(f"duplicate_policy must be one of {sorted(valid_policies)}")
    if cfg.debounce_seconds < 0:
        raise ValueError("debounce_seconds cannot be negative")
    if cfg.poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be > 0")
    cfg.ignore_extensions = [
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in cfg.ignore_extensions
    ]
    cfg.ignore_filenames = [name.lower() for name in cfg.ignore_filenames]
    return cfg


def save_config(cfg: AppConfig, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, indent=2)


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        cfg = default_config()
        save_config(cfg, path)
        return validate_config(cfg)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    defaults = asdict(default_config())
    merged = {**defaults, **raw}
    cfg = AppConfig(**merged)
    return validate_config(cfg)
