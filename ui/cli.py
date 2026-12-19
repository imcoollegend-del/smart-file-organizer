"""Command-line interface for the offline Smart File Organizer."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from core.contracts import ActionType, AppConfig, ReviewDecision
from core.engine import OrganizerEngine
from core.event_bus import EventBus
from modules.organizer.rules import (
    create_named_target_folders,
    load_folder_names_from_file,
    parse_folder_name_list,
)
from modules.search.collector import CollectParams, SearchParams, collect_matches, search_files
from modules.watcher.folder_watcher import FolderWatcher
from storage.config import load_config, save_config
from storage.db import LocalStore


def _attach_console_listener(bus: EventBus) -> None:
    def _on_event(name: str, payload: dict) -> None:
        if name == "file.organized":
            p = payload["plan"]
            print(f"[MOVED]      {p.source.name} -> {p.destination}  ({p.reason})")
        elif name == "file.upgraded":
            p = payload["plan"]
            print(f"[UPGRADED]   {p.source.name} -> {p.destination}  ({p.reason})")
        elif name == "file.version_archived":
            print(f"[ARCHIVED]   {payload['from']} -> {payload['to']}")
        elif name == "file.duplicate":
            p = payload["plan"]
            print(f"[QUARANTINE] {p.source.name} -> {p.destination}  ({p.reason})")
        elif name == "file.planned":
            p = payload["plan"]
            tag = {
                ActionType.QUARANTINE_DUPLICATE: "QUARANTINE",
                ActionType.ORGANIZE_VERSION_UPGRADE: "UPGRADE",
            }.get(p.action, "MOVE")
            print(f"[DRY:{tag}] {p.source.name} -> {p.destination}  ({p.reason})")
        elif name == "file.reverted":
            print(f"[UNDO]       {payload['from']} -> {payload['to']}")

    bus.subscribe("*", _on_event)


def _interactive_prompter(cfg: AppConfig, config_path: Path):
    def _prompt(source: Path, suggested: str, detected_fy: str | None, reason: str) -> str:
        fy_info = f" | Detected FY: {detected_fy}" if detected_fy else ""
        print(f"\nFile: {source.name}{fy_info}")
        print(f"  Suggested folder: '{suggested}' ({reason})")
        answer = input("  Enter folder name (or press Enter to accept): ").strip()
        chosen = answer or suggested
        if answer:
            kw = input(
                f"  Optional: save a keyword rule to auto-route to '{chosen}'? (blank to skip): "
            ).strip()
            if kw:
                cfg.name_keywords[kw] = chosen
                save_config(cfg, config_path)
                print(f"  Saved rule: '{kw}' -> '{chosen}' in {config_path.name}")
        return chosen

    return _prompt


def _fmt_mtime(path_str: str) -> str:
    p = Path(path_str)
    if not p.exists():
        return "missing"
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smart-file-organizer",
        description="Offline modular organizer for ANY folder (Content Classification, Financial Year, Version Upgrades, Quarantine Review).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.json"),
        help="Path to JSON config file (default: config.json)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_org = sub.add_parser("organize", help="Organize files from any folder(s).")
    p_org.add_argument(
        "--source",
        action="append",
        type=Path,
        default=None,
        help="Source folder to organize (repeatable). Overrides config source_folders.",
    )
    p_org.add_argument(
        "--target",
        action="append",
        type=Path,
        default=None,
        help="Target destination folder(s) (repeatable). Overrides config target_folders.",
    )
    p_org.add_argument(
        "--mirror-all-targets",
        action="store_true",
        help="When multiple --target folders are given, mirror copies to EVERY target folder.",
    )
    p_org.add_argument(
        "--smart-route",
        action="store_true",
        help="Route matching documents to specific named extra --target folders; all others use default first target.",
    )
    p_org.add_argument(
        "--create-folders",
        type=str,
        default=None,
        help="Comma-separated folder names to create inside target folder in one go and auto-match via smart_route (e.g. 'Dholka,GST,Audit').",
    )
    p_org.add_argument(
        "--create-folders-file",
        type=Path,
        default=None,
        help="Excel (.xlsx), CSV, or TXT file listing folder names in Column A to create & auto-match.",
    )
    p_org.add_argument(
        "--hierarchy",
        type=str,
        default=None,
        help="Comma-separated folder steps, e.g. 'named_folder,financial_year,document_type,month'.",
    )
    p_org.add_argument(
        "--ask-unmatched",
        action="store_true",
        help="Hold files that don't match existing/listed folders and ask you what to do.",
    )
    p_org.add_argument(
        "--recursive",
        action="store_true",
        help="Scan subfolders inside source folder(s) too.",
    )
    p_org.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview classification, version upgrades, and duplicates without moving files.",
    )
    p_org.add_argument(
        "--interactive",
        action="store_true",
        help="Ask you to confirm/name destination category folders per file.",
    )

    p_watch = sub.add_parser("watch", help="Continuously auto-watch any folder for new files.")
    p_watch.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Folder to watch (defaults to config watch_folder).",
    )
    p_watch.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Destination root folder (defaults to config target_folder).",
    )

    p_rev = sub.add_parser(
        "review",
        help="Review quarantined duplicates and confirm which copy to keep/delete.",
    )
    p_rev.add_argument(
        "--list-only",
        action="store_true",
        help="List pending quarantine items without prompting.",
    )

    p_undo = sub.add_parser("undo", help="Undo the most recent batch (or specify --batch).")
    p_undo.add_argument("--batch", type=str, default=None, help="Specific batch ID to revert.")

    p_idx = sub.add_parser("index", help="Index existing files in target_folder.")
    p_idx.add_argument("--target", type=Path, default=None, help="Override target_folder.")

    p_search = sub.add_parser(
        "search",
        help="Search filename & document content (exact + fuzzy) and optionally snatch/collect into one folder.",
    )
    p_search.add_argument("query", type=str, help="Keyword to search, e.g. 'Dholka'.")
    p_search.add_argument("--source", action="append", type=Path, default=None, help="Folder(s) to search.")
    p_search.add_argument("--recursive", action="store_true", help="Search inside subfolders too.")
    p_search.add_argument("--no-content", action="store_true", help="Search filenames only (faster).")
    p_search.add_argument("--exact-only", action="store_true", help="Disable nearby/fuzzy spelling matches.")
    p_search.add_argument("--threshold", type=float, default=0.78, help="Fuzzy similarity threshold (0.0-1.0).")
    p_search.add_argument("--ext", type=str, default=None, help="Comma-separated extensions, e.g. .pdf,.docx")
    p_search.add_argument("--fy", type=str, default=None, help="Filter by Financial Year, e.g. 'FY 2025-26'.")
    p_search.add_argument(
        "--collect-to",
        action="append",
        type=Path,
        default=None,
        help="Snatch matches into one or more custom target folder(s) (repeatable).",
    )
    p_search.add_argument("--no-keyword-folder", action="store_true", help="Do not create a subfolder named after query.")
    p_search.add_argument("--by-fy", action="store_true", help="Organize collected files by Financial Year.")
    p_search.add_argument("--by-category", action="store_true", help="Include Category subfolder.")
    p_search.add_argument(
        "--date-format",
        choices=["none", "month", "month_day", "day_only"],
        default="month_day",
        help="Date subfolder depth when collecting.",
    )
    p_search.add_argument("--prefix-ts", action="store_true", help="Prefix timestamp onto collected filenames.")
    p_search.add_argument("--copy", action="store_true", help="Copy instead of move when collecting.")
    p_search.add_argument("--dry-run", action="store_true", help="Preview collect destinations without moving/copying.")

    sub.add_parser("gui", help="Launch the offline desktop GUI.")
    p_web = sub.add_parser("web", help="Launch the modern offline HTML Web Dashboard in your browser.")
    p_web.add_argument("--port", type=int, default=8765, help="Localhost port (default: 8765).")
    p_web.add_argument("--no-browser", action="store_true", help="Start server without auto-opening browser.")
    sub.add_parser("categories", help="List configured document categories and keywords.")
    sub.add_parser("status", help="Show index stats, pending reviews, and recent activity.")
    sub.add_parser("config", help="Print the active validated configuration.")
    return parser


def run_cli(argv: list[str] | None = None, base_dir: Path | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = (base_dir or Path.cwd()).resolve()
    config_path = args.config if args.config.is_absolute() else (root / args.config)
    cfg: AppConfig = load_config(config_path)

    target_override = getattr(args, "target", None)
    if target_override:
        if isinstance(target_override, list):
            resolved_targets = [str(p.expanduser().resolve()) for p in target_override]
            cfg.target_folders = resolved_targets
            cfg.target_folder = resolved_targets[0]
        else:
            single = str(target_override.expanduser().resolve())
            cfg.target_folder = single
            cfg.target_folders = [single]
    if getattr(args, "mirror_all_targets", False):
        cfg.target_mode = "mirror_to_all"
    elif getattr(args, "smart_route", False):
        cfg.target_mode = "smart_route"
    create_folders_raw = getattr(args, "create_folders", None)
    create_folders_file = getattr(args, "create_folders_file", None)
    folder_names_to_create: list[str] = []
    if create_folders_raw:
        folder_names_to_create.extend(parse_folder_name_list(create_folders_raw))
    if create_folders_file:
        folder_names_to_create.extend(load_folder_names_from_file(create_folders_file))
    if folder_names_to_create:
        deduped = parse_folder_name_list("\n".join(folder_names_to_create))
        cfg.named_folders = deduped
        cfg.target_mode = "smart_route"
        created = create_named_target_folders(cfg.resolved_target_folder(), deduped)
        print(f"Created/verified {len(created)} named folder(s) in {cfg.resolved_target_folder()}: {', '.join(deduped)}")
    hierarchy_raw = getattr(args, "hierarchy", None)
    if hierarchy_raw:
        cfg.hierarchy_levels = [p.strip().lower() for p in hierarchy_raw.split(",") if p.strip()]
        from storage.config import validate_config

        validate_config(cfg)
    if getattr(args, "ask_unmatched", False):
        cfg.hold_unmatched_for_decision = True
        cfg.target_mode = "smart_route"
    if getattr(args, "recursive", False):
        cfg.recursive_scan = True

    if args.command == "config":
        print(json.dumps(asdict(cfg), indent=2))
        return 0

    if args.command == "search":
        sources = cfg.resolved_source_folders(args.source)
        exts = [e.strip() for e in (args.ext or "").split(",") if e.strip()]
        s_params = SearchParams(
            query=args.query,
            sources=sources,
            recursive=args.recursive,
            search_filename=True,
            search_content=not args.no_content,
            fuzzy=not args.exact_only,
            fuzzy_threshold=args.threshold,
            extensions=exts,
            fy_filter=args.fy,
        )
        matches = search_files(cfg, s_params)
        if not matches:
            print(f"No matches found for '{args.query}'.")
            return 0
        print(f"Found {len(matches)} match(es) for '{args.query}':\n")
        for m in matches:
            print(f"  [{m.match_type:13s} {int(m.score * 100):3d}%] {m.path}")
            print(f"      FY={m.financial_year} | Cat={m.category} | Size={m.file_size} B | {m.snippet}")
        if args.collect_to:
            target_list = [p.expanduser().resolve() for p in args.collect_to]
            c_params = CollectParams(
                query_label=args.query,
                target_folder=target_list[0],
                target_folders=target_list,
                group_by_keyword=not args.no_keyword_folder,
                include_fy=args.by_fy,
                include_category=args.by_category,
                date_folder_format=args.date_format,
                prefix_timestamp=args.prefix_ts,
                copy_only=args.copy,
            )
            batch_id, outcomes = collect_matches(engine, matches, c_params, dry_run=args.dry_run)
            print(f"\n[{'DRY RUN' if args.dry_run else 'COLLECTED'}] Batch {batch_id}:")
            for o in outcomes:
                print(f"  [{o.action}] {o.source.name} -> {o.destination}")
        return 0

    if args.command == "gui":
        from ui.gui import launch_gui

        return launch_gui(base_dir=root, config_path=config_path)

    if args.command == "web":
        from ui.web_server import start_web_server

        return start_web_server(
            base_dir=root,
            config_path=config_path,
            port=args.port,
            open_browser=not args.no_browser,
        )

    if args.command == "categories":
        print("Configured Categories:")
        for cat, rule in cfg.category_rules.items():
            fin = "FY-aware" if rule.get("financial") else "non-FY unless detected"
            kws = ", ".join(rule.get("keywords", [])) or "(by extension)"
            print(f"  - {cat} [{fin}]: {kws}")
        if cfg.name_keywords:
            print("\nCustom Keyword Overrides:")
            for kw, folder in cfg.name_keywords.items():
                print(f"  - '{kw}' -> '{folder}'")
        return 0

    store = LocalStore(cfg.resolved_db_path(root))
    bus = EventBus()
    _attach_console_listener(bus)
    engine = OrganizerEngine(cfg=cfg, store=store, event_bus=bus)

    if args.command == "organize":
        prompter = (
            _interactive_prompter(cfg, config_path)
            if args.interactive and not args.dry_run
            else None
        )
        batch_id, results = engine.scan_and_organize(
            dry_run=args.dry_run,
            sources=args.source,
            category_prompter=prompter,
        )
        moved = sum(1 for r in results if r.action == ActionType.ORGANIZE)
        upgraded = sum(1 for r in results if r.action == ActionType.ORGANIZE_VERSION_UPGRADE)
        dups = sum(1 for r in results if r.action == ActionType.QUARANTINE_DUPLICATE)
        unmatched = [r for r in results if r.action == ActionType.SKIP_UNMATCHED]
        skipped = sum(
            1
            for r in results
            if r.action in {ActionType.SKIP_TEMP, ActionType.SKIP_MISSING, ActionType.SKIP_SAME_PATH}
        )
        errors = sum(1 for r in results if r.action == ActionType.ERROR)
        mode = "DRY RUN" if args.dry_run else "DONE"
        print(
            f"\n[{mode}] Batch {batch_id}: organized={moved}, upgraded={upgraded}, quarantined={dups}, unmatched={len(unmatched)}, skipped={skipped}, errors={errors}"
        )
        if dups and not args.dry_run:
            print("  -> Run 'python main.py review' to confirm & clean up quarantined duplicates.")
        if unmatched and not args.dry_run:
            print(f"\n{len(unmatched)} file(s) did not match any existing or listed folder:")
            for u in unmatched:
                print(f"  - {u.source.name}")
            print("Choose: [1] Single folder name  [2] Upload Excel/CSV/TXT list & re-match  [3] Place openly in target root  [4] Leave untouched")
            choice = input("Select (1/2/3/4): ").strip()
            unmatched_paths = [u.source for u in unmatched]
            if choice == "1":
                fname = input("Enter folder name: ").strip()
                if fname:
                    engine.route_files_to_folder(unmatched_paths, fname)
            elif choice == "2":
                fpath = input("Path to Excel/CSV/TXT file: ").strip().strip('"')
                if fpath:
                    loaded = load_folder_names_from_file(Path(fpath))
                    create_named_target_folders(cfg.resolved_target_folder(), loaded)
                    cfg.named_folders = parse_folder_name_list("\n".join(cfg.named_folders + loaded))
                    for sp in unmatched_paths:
                        engine.process_file(sp, dry_run=False)
            elif choice == "3":
                engine.place_files_openly_in_target(unmatched_paths)
        return 1 if errors else 0

    if args.command == "watch":
        if args.source is not None:
            cfg.watch_folder = str(args.source.expanduser().resolve())
        watcher = FolderWatcher(cfg, on_file_ready=engine.process_file)
        print(f"Watching: {cfg.resolved_watch_folder()}")
        print(f"Target:   {cfg.resolved_target_folder()} (layout={cfg.folder_layout}, FY month={cfg.fy_start_month})")
        print("Press Ctrl+C to stop.\n")
        try:
            watcher.watch_forever()
        except KeyboardInterrupt:
            watcher.stop()
            print("\nStopped watcher cleanly.")
        return 0

    if args.command == "review":
        pending = store.get_pending_reviews()
        if not pending:
            print("No quarantined duplicates waiting for review.")
            return 0
        print(f"Pending Quarantine Reviews ({len(pending)}):\n")
        for item in pending:
            print(f"  [#{item.review_id}] Quarantined: {item.quarantined_path}")
            print(f"        Original:    {item.existing_original_path}")
            print(f"        Category:    {item.category} | FY: {item.financial_year or 'N/A'} | Size: {item.file_size} bytes")
            print(f"        Timestamps:  quarantined={_fmt_mtime(item.quarantined_path)} | original={_fmt_mtime(item.existing_original_path)}")
            print(f"        SHA-256:     {item.sha256[:16]}...")
            if args.list_only:
                print()
                continue
            print("        Action: [1] Keep original & DELETE duplicate  [2] Make duplicate the ORIGINAL (delete old)  [3] Keep BOTH  [s] Skip for now")
            choice = input("        Select (1/2/3/s): ").strip().lower()
            if choice == "1":
                _, msg = engine.apply_review_decision(item.review_id, ReviewDecision.KEEP_ORIGINAL_DELETE_DUP)
                print(f"        -> {msg}\n")
            elif choice == "2":
                _, msg = engine.apply_review_decision(item.review_id, ReviewDecision.PROMOTE_DUP_AS_ORIGINAL)
                print(f"        -> {msg}\n")
            elif choice == "3":
                _, msg = engine.apply_review_decision(item.review_id, ReviewDecision.KEEP_BOTH)
                print(f"        -> {msg}\n")
            else:
                print("        -> Skipped (kept safely in quarantine).\n")
        return 0

    if args.command == "undo":
        if args.batch:
            reverted, errors = engine.undo_batch(args.batch)
            batch_id = args.batch
        else:
            batch_id, reverted, errors = engine.undo_last_batch()
        if not batch_id:
            print("No reversible batches found.")
            return 0
        print(f"\n[UNDO] Batch {batch_id}: reverted={reverted}, warnings/errors={len(errors)}")
        for err in errors:
            print(f"  - {err}")
        return 1 if errors else 0

    if args.command == "index":
        count = engine.rebuild_index()
        print(f"Indexed {count} existing file(s) from {cfg.resolved_target_folder()}.")
        return 0

    if args.command == "status":
        stats = store.get_stats()
        print("Status:")
        for k, v in stats.items():
            print(f"  {k}: {v}")
        recent = store.get_recent_actions(limit=10)
        if recent:
            print("\nRecent actions:")
            for r in recent:
                flag = " [REVERTED]" if r.reverted else ""
                print(f"  {r.timestamp} | {r.action.value} | {Path(r.source).name} -> {r.destination}{flag}")
        return 0

    parser.print_help()
    return 1
