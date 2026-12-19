"""Lightweight offline local HTTP API + static HTML server for Smart File Organizer.

Runs strictly on 127.0.0.1 (loopback only, zero external network access) using
Python's built-in http.server module. Connects directly to OrganizerEngine,
LocalStore, Search/Collect, Excel folder import, and FolderWatcher.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import webbrowser
from dataclasses import asdict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.contracts import ActionType, AppConfig, MovePlan, ReviewDecision
from core.engine import OrganizerEngine
from core.event_bus import EventBus
from modules.organizer.rules import (
    create_named_target_folders,
    load_folder_names_from_file,
    parse_folder_name_list,
    preview_hierarchy_example,
)
from modules.search.collector import (
    CollectParams,
    SearchParams,
    SearchResult,
    collect_matches,
    search_files,
)
from modules.watcher.folder_watcher import FolderWatcher
from storage.config import load_config, save_config, validate_config
from storage.db import LocalStore

def _resolve_web_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "ui" / "web"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "web"


WEB_DIR = _resolve_web_dir()


def _plan_to_dict(p: MovePlan) -> dict[str, Any]:
    return {
        "source": str(p.source),
        "filename": p.source.name,
        "destination": str(p.destination),
        "action": p.action.value,
        "reason": p.reason,
        "category": p.category or "",
        "financial_year": p.financial_year or "",
        "file_size": p.file_size,
    }


def _search_to_dict(idx: int, r: SearchResult) -> dict[str, Any]:
    return {
        "idx": idx,
        "path": str(r.path),
        "filename": r.path.name,
        "match_type": r.match_type,
        "score": r.score,
        "snippet": r.snippet,
        "category": r.category,
        "financial_year": r.financial_year,
        "file_size": r.file_size,
        "modified_at": r.modified_at.strftime("%Y-%m-%d %H:%M"),
    }


class AppState:
    def __init__(self, base_dir: Path, config_path: Path) -> None:
        self.base_dir = base_dir.resolve()
        self.config_path = config_path.resolve()
        self.lock = threading.RLock()
        self.cfg: AppConfig = load_config(self.config_path)
        self.store = LocalStore(self.cfg.resolved_db_path(self.base_dir))
        self.bus = EventBus()
        self.engine = OrganizerEngine(cfg=self.cfg, store=self.store, event_bus=self.bus)
        self.watcher: FolderWatcher | None = None
        self.watch_thread: threading.Thread | None = None
        self.last_search_results: list[SearchResult] = []
        self.unmatched_plans: list[MovePlan] = []
        self.recent_watcher_events: list[dict[str, Any]] = []

        self.bus.subscribe("*", self._on_event)

    def _on_event(self, event_name: str, payload: dict) -> None:
        if event_name in {"file.organized", "file.upgraded", "file.duplicate"}:
            with self.lock:
                self.recent_watcher_events.insert(0, _plan_to_dict(payload["plan"]))
                del self.recent_watcher_events[50:]

    def rebuild_engine(self) -> None:
        validate_config(self.cfg)
        self.engine = OrganizerEngine(cfg=self.cfg, store=self.store, event_bus=self.bus)
        save_config(self.cfg, self.config_path)


def _pick_folder_dialog(title: str = "Select Folder") -> str | None:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            chosen = filedialog.askdirectory(title=title)
            return chosen or None
        finally:
            root.destroy()
    except Exception:
        return None


def _make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep console clean

        def _send_json(self, data: Any, status: int = 200) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length == 0:
                return {}
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8"))

        def _serve_index(self) -> None:
            index_file = WEB_DIR / "index.html"
            if not index_file.exists():
                self._send_json({"error": "index.html not found"}, status=404)
                return
            raw = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path in {"/", "/index.html"}:
                    self._serve_index()
                    return
                if path == "/api/state":
                    with state.lock:
                        stats = state.store.get_stats()
                        recent = [
                            {
                                "timestamp": r.timestamp,
                                "action": r.action.value,
                                "source": r.source,
                                "destination": r.destination,
                                "reverted": r.reverted,
                            }
                            for r in state.store.get_recent_actions(limit=40)
                        ]
                        target_root = state.cfg.resolved_target_folder()
                        preview = (
                            preview_hierarchy_example(target_root, state.cfg.hierarchy_levels)
                            if state.cfg.hierarchy_levels
                            else str(target_root / "FY 2026-27" / "Tax & GST" / "2026-12 (Dec)" / "2026-12-19" / "invoice.pdf")
                        )
                        existing_folders = [
                            p.name for p in state.engine._discover_existing_target_folders()
                        ]
                        self._send_json(
                            {
                                "config": asdict(state.cfg),
                                "stats": stats,
                                "recent_actions": recent,
                                "watcher_active": state.watcher is not None,
                                "watcher_events": list(state.recent_watcher_events[:25]),
                                "hierarchy_preview": preview,
                                "existing_target_folders": existing_folders,
                                "saved_named_folders": list(state.cfg.named_folders),
                                "unmatched_count": len(state.unmatched_plans),
                            }
                        )
                    return
                if path == "/api/reviews":
                    with state.lock:
                        items = []
                        for item in state.store.get_pending_reviews():
                            qp = Path(item.quarantined_path)
                            op = Path(item.existing_original_path)
                            items.append(
                                {
                                    "review_id": item.review_id,
                                    "quarantined_path": item.quarantined_path,
                                    "existing_original_path": item.existing_original_path,
                                    "category": item.category,
                                    "financial_year": item.financial_year or "-",
                                    "file_size": item.file_size,
                                    "sha256": item.sha256[:16],
                                    "q_mtime": datetime.fromtimestamp(qp.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if qp.exists() else "missing",
                                    "o_mtime": datetime.fromtimestamp(op.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if op.exists() else "missing",
                                }
                            )
                        self._send_json({"reviews": items})
                    return
                if path == "/api/unmatched":
                    with state.lock:
                        self._send_json(
                            {"unmatched": [_plan_to_dict(p) for p in state.unmatched_plans]}
                        )
                    return
                self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()

                if path == "/api/pick-folder":
                    chosen = _pick_folder_dialog(body.get("title", "Select Folder"))
                    self._send_json({"path": chosen})
                    return

                if path == "/api/open-file":
                    target_str = body.get("path", "")
                    p = Path(target_str)
                    if not p.exists():
                        self._send_json({"error": f"Path not found: {p}"}, status=404)
                        return
                    if hasattr(os, "startfile"):
                        os.startfile(str(p))  # type: ignore[attr-defined]
                    self._send_json({"ok": True})
                    return

                if path == "/api/config":
                    with state.lock:
                        allowed = set(asdict(state.cfg).keys())
                        for k, v in body.items():
                            if k in allowed:
                                setattr(state.cfg, k, v)
                        if state.cfg.target_folders:
                            state.cfg.target_folder = state.cfg.target_folders[0]
                        if state.cfg.source_folders:
                            state.cfg.watch_folder = state.cfg.source_folders[0]
                        state.rebuild_engine()
                        target_root = state.cfg.resolved_target_folder()
                        preview = (
                            preview_hierarchy_example(target_root, state.cfg.hierarchy_levels)
                            if state.cfg.hierarchy_levels
                            else str(target_root / "FY 2026-27" / "Tax & GST" / "2026-12 (Dec)" / "2026-12-19" / "invoice.pdf")
                        )
                        existing = [p.name for p in state.engine._discover_existing_target_folders()]
                    self._send_json(
                        {
                            "ok": True,
                            "config": asdict(state.cfg),
                            "hierarchy_preview": preview,
                            "existing_target_folders": existing,
                        }
                    )
                    return

                if path == "/api/create-folders":
                    raw_text = body.get("names_text", "")
                    file_b64 = body.get("file_b64")
                    file_name = body.get("file_name", "folders.txt")
                    names: list[str] = []
                    if raw_text:
                        names.extend(parse_folder_name_list(raw_text))
                    if file_b64:
                        suffix = Path(file_name).suffix or ".txt"
                        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                            tmp.write(base64.b64decode(file_b64))
                            tmp_path = Path(tmp.name)
                        try:
                            names.extend(load_folder_names_from_file(tmp_path))
                        finally:
                            tmp_path.unlink(missing_ok=True)
                    deduped = parse_folder_name_list("\n".join(names))
                    if not deduped:
                        self._send_json({"error": "No valid folder names found."}, status=400)
                        return
                    with state.lock:
                        target_root = state.cfg.resolved_target_folder()
                        created = create_named_target_folders(target_root, deduped)
                        merged = parse_folder_name_list("\n".join(state.cfg.named_folders + deduped))
                        state.cfg.named_folders = merged
                        state.cfg.target_mode = "smart_route"
                        state.rebuild_engine()
                    self._send_json(
                        {
                            "ok": True,
                            "created": [str(p) for p in created],
                            "named_folders": deduped,
                            "all_saved_folders": state.cfg.named_folders,
                        }
                    )
                    return

                if path == "/api/organize":
                    dry_run = bool(body.get("dry_run", True))
                    with state.lock:
                        sources = [Path(s) for s in state.cfg.source_folders] if state.cfg.source_folders else [state.cfg.resolved_watch_folder()]
                        batch_id, results = state.engine.scan_and_organize(dry_run=dry_run, sources=sources)
                        if not dry_run:
                            state.unmatched_plans = [r for r in results if r.action == ActionType.SKIP_UNMATCHED]
                        summary = {
                            "organized": sum(1 for r in results if r.action == ActionType.ORGANIZE),
                            "upgraded": sum(1 for r in results if r.action == ActionType.ORGANIZE_VERSION_UPGRADE),
                            "quarantined": sum(1 for r in results if r.action == ActionType.QUARANTINE_DUPLICATE),
                            "unmatched": sum(1 for r in results if r.action == ActionType.SKIP_UNMATCHED),
                            "skipped": sum(
                                1 for r in results
                                if r.action in {ActionType.SKIP_TEMP, ActionType.SKIP_MISSING, ActionType.SKIP_SAME_PATH}
                            ),
                            "errors": sum(1 for r in results if r.action == ActionType.ERROR),
                        }
                    self._send_json(
                        {
                            "batch_id": batch_id,
                            "dry_run": dry_run,
                            "summary": summary,
                            "results": [_plan_to_dict(r) for r in results],
                        }
                    )
                    return

                if path == "/api/unmatched/resolve":
                    action = body.get("action", "")
                    selected_sources = set(body.get("sources") or [])
                    with state.lock:
                        chosen_plans = (
                            [p for p in state.unmatched_plans if str(p.source) in selected_sources]
                            if selected_sources
                            else list(state.unmatched_plans)
                        )
                        chosen_paths = [p.source for p in chosen_plans]
                        moved = 0
                        if action == "single_folder":
                            folder_name = body.get("folder_name", "").strip()
                            if not folder_name:
                                self._send_json({"error": "Enter a folder name."}, status=400)
                                return
                            _, outcomes = state.engine.route_files_to_folder(chosen_paths, folder_name)
                            moved = len(outcomes)
                            handled = set(chosen_paths)
                        elif action == "openly":
                            _, outcomes = state.engine.place_files_openly_in_target(chosen_paths)
                            moved = len(outcomes)
                            handled = set(chosen_paths)
                        elif action == "standard_rules":
                            prev = state.cfg.hold_unmatched_for_decision
                            state.cfg.hold_unmatched_for_decision = False
                            try:
                                for sp in chosen_paths:
                                    res = state.engine.process_file(sp, dry_run=False)
                                    if res.action in {ActionType.ORGANIZE, ActionType.ORGANIZE_VERSION_UPGRADE}:
                                        moved += 1
                            finally:
                                state.cfg.hold_unmatched_for_decision = prev
                            handled = set(chosen_paths)
                        elif action == "rematch":
                            handled = set()
                            for sp in chosen_paths:
                                res = state.engine.process_file(sp, dry_run=False)
                                if res.action in {ActionType.ORGANIZE, ActionType.ORGANIZE_VERSION_UPGRADE}:
                                    handled.add(sp)
                                    moved += 1
                        else:
                            self._send_json({"error": "Unknown action."}, status=400)
                            return

                        state.unmatched_plans = [
                            p for p in state.unmatched_plans if p.source not in handled and p.source.exists()
                        ]
                    self._send_json({"ok": True, "moved": moved, "remaining": len(state.unmatched_plans)})
                    return

                if path == "/api/search":
                    query = str(body.get("query", "")).strip()
                    if not query:
                        self._send_json({"error": "Enter a keyword to search."}, status=400)
                        return
                    with state.lock:
                        raw_sources = body.get("sources") or state.cfg.source_folders or [state.cfg.watch_folder]
                        exts = [e.strip() for e in str(body.get("extensions", "")).split(",") if e.strip()]
                        date_from = datetime.strptime(body["date_from"], "%Y-%m-%d") if body.get("date_from") else None
                        date_to = (
                            datetime.strptime(body["date_to"], "%Y-%m-%d").replace(hour=23, minute=59, second=59)
                            if body.get("date_to")
                            else None
                        )
                        params = SearchParams(
                            query=query,
                            sources=[Path(s) for s in raw_sources],
                            recursive=bool(body.get("recursive", True)),
                            search_filename=bool(body.get("search_filename", True)),
                            search_content=bool(body.get("search_content", True)),
                            fuzzy=bool(body.get("fuzzy", True)),
                            extensions=exts,
                            date_from=date_from,
                            date_to=date_to,
                            fy_filter=body.get("fy_filter") or None,
                        )
                        matches = search_files(state.cfg, params)
                        state.last_search_results = matches
                    self._send_json({"matches": [_search_to_dict(i, m) for i, m in enumerate(matches)]})
                    return

                if path == "/api/collect":
                    indices = body.get("indices") or []
                    raw_targets = str(body.get("targets", "")).strip()
                    targets = [Path(t.strip()) for t in raw_targets.split(",") if t.strip()]
                    if not targets:
                        self._send_json({"error": "Enter at least one destination folder."}, status=400)
                        return
                    with state.lock:
                        chosen = (
                            [state.last_search_results[int(i)] for i in indices if 0 <= int(i) < len(state.last_search_results)]
                            if indices
                            else list(state.last_search_results)
                        )
                        if not chosen:
                            self._send_json({"error": "No search results selected."}, status=400)
                            return
                        c_params = CollectParams(
                            query_label=str(body.get("query_label", "Search_Results")).strip() or "Search_Results",
                            target_folder=targets[0],
                            target_folders=targets,
                            group_by_keyword=bool(body.get("group_by_keyword", True)),
                            include_fy=bool(body.get("include_fy", True)),
                            include_category=bool(body.get("include_category", False)),
                            date_folder_format=str(body.get("date_folder_format", "month_day")),
                            prefix_timestamp=bool(body.get("prefix_timestamp", False)),
                            copy_only=bool(body.get("copy_only", False)),
                            skip_duplicates=bool(body.get("skip_duplicates", True)),
                        )
                        batch_id, outcomes = collect_matches(
                            state.engine, chosen, c_params, dry_run=bool(body.get("dry_run", True))
                        )
                    self._send_json(
                        {
                            "batch_id": batch_id,
                            "outcomes": [
                                {"action": o.action, "source": o.source.name, "destination": str(o.destination), "reason": o.reason}
                                for o in outcomes
                            ],
                        }
                    )
                    return

                if path == "/api/review/decide":
                    rid = int(body["review_id"])
                    decision = ReviewDecision(body["decision"])
                    with state.lock:
                        _, msg = state.engine.apply_review_decision(rid, decision)
                    self._send_json({"ok": True, "message": msg})
                    return

                if path == "/api/watch/toggle":
                    with state.lock:
                        if state.watcher is not None:
                            state.watcher.stop()
                            state.watcher = None
                            self._send_json({"watcher_active": False})
                            return
                        state.watcher = FolderWatcher(state.cfg, on_file_ready=state.engine.process_file)
                        w = state.watcher
                        state.watch_thread = threading.Thread(target=w.watch_forever, daemon=True)
                        state.watch_thread.start()
                        self._send_json({"watcher_active": True})
                    return

                if path == "/api/undo":
                    with state.lock:
                        batch_id, reverted, errors = state.engine.undo_last_batch()
                    self._send_json({"batch_id": batch_id, "reverted": reverted, "errors": errors})
                    return

                if path == "/api/index":
                    with state.lock:
                        count = state.engine.rebuild_index()
                    self._send_json({"indexed": count})
                    return

                self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return Handler


def start_web_server(
    base_dir: Path | None = None,
    config_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    bdir = (base_dir or Path.cwd()).resolve()
    cpath = config_path or (bdir / "config.json")
    state = AppState(bdir, cpath)
    handler = _make_handler(state)

    # Pick an open fallback port if 8765 is already busy
    chosen_port = port
    server: ThreadingHTTPServer | None = None
    for candidate in range(port, port + 20):
        try:
            server = ThreadingHTTPServer((host, candidate), handler)
            chosen_port = candidate
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError(f"Could not bind local server on ports {port}-{port + 19}")

    url = f"http://{host}:{chosen_port}"
    print(f"Smart File Organizer Web UI running offline at: {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down cleanly.")
    finally:
        if state.watcher is not None:
            state.watcher.stop()
        server.server_close()
    return 0
