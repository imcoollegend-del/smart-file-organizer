"""Desktop GUI for the offline Smart File Organizer (Tkinter / ttk).

Runs completely offline using Python standard library only. Heavy file I/O
(scanning, hashing, organizing, auto-watching) runs on background threads so
the UI stays responsive at all times.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any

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
    CollectOutcome,
    CollectParams,
    SearchParams,
    SearchResult,
    collect_matches,
    search_files,
)
from modules.watcher.folder_watcher import FolderWatcher
from storage.config import load_config, save_config, validate_config
from storage.db import LocalStore

# Clean modern palette
BG = "#F5F7FA"
SURFACE = "#FFFFFF"
PRIMARY = "#2563EB"
PRIMARY_DARK = "#1D4ED8"
SUCCESS = "#15803D"
WARNING = "#B45309"
DANGER = "#B91C1C"
TEXT = "#0F172A"
MUTED = "#64748B"
BORDER = "#E2E8F0"


def _fmt_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _fmt_mtime(path_str: str) -> str:
    p = Path(path_str)
    if not p.exists():
        return "missing"
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")


def _open_path(path_str: str) -> None:
    p = Path(path_str)
    if not p.exists():
        messagebox.showwarning("Not Found", f"Path does not exist:\n{p}")
        return
    try:
        os.startfile(str(p))  # type: ignore[attr-defined]
    except Exception as exc:
        messagebox.showerror("Open Failed", str(exc))


class OrganizerGUI(tk.Tk):
    def __init__(self, base_dir: Path | None = None, config_path: Path | None = None) -> None:
        super().__init__()
        self.base_dir = (base_dir or Path.cwd()).resolve()
        self.config_path = config_path or (self.base_dir / "config.json")
        self.cfg: AppConfig = load_config(self.config_path)
        self.store = LocalStore(self.cfg.resolved_db_path(self.base_dir))
        self.bus = EventBus()
        self.engine = OrganizerEngine(cfg=self.cfg, store=self.store, event_bus=self.bus)

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._busy = False
        self._watcher: FolderWatcher | None = None
        self._watch_thread: threading.Thread | None = None
        self._search_results: list[SearchResult] = []

        self.title("Smart File Organizer — Offline")
        self.geometry("1120x740")
        self.minsize(920, 620)
        self.configure(bg=BG)

        self._setup_styles()
        self._subscribe_events()
        self._build_header()
        self._build_notebook()
        self._build_statusbar()

        self._load_sources_into_ui()
        self._load_targets_into_ui()
        self._refresh_reviews()
        self._refresh_rules_ui()
        self._refresh_status_tab()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._drain_ui_queue)

    # ------------------------------------------------------------------ Styling
    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        style.configure(".", font=("Segoe UI", 9), background=BG, foreground=TEXT)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE, relief="solid", borderwidth=1)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED)
        style.configure("Title.TLabel", background=SURFACE, foreground=TEXT, font=("Segoe UI", 14, "bold"))
        style.configure("SubTitle.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("StatNum.TLabel", background=SURFACE, foreground=PRIMARY, font=("Segoe UI", 18, "bold"))
        style.configure("StatLbl.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 8))

        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 7), font=("Segoe UI", 9, "bold"))
        style.map("TNotebook.Tab", background=[("selected", SURFACE)], foreground=[("selected", PRIMARY)])

        style.configure("Primary.TButton", background=PRIMARY, foreground="#FFFFFF", padding=(12, 6), font=("Segoe UI", 9, "bold"))
        style.map("Primary.TButton", background=[("active", PRIMARY_DARK), ("disabled", "#94A3B8")])

        style.configure("Danger.TButton", background=DANGER, foreground="#FFFFFF", padding=(10, 6), font=("Segoe UI", 9, "bold"))
        style.map("Danger.TButton", background=[("active", "#991B1B"), ("disabled", "#FCA5A5")])

        style.configure("Success.TButton", background=SUCCESS, foreground="#FFFFFF", padding=(10, 6), font=("Segoe UI", 9, "bold"))
        style.map("Success.TButton", background=[("active", "#166534"), ("disabled", "#86EFAC")])

        style.configure("Treeview", rowheight=26, font=("Segoe UI", 9), background=SURFACE, fieldbackground=SURFACE)
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"), background="#EEF2F6", foreground=TEXT)

    def _subscribe_events(self) -> None:
        def _forward(event_name: str, payload: dict) -> None:
            self._ui_queue.put(("engine_event", (event_name, payload)))

        self.bus.subscribe("*", _forward)

    # ------------------------------------------------------------------- Layout
    def _build_header(self) -> None:
        header = tk.Frame(self, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        header.pack(fill="x", padx=0, pady=0)

        left = tk.Frame(header, bg=SURFACE)
        left.pack(side="left", padx=18, pady=12)
        ttk.Label(left, text="Smart File Organizer", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            left,
            text="100% Offline  •  Any Folder  •  Content & Financial Year Detection  •  Version Archive  •  Quarantine Review",
            style="SubTitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        right = tk.Frame(header, bg=SURFACE)
        right.pack(side="right", padx=18, pady=12)
        self.watch_badge = tk.Label(
            right,
            text="● Watcher: Stopped",
            bg="#F1F5F9",
            fg=MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.watch_badge.pack(side="right")

    def _build_notebook(self) -> None:
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(10, 6))

        self.tab_organize = ttk.Frame(self.notebook, padding=10)
        self.tab_search = ttk.Frame(self.notebook, padding=10)
        self.tab_review = ttk.Frame(self.notebook, padding=10)
        self.tab_rules = ttk.Frame(self.notebook, padding=10)
        self.tab_status = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_organize, text="  Organize & Preview  ")
        self.notebook.add(self.tab_search, text="  Search & Collect  ")
        self.notebook.add(self.tab_review, text="  Quarantine Review (0)  ")
        self.notebook.add(self.tab_rules, text="  Categories & Settings  ")
        self.notebook.add(self.tab_status, text="  Activity & Stats  ")

        self._build_organize_tab()
        self._build_search_tab()
        self._build_review_tab()
        self._build_rules_tab()
        self._build_status_tab()

    def _build_statusbar(self) -> None:
        bar = tk.Frame(self, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        bar.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar(value="Ready. Select source folder(s) and click Preview (Dry Run) to start.")
        ttk.Label(bar, textvariable=self.status_var, style="Card.TLabel").pack(side="left", padx=12, pady=6)
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=160)
        self.progress.pack(side="right", padx=12, pady=6)

    # ------------------------------------------------------------- Organize Tab
    def _build_organize_tab(self) -> None:
        top = ttk.Frame(self.tab_organize)
        top.pack(fill="x", pady=(0, 8))

        # Source folders panel
        src_frame = ttk.LabelFrame(top, text="Source Folders (Any Directory — Scattered Files)", padding=8)
        src_frame.pack(side="left", fill="both", expand=True, padx=(0, 8))

        self.sources_listbox = tk.Listbox(src_frame, height=4, selectmode="extended", relief="solid", borderwidth=1)
        self.sources_listbox.pack(side="left", fill="both", expand=True)

        src_btns = ttk.Frame(src_frame)
        src_btns.pack(side="right", fill="y", padx=(8, 0))
        ttk.Button(src_btns, text="+ Add Folder", command=self._add_source_folder).pack(fill="x", pady=2)
        ttk.Button(src_btns, text="Remove", command=self._remove_source_folder).pack(fill="x", pady=2)
        ttk.Button(src_btns, text="Clear", command=self._clear_source_folders).pack(fill="x", pady=2)

        # Target & Options panel (supports single OR multiple target folders / named list)
        opt_frame = ttk.LabelFrame(top, text="Target Folders (Single Path, Multiple Paths, or Named List)", padding=8)
        opt_frame.pack(side="right", fill="both", expand=True)

        target_list_row = ttk.Frame(opt_frame)
        target_list_row.pack(fill="both", expand=True, pady=(0, 6))
        self.targets_listbox = tk.Listbox(target_list_row, height=3, selectmode="extended", relief="solid", borderwidth=1)
        self.targets_listbox.pack(side="left", fill="both", expand=True)

        tgt_btns = ttk.Frame(target_list_row)
        tgt_btns.pack(side="right", fill="y", padx=(6, 0))
        ttk.Button(tgt_btns, text="+ Browse", command=self._add_target_folder).pack(fill="x", pady=1)
        ttk.Button(tgt_btns, text="Create List...", command=self._open_bulk_folder_creator).pack(fill="x", pady=1)
        ttk.Button(tgt_btns, text="Remove", command=self._remove_target_folder).pack(fill="x", pady=1)
        ttk.Button(tgt_btns, text="Clear", command=self._clear_target_folders).pack(fill="x", pady=1)

        layout_row = ttk.Frame(opt_frame)
        layout_row.pack(fill="x", pady=(0, 4))
        ttk.Label(layout_row, text="Layout:").pack(side="left")
        self.layout_var = tk.StringVar(value=self.cfg.folder_layout)
        layout_combo = ttk.Combobox(
            layout_row,
            textvariable=self.layout_var,
            state="readonly",
            values=["fy_category_date", "category_fy_date", "fy_date"],
            width=18,
        )
        layout_combo.pack(side="left", padx=(4, 10))
        ttk.Label(layout_row, text="Target Mode:").pack(side="left")
        self.target_mode_var = tk.StringVar(value=self.cfg.target_mode)
        ttk.Combobox(
            layout_row,
            textvariable=self.target_mode_var,
            state="readonly",
            values=["primary_only", "smart_route", "mirror_to_all"],
            width=14,
        ).pack(side="left", padx=4)

        self.recursive_var = tk.BooleanVar(value=self.cfg.recursive_scan)
        ttk.Checkbutton(opt_frame, text="Include subfolders (Recursive scan)", variable=self.recursive_var).pack(anchor="w")

        self.classify_var = tk.BooleanVar(value=self.cfg.detect_content_categories)
        ttk.Checkbutton(opt_frame, text="Read document content & classify FY relevance", variable=self.classify_var).pack(anchor="w")

        self.versions_var = tk.BooleanVar(value=self.cfg.detect_version_upgrades)
        ttk.Checkbutton(opt_frame, text="Detect version upgrades & archive older files", variable=self.versions_var).pack(anchor="w")

        self.prefer_existing_var = tk.BooleanVar(value=self.cfg.prefer_existing_target_folders)
        ttk.Checkbutton(
            opt_frame,
            text="Prefer already-existing folders in Target (nearby match first)",
            variable=self.prefer_existing_var,
        ).pack(anchor="w")

        self.hold_unmatched_var = tk.BooleanVar(value=self.cfg.hold_unmatched_for_decision)
        ttk.Checkbutton(
            opt_frame,
            text="Hold unmatched files & ask me where to put them",
            variable=self.hold_unmatched_var,
        ).pack(anchor="w")

        # Multi-Step Folder Hierarchy Builder (configure Step 1 -> Step 2 -> Step 3 -> Step 4 in one go)
        hier_frame = ttk.LabelFrame(
            self.tab_organize,
            text="Folder Structure Steps (Configure in One Go — Saves Automatically)",
            padding=8,
        )
        hier_frame.pack(fill="x", pady=(0, 8))

        self._hier_label_to_token = {
            "(Use Layout Preset)": "",
            "Name (from list)": "named_folder",
            "Financial Year (FY 2026-27)": "financial_year",
            "Document Type (Category)": "document_type",
            "Calendar Year (2026)": "calendar_year",
            "Month (2026-12 Dec)": "month",
            "Date (2026-12-19)": "date",
            "File Extension (PDF/XLSX)": "extension",
            "None (skip)": "none",
        }
        self._hier_token_to_label = {v: k for k, v in self._hier_label_to_token.items()}
        hier_labels = list(self._hier_label_to_token.keys())

        existing_levels = list(self.cfg.hierarchy_levels) + ["none"] * 4
        defaults = [
            self._hier_token_to_label.get(existing_levels[i], "None (skip)")
            if self.cfg.hierarchy_levels
            else "(Use Layout Preset)"
            for i in range(4)
        ]

        steps_row = ttk.Frame(hier_frame)
        steps_row.pack(fill="x")
        self.hier_vars: list[tk.StringVar] = []
        step_titles = ["Step 1:", "Step 2 (Type 1):", "Step 3 (Type 2):", "Step 4 (Optional):"]
        for i, title in enumerate(step_titles):
            ttk.Label(steps_row, text=title).pack(side="left", padx=(0 if i == 0 else 10, 4))
            var = tk.StringVar(value=defaults[i])
            self.hier_vars.append(var)
            cb = ttk.Combobox(steps_row, textvariable=var, state="readonly", values=hier_labels, width=22)
            cb.pack(side="left")
            cb.bind("<<ComboboxSelected>>", lambda e: self._on_hierarchy_changed())

        ttk.Button(steps_row, text="Preset: Name → FY → DocType", command=self._apply_recommended_hierarchy).pack(side="right", padx=(8, 0))

        self.hier_preview_var = tk.StringVar(value="")
        ttk.Label(hier_frame, textvariable=self.hier_preview_var, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))
        self._update_hierarchy_preview()

        # Action bar
        actions = ttk.Frame(self.tab_organize)
        actions.pack(fill="x", pady=(0, 8))

        self.btn_preview = ttk.Button(actions, text="Preview (Dry Run)", command=lambda: self._run_organize(dry_run=True))
        self.btn_preview.pack(side="left", padx=(0, 6))

        self.btn_organize = ttk.Button(actions, text="Organize Now", style="Primary.TButton", command=lambda: self._run_organize(dry_run=False))
        self.btn_organize.pack(side="left", padx=(0, 6))

        self.btn_watch = ttk.Button(actions, text="Start Auto-Watch", command=self._toggle_watch)
        self.btn_watch.pack(side="left", padx=(0, 6))

        self.btn_undo = ttk.Button(actions, text="Undo Last Batch", command=self._run_undo)
        self.btn_undo.pack(side="right")

        # Results table
        table_frame = ttk.Frame(self.tab_organize)
        table_frame.pack(fill="both", expand=True)

        cols = ("action", "file", "category", "fy", "destination", "reason")
        self.org_tree = ttk.Treeview(table_frame, columns=cols, show="headings")
        headings = {
            "action": ("Action", 125),
            "file": ("File Name", 190),
            "category": ("Category", 130),
            "fy": ("FY", 90),
            "destination": ("Destination Path", 290),
            "reason": ("Details", 240),
        }
        for col, (label, width) in headings.items():
            self.org_tree.heading(col, text=label)
            self.org_tree.column(col, width=width, anchor="w")

        self.org_tree.tag_configure("organize", foreground=SUCCESS)
        self.org_tree.tag_configure("upgrade", foreground=PRIMARY)
        self.org_tree.tag_configure("quarantine", foreground=WARNING)
        self.org_tree.tag_configure("skip", foreground=MUTED)
        self.org_tree.tag_configure("error", foreground=DANGER)

        ysb = ttk.Scrollbar(table_frame, orient="vertical", command=self.org_tree.yview)
        xsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.org_tree.xview)
        self.org_tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.org_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

    # ------------------------------------------------------- Search & Collect
    def _build_search_tab(self) -> None:
        search_box = ttk.LabelFrame(
            self.tab_search,
            text="Find Files by Name or Document Content (Exact + Nearby Fuzzy Match)",
            padding=8,
        )
        search_box.pack(fill="x", pady=(0, 8))

        row1 = ttk.Frame(search_box)
        row1.pack(fill="x", pady=(0, 6))
        ttk.Label(row1, text="Keyword (e.g. Dholka):").pack(side="left")
        self.search_query_var = tk.StringVar()
        q_entry = ttk.Entry(row1, textvariable=self.search_query_var, width=28)
        q_entry.pack(side="left", padx=6)
        q_entry.bind("<Return>", lambda e: self._run_search())

        ttk.Label(row1, text="Extensions (e.g. .pdf,.docx):").pack(side="left", padx=(10, 0))
        self.search_ext_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.search_ext_var, width=14).pack(side="left", padx=6)

        ttk.Label(row1, text="FY Filter (optional):").pack(side="left", padx=(8, 0))
        self.search_fy_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.search_fy_var, width=12).pack(side="left", padx=6)

        self.btn_search = ttk.Button(row1, text="Search Folders", style="Primary.TButton", command=self._run_search)
        self.btn_search.pack(side="right")

        row2 = ttk.Frame(search_box)
        row2.pack(fill="x")
        self.s_name_var = tk.BooleanVar(value=True)
        self.s_content_var = tk.BooleanVar(value=True)
        self.s_fuzzy_var = tk.BooleanVar(value=True)
        self.s_rec_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="Filename", variable=self.s_name_var).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Inside Document Content (PDF/DOCX/TXT/CSV)", variable=self.s_content_var).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Nearby / Fuzzy Match", variable=self.s_fuzzy_var).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Include Subfolders", variable=self.s_rec_var).pack(side="left", padx=(0, 14))

        ttk.Label(row2, text="From (YYYY-MM-DD):").pack(side="left")
        self.s_from_var = tk.StringVar()
        ttk.Entry(row2, textvariable=self.s_from_var, width=11).pack(side="left", padx=4)
        ttk.Label(row2, text="To:").pack(side="left")
        self.s_to_var = tk.StringVar()
        ttk.Entry(row2, textvariable=self.s_to_var, width=11).pack(side="left", padx=4)

        # Results table
        table_frame = ttk.Frame(self.tab_search)
        table_frame.pack(fill="both", expand=True)
        cols = ("match", "score", "file", "fy", "category", "size", "modified", "snippet")
        self.search_tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="extended")
        headings = {
            "match": ("Match Type", 110),
            "score": ("Score", 55),
            "file": ("File Name", 180),
            "fy": ("FY", 85),
            "category": ("Category", 120),
            "size": ("Size", 70),
            "modified": ("Modified", 125),
            "snippet": ("Where It Matched / Content Snippet", 310),
        }
        for col, (lbl, w) in headings.items():
            self.search_tree.heading(col, text=lbl)
            self.search_tree.column(col, width=w, anchor="w")

        self.search_tree.tag_configure("name_exact", foreground=SUCCESS)
        self.search_tree.tag_configure("content_exact", foreground=PRIMARY)
        self.search_tree.tag_configure("name_fuzzy", foreground=WARNING)
        self.search_tree.tag_configure("content_fuzzy", foreground=WARNING)
        self.search_tree.bind("<Double-1>", lambda e: self._open_selected_search_result())

        ysb = ttk.Scrollbar(table_frame, orient="vertical", command=self.search_tree.yview)
        xsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.search_tree.xview)
        self.search_tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.search_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        # Collect / snatch panel
        collect_box = ttk.LabelFrame(
            self.tab_search,
            text="Snatch / Collect Matches into One Organized Folder",
            padding=8,
        )
        collect_box.pack(fill="x", pady=(8, 0))

        crow1 = ttk.Frame(collect_box)
        crow1.pack(fill="x", pady=(0, 6))
        ttk.Label(crow1, text="Target Folder(s) (comma-separated allowed):").pack(side="left")
        self.collect_target_var = tk.StringVar(value=self.cfg.target_folder)
        ttk.Entry(crow1, textvariable=self.collect_target_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(crow1, text="+ Browse", command=self._browse_collect_target).pack(side="left", padx=(0, 4))
        ttk.Button(crow1, text="+ Names...", command=self._add_collect_named_folders).pack(side="left", padx=(0, 8))
        ttk.Button(crow1, text="Open Selected File", command=self._open_selected_search_result).pack(side="left")

        crow2 = ttk.Frame(collect_box)
        crow2.pack(fill="x")
        self.c_kw_folder_var = tk.BooleanVar(value=True)
        self.c_fy_var = tk.BooleanVar(value=True)
        self.c_cat_var = tk.BooleanVar(value=False)
        self.c_ts_prefix_var = tk.BooleanVar(value=False)
        self.c_copy_var = tk.BooleanVar(value=False)
        self.c_skip_dup_var = tk.BooleanVar(value=True)

        ttk.Checkbutton(crow2, text="Keyword Folder", variable=self.c_kw_folder_var).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(crow2, text="Financial Year", variable=self.c_fy_var).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(crow2, text="Category", variable=self.c_cat_var).pack(side="left", padx=(0, 8))
        ttk.Label(crow2, text="Date:").pack(side="left")
        self.c_date_fmt_var = tk.StringVar(value="month_day")
        ttk.Combobox(
            crow2,
            textvariable=self.c_date_fmt_var,
            state="readonly",
            values=["none", "month", "month_day", "day_only"],
            width=10,
        ).pack(side="left", padx=(4, 8))
        ttk.Checkbutton(crow2, text="Timestamp Prefix", variable=self.c_ts_prefix_var).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(crow2, text="Copy Only (keep original)", variable=self.c_copy_var).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(crow2, text="Skip Dupes", variable=self.c_skip_dup_var).pack(side="left")

        crow3 = ttk.Frame(collect_box)
        crow3.pack(fill="x", pady=(6, 0))
        ttk.Button(crow3, text="Preview Collect (Dry Run)", command=lambda: self._run_collect(dry_run=True)).pack(side="left", padx=(0, 6))
        self.btn_collect = ttk.Button(
            crow3,
            text="Collect Selected / All Matches",
            style="Primary.TButton",
            command=lambda: self._run_collect(dry_run=False),
        )
        self.btn_collect.pack(side="left")
        ttk.Label(
            crow3,
            text="Tip: Select specific rows to snatch only those, or leave unselected to collect all matches.",
            style="Muted.TLabel",
        ).pack(side="right")

    # --------------------------------------------------------------- Review Tab
    def _build_review_tab(self) -> None:
        info = ttk.Label(
            self.tab_review,
            text="Exact duplicates are held safely in _Quarantine. Nothing is deleted until you confirm an option below.",
            style="Muted.TLabel",
        )
        info.pack(anchor="w", pady=(0, 8))

        table_frame = ttk.Frame(self.tab_review)
        table_frame.pack(fill="both", expand=True)

        cols = ("id", "quarantined", "original", "category", "fy", "size", "q_time", "o_time")
        self.review_tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        headings = {
            "id": ("ID", 50),
            "quarantined": ("Quarantined Copy", 230),
            "original": ("Existing Original", 230),
            "category": ("Category", 120),
            "fy": ("FY", 90),
            "size": ("Size", 80),
            "q_time": ("Quarantined Date", 130),
            "o_time": ("Original Date", 130),
        }
        for col, (label, width) in headings.items():
            self.review_tree.heading(col, text=label)
            self.review_tree.column(col, width=width, anchor="w")

        ysb = ttk.Scrollbar(table_frame, orient="vertical", command=self.review_tree.yview)
        xsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.review_tree.xview)
        self.review_tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.review_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        btns = ttk.Frame(self.tab_review)
        btns.pack(fill="x", pady=(10, 0))

        ttk.Button(
            btns,
            text="Keep Original & DELETE Duplicate",
            style="Danger.TButton",
            command=lambda: self._resolve_selected(ReviewDecision.KEEP_ORIGINAL_DELETE_DUP),
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btns,
            text="Make Duplicate the Original",
            style="Primary.TButton",
            command=lambda: self._resolve_selected(ReviewDecision.PROMOTE_DUP_AS_ORIGINAL),
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btns,
            text="Keep Both Copies",
            style="Success.TButton",
            command=lambda: self._resolve_selected(ReviewDecision.KEEP_BOTH),
        ).pack(side="left", padx=(0, 6))

        ttk.Button(btns, text="Open Quarantined File", command=lambda: self._open_selected_review(is_dup=True)).pack(side="left", padx=(12, 4))
        ttk.Button(btns, text="Open Original File", command=lambda: self._open_selected_review(is_dup=False)).pack(side="left", padx=4)
        ttk.Button(btns, text="Refresh", command=self._refresh_reviews).pack(side="right")

    # ------------------------------------------------------- Categories & Rules
    def _build_rules_tab(self) -> None:
        settings_box = ttk.LabelFrame(self.tab_rules, text="General Settings (Saved to config.json)", padding=10)
        settings_box.pack(fill="x", pady=(0, 10))

        grid = ttk.Frame(settings_box)
        grid.pack(fill="x")

        ttk.Label(grid, text="FY Start Month (4 = Indian Apr-Mar, 1 = Jan):").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=4)
        self.fy_month_var = tk.IntVar(value=self.cfg.fy_start_month)
        ttk.Spinbox(grid, from_=1, to=12, textvariable=self.fy_month_var, width=6).grid(row=0, column=1, sticky="w", pady=4)

        ttk.Label(grid, text="Date Folder Depth:").grid(row=0, column=2, sticky="w", padx=(24, 6), pady=4)
        self.date_fmt_var = tk.StringVar(value=self.cfg.date_folder_format)
        ttk.Combobox(grid, textvariable=self.date_fmt_var, state="readonly", values=["month_day", "month", "day_only"], width=14).grid(row=0, column=3, sticky="w", pady=4)

        self.prefix_ts_var = tk.BooleanVar(value=self.cfg.prefix_timestamp_on_name)
        ttk.Checkbutton(grid, text="Prefix timestamp on filenames", variable=self.prefix_ts_var).grid(row=1, column=0, columnspan=2, sticky="w", pady=4)

        self.archive_old_var = tk.BooleanVar(value=self.cfg.archive_old_versions)
        ttk.Checkbutton(grid, text="Archive superseded older versions", variable=self.archive_old_var).grid(row=1, column=2, columnspan=2, sticky="w", padx=(24, 0), pady=4)

        btn_row = ttk.Frame(settings_box)
        btn_row.pack(fill="x", pady=(8, 0))
        ttk.Button(btn_row, text="Save Settings", style="Primary.TButton", command=self._save_settings).pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="Rebuild Target Index", command=self._rebuild_index).pack(side="left")

        # Custom keyword rules
        rules_box = ttk.LabelFrame(self.tab_rules, text="Custom Keyword → Folder Rules (Highest Priority)", padding=10)
        rules_box.pack(fill="both", expand=True)

        add_row = ttk.Frame(rules_box)
        add_row.pack(fill="x", pady=(0, 8))
        ttk.Label(add_row, text="If filename contains:").pack(side="left")
        self.new_kw_var = tk.StringVar()
        ttk.Entry(add_row, textvariable=self.new_kw_var, width=22).pack(side="left", padx=6)
        ttk.Label(add_row, text="→ Move to Folder:").pack(side="left")
        self.new_folder_var = tk.StringVar()
        ttk.Entry(add_row, textvariable=self.new_folder_var, width=22).pack(side="left", padx=6)
        ttk.Button(add_row, text="Add Rule", style="Primary.TButton", command=self._add_keyword_rule).pack(side="left", padx=4)
        ttk.Button(add_row, text="Delete Selected", command=self._delete_keyword_rule).pack(side="right")

        self.rules_tree = ttk.Treeview(rules_box, columns=("keyword", "folder"), show="headings", height=10)
        self.rules_tree.heading("keyword", text="Keyword")
        self.rules_tree.heading("folder", text="Target Category / Folder Name")
        self.rules_tree.column("keyword", width=260)
        self.rules_tree.column("folder", width=360)
        self.rules_tree.pack(fill="both", expand=True)

    # ------------------------------------------------------------ Status Tab
    def _build_status_tab(self) -> None:
        cards = ttk.Frame(self.tab_status)
        cards.pack(fill="x", pady=(0, 10))
        self.stat_vars: dict[str, tk.StringVar] = {}
        specs = [
            ("indexed_files", "Indexed Files"),
            ("organized_active", "Organized"),
            ("duplicates_quarantined", "Duplicates Quarantined"),
            ("pending_reviews", "Pending Reviews"),
            ("reverted_actions", "Undone Actions"),
        ]
        for key, label in specs:
            card = ttk.Frame(cards, style="Card.TFrame", padding=12)
            card.pack(side="left", fill="x", expand=True, padx=4)
            var = tk.StringVar(value="0")
            self.stat_vars[key] = var
            ttk.Label(card, textvariable=var, style="StatNum.TLabel").pack(anchor="center")
            ttk.Label(card, text=label, style="StatLbl.TLabel").pack(anchor="center")

        top_bar = ttk.Frame(self.tab_status)
        top_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(top_bar, text="Recent Activity Log (SQLite Audit Trail)", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(top_bar, text="Refresh", command=self._refresh_status_tab).pack(side="right")

        frame = ttk.Frame(self.tab_status)
        frame.pack(fill="both", expand=True)
        cols = ("time", "action", "source", "dest", "reverted")
        self.log_tree = ttk.Treeview(frame, columns=cols, show="headings")
        for col, (lbl, w) in {
            "time": ("Timestamp (UTC)", 155),
            "action": ("Action", 160),
            "source": ("Source", 250),
            "dest": ("Destination", 320),
            "reverted": ("Status", 90),
        }.items():
            self.log_tree.heading(col, text=lbl)
            self.log_tree.column(col, width=w, anchor="w")

        ysb = ttk.Scrollbar(frame, orient="vertical", command=self.log_tree.yview)
        self.log_tree.configure(yscrollcommand=ysb.set)
        self.log_tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

    # ------------------------------------------------------------ UI Helpers
    def _load_sources_into_ui(self) -> None:
        self.sources_listbox.delete(0, "end")
        folders = self.cfg.source_folders or [self.cfg.watch_folder]
        for folder in folders:
            self.sources_listbox.insert("end", folder)

    def _add_source_folder(self) -> None:
        chosen = filedialog.askdirectory(title="Select a Folder to Organize")
        if not chosen:
            return
        existing = set(self.sources_listbox.get(0, "end"))
        if chosen not in existing:
            self.sources_listbox.insert("end", chosen)
            self._sync_config_from_ui()

    def _remove_source_folder(self) -> None:
        for idx in reversed(self.sources_listbox.curselection()):
            self.sources_listbox.delete(idx)
        self._sync_config_from_ui()

    def _clear_source_folders(self) -> None:
        self.sources_listbox.delete(0, "end")
        self._sync_config_from_ui()

    def _load_targets_into_ui(self) -> None:
        self.targets_listbox.delete(0, "end")
        targets = self.cfg.target_folders or [self.cfg.target_folder]
        for folder in targets:
            self.targets_listbox.insert("end", folder)

    def _add_target_folder(self) -> None:
        chosen = filedialog.askdirectory(title="Select Target Organized Folder")
        if not chosen:
            return
        existing = set(self.targets_listbox.get(0, "end"))
        if chosen not in existing:
            self.targets_listbox.insert("end", chosen)
            self._sync_config_from_ui()
            save_config(self.cfg, self.config_path)

    def _open_bulk_folder_creator(self) -> None:
        """Popup with a multi-line box to create multiple named folders in one go
        inside the Target Path and auto-match files into them (exact + nearby match)."""
        self._sync_config_from_ui()
        target_root = self.cfg.resolved_target_folder()

        dlg = tk.Toplevel(self)
        dlg.title("Create Multiple Folders in One Go (Smart Auto-Match)")
        dlg.geometry("480x390")
        dlg.configure(bg=BG)
        dlg.transient(self)
        dlg.grab_set()

        ttk.Label(
            dlg,
            text=f"Target Base Path:\n{target_root}",
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", padx=14, pady=(12, 6))

        ttk.Label(
            dlg,
            text="Type or paste folder names (one per line or comma-separated).\nEvery folder will be created automatically, and files matching\n(exact OR nearby spelling in filename/content) will move right into it,\nfurther organized by Financial Year & Date inside each folder:",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=14, pady=(0, 8))

        text_box = tk.Text(dlg, height=10, relief="solid", borderwidth=1, font=("Segoe UI", 10))
        text_box.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        if self.cfg.named_folders:
            text_box.insert("1.0", "\n".join(self.cfg.named_folders))

        import_row = ttk.Frame(dlg)
        import_row.pack(fill="x", padx=14, pady=(0, 8))

        def _import_from_file() -> None:
            file_path = filedialog.askopenfilename(
                parent=dlg,
                title="Import Folder Names from Excel / CSV / TXT",
                filetypes=[
                    ("Excel / CSV / Text", "*.xlsx *.csv *.tsv *.txt"),
                    ("Excel Workbook", "*.xlsx"),
                    ("CSV File", "*.csv"),
                    ("Text File", "*.txt"),
                    ("All Files", "*.*"),
                ],
            )
            if not file_path:
                return
            try:
                loaded = load_folder_names_from_file(Path(file_path))
                if not loaded:
                    messagebox.showinfo("No Names Found", "No folder names were found in column A of that file.", parent=dlg)
                    return
                existing_raw = text_box.get("1.0", "end")
                merged = parse_folder_name_list(existing_raw + "\n" + "\n".join(loaded))
                text_box.delete("1.0", "end")
                text_box.insert("1.0", "\n".join(merged))
                messagebox.showinfo("Imported", f"Loaded {len(loaded)} folder name(s) from '{Path(file_path).name}'.", parent=dlg)
            except Exception as exc:
                messagebox.showerror("Import Failed", str(exc), parent=dlg)

        ttk.Button(import_row, text="Upload Excel / CSV / TXT...", command=_import_from_file).pack(side="left")
        ttk.Label(import_row, text="Reads Column A automatically", style="Muted.TLabel").pack(side="left", padx=8)

        btn_bar = ttk.Frame(dlg)
        btn_bar.pack(fill="x", padx=14, pady=(0, 12))

        def _create_and_save() -> None:
            raw = text_box.get("1.0", "end")
            names = parse_folder_name_list(raw)
            if not names:
                messagebox.showwarning("Empty List", "Enter at least one folder name.", parent=dlg)
                return
            created_paths = create_named_target_folders(target_root, names)
            self.cfg.named_folders = names
            self.cfg.target_mode = "smart_route"
            self.target_mode_var.set("smart_route")

            existing = set(self.targets_listbox.get(0, "end"))
            for p in created_paths:
                ps = str(p)
                if ps not in existing:
                    self.targets_listbox.insert("end", ps)
                    existing.add(ps)

            self._sync_config_from_ui()
            save_config(self.cfg, self.config_path)
            self.status_var.set(
                f"Created {len(created_paths)} folder(s) inside '{target_root.name}' and enabled smart_route (exact + nearby match)."
            )
            dlg.destroy()

        ttk.Button(btn_bar, text="Cancel", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btn_bar, text="Create Folders & Enable Smart Route", style="Primary.TButton", command=_create_and_save).pack(side="right")

    def _add_named_target_folders(self) -> None:
        base = filedialog.askdirectory(title="Choose Parent Directory for Named Target Folder(s)")
        if not base:
            return
        raw = simpledialog.askstring(
            "Named Target Folder(s)",
            "Enter a folder name OR a comma-separated list of folder names\n(e.g., Dholka, GST Backup, Audit Hub):",
            parent=self,
        )
        if not raw:
            return
        existing = set(self.targets_listbox.get(0, "end"))
        added = 0
        for part in raw.split(","):
            name = part.strip()
            if not name:
                continue
            full_path = str((Path(base) / name).resolve())
            if full_path not in existing:
                self.targets_listbox.insert("end", full_path)
                existing.add(full_path)
                added += 1
        if added:
            self._sync_config_from_ui()
            save_config(self.cfg, self.config_path)
            self.status_var.set(
                f"Added {added} target folder(s). Use 'smart_route' to route matching docs to those folders (rest go to default), or 'mirror_to_all' for copies."
            )

    def _remove_target_folder(self) -> None:
        for idx in reversed(self.targets_listbox.curselection()):
            self.targets_listbox.delete(idx)
        self._sync_config_from_ui()
        save_config(self.cfg, self.config_path)

    def _clear_target_folders(self) -> None:
        self.targets_listbox.delete(0, "end")
        self._sync_config_from_ui()
        save_config(self.cfg, self.config_path)

    def _get_selected_hierarchy_tokens(self) -> list[str]:
        if not hasattr(self, "hier_vars"):
            return list(self.cfg.hierarchy_levels)
        tokens: list[str] = []
        for var in self.hier_vars:
            tok = self._hier_label_to_token.get(var.get(), "")
            if tok and tok != "none":
                tokens.append(tok)
        return tokens

    def _update_hierarchy_preview(self) -> None:
        if not hasattr(self, "hier_preview_var"):
            return
        tokens = self._get_selected_hierarchy_tokens()
        root = self.cfg.resolved_target_folder()
        if not tokens:
            self.hier_preview_var.set(
                f"Live Preview: using layout preset '{self.layout_var.get()}' inside {root}"
            )
            return
        example = preview_hierarchy_example(root, tokens)
        self.hier_preview_var.set(f"Live Preview: {example}")

    def _on_hierarchy_changed(self) -> None:
        self._sync_config_from_ui()
        save_config(self.cfg, self.config_path)
        self._update_hierarchy_preview()

    def _apply_recommended_hierarchy(self) -> None:
        recommended = [
            "Name (from list)",
            "Financial Year (FY 2026-27)",
            "Document Type (Category)",
            "None (skip)",
        ]
        for var, label in zip(self.hier_vars, recommended):
            var.set(label)
        self.target_mode_var.set("smart_route")
        self._on_hierarchy_changed()
        self.status_var.set("Configured Step 1: Name → Step 2: Financial Year → Step 3: Document Type (saved).")

    def _sync_config_from_ui(self) -> None:
        sources = list(self.sources_listbox.get(0, "end"))
        self.cfg.source_folders = sources
        if sources:
            self.cfg.watch_folder = sources[0]
        targets = list(self.targets_listbox.get(0, "end"))
        if targets:
            self.cfg.target_folders = targets
            self.cfg.target_folder = targets[0]
        self.cfg.target_mode = self.target_mode_var.get()
        self.cfg.folder_layout = self.layout_var.get()
        self.cfg.hierarchy_levels = self._get_selected_hierarchy_tokens()
        self.cfg.recursive_scan = self.recursive_var.get()
        self.cfg.detect_content_categories = self.classify_var.get()
        self.cfg.detect_version_upgrades = self.versions_var.get()
        self.cfg.prefer_existing_target_folders = self.prefer_existing_var.get()
        self.cfg.hold_unmatched_for_decision = self.hold_unmatched_var.get()
        self.cfg.fy_start_month = int(self.fy_month_var.get())
        self.cfg.date_folder_format = self.date_fmt_var.get()
        self.cfg.prefix_timestamp_on_name = self.prefix_ts_var.get()
        self.cfg.archive_old_versions = self.archive_old_var.get()
        validate_config(self.cfg)
        self.engine = OrganizerEngine(cfg=self.cfg, store=self.store, event_bus=self.bus)
        self._update_hierarchy_preview()

    def _set_busy(self, busy: bool, status_text: str | None = None) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_preview.configure(state=state)
        self.btn_organize.configure(state=state)
        self.btn_undo.configure(state=state)
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()
        if status_text:
            self.status_var.set(status_text)

    def _insert_plan_row(self, plan: MovePlan, dry_run: bool = False) -> None:
        tag = "skip"
        action_lbl = plan.action.value
        if plan.action == ActionType.ORGANIZE:
            tag = "organize"
            action_lbl = "DRY: MOVE" if dry_run else "MOVED"
        elif plan.action == ActionType.ORGANIZE_VERSION_UPGRADE:
            tag = "upgrade"
            action_lbl = "DRY: UPGRADE" if dry_run else "UPGRADED"
        elif plan.action == ActionType.QUARANTINE_DUPLICATE:
            tag = "quarantine"
            action_lbl = "DRY: QUARANTINE" if dry_run else "QUARANTINED"
        elif plan.action == ActionType.SKIP_UNMATCHED:
            tag = "quarantine"
            action_lbl = "DRY: UNMATCHED" if dry_run else "UNMATCHED (HOLD)"
        elif plan.action == ActionType.ERROR:
            tag = "error"
            action_lbl = "ERROR"

        self.org_tree.insert(
            "",
            "end",
            values=(
                action_lbl,
                plan.source.name,
                plan.category or "-",
                plan.financial_year or "-",
                str(plan.destination),
                plan.reason,
            ),
            tags=(tag,),
        )

    # --------------------------------------------------------------- Actions
    def _browse_collect_target(self) -> None:
        chosen = filedialog.askdirectory(title="Add Destination Folder for Collected Files")
        if not chosen:
            return
        current = self.collect_target_var.get().strip()
        parts = [p.strip() for p in current.split(",") if p.strip()]
        if chosen not in parts:
            parts.append(chosen)
            self.collect_target_var.set(", ".join(parts))

    def _add_collect_named_folders(self) -> None:
        base = filedialog.askdirectory(title="Choose Parent Folder for Named Collection Folder(s)")
        if not base:
            return
        raw = simpledialog.askstring(
            "Named Collection Folder(s)",
            "Enter a folder name OR comma-separated list of folder names\n(e.g., Dholka, Client Backup):",
            parent=self,
        )
        if not raw:
            return
        current = self.collect_target_var.get().strip()
        parts = [p.strip() for p in current.split(",") if p.strip()]
        for item in raw.split(","):
            name = item.strip()
            if name:
                full = str((Path(base) / name).resolve())
                if full not in parts:
                    parts.append(full)
        self.collect_target_var.set(", ".join(parts))

    def _open_selected_search_result(self) -> None:
        sel = self.search_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._search_results):
            _open_path(str(self._search_results[idx].path))

    def _run_search(self) -> None:
        if self._busy:
            return
        query = self.search_query_var.get().strip()
        if not query:
            messagebox.showinfo("Enter Keyword", "Type a keyword to search (for example: Dholka).")
            return
        try:
            self._sync_config_from_ui()
        except Exception as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return

        sources = [Path(s) for s in self.cfg.source_folders] if self.cfg.source_folders else [self.cfg.resolved_watch_folder()]
        exts = [e.strip() for e in self.search_ext_var.get().split(",") if e.strip()]

        date_from = None
        date_to = None
        try:
            if self.s_from_var.get().strip():
                date_from = datetime.strptime(self.s_from_var.get().strip(), "%Y-%m-%d")
            if self.s_to_var.get().strip():
                date_to = datetime.strptime(self.s_to_var.get().strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except ValueError:
            messagebox.showerror("Invalid Date", "Use YYYY-MM-DD format for From / To dates.")
            return

        for row in self.search_tree.get_children():
            self.search_tree.delete(row)

        params = SearchParams(
            query=query,
            sources=sources,
            recursive=self.s_rec_var.get(),
            search_filename=self.s_name_var.get(),
            search_content=self.s_content_var.get(),
            fuzzy=self.s_fuzzy_var.get(),
            extensions=exts,
            date_from=date_from,
            date_to=date_to,
            fy_filter=self.search_fy_var.get().strip() or None,
        )
        self._set_busy(True, f"Searching {len(sources)} folder(s) for '{query}'...")
        self.btn_search.configure(state="disabled")

        def _worker() -> None:
            try:
                matches = search_files(self.cfg, params)
                self._ui_queue.put(("search_done", (query, matches)))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_collect(self, dry_run: bool) -> None:
        if self._busy:
            return
        if not self._search_results:
            messagebox.showinfo("No Results", "Run a search first before collecting files.")
            return
        target_raw = self.collect_target_var.get().strip()
        target_paths = [Path(p.strip()) for p in target_raw.split(",") if p.strip()]
        if not target_paths:
            messagebox.showwarning("No Destination", "Choose at least one destination path or named folder first.")
            return

        sel = self.search_tree.selection()
        if sel:
            chosen = [self._search_results[int(i)] for i in sel]
        else:
            chosen = list(self._search_results)

        c_params = CollectParams(
            query_label=self.search_query_var.get().strip() or "Search_Results",
            target_folder=target_paths[0],
            target_folders=target_paths,
            group_by_keyword=self.c_kw_folder_var.get(),
            include_fy=self.c_fy_var.get(),
            include_category=self.c_cat_var.get(),
            date_folder_format=self.c_date_fmt_var.get(),
            prefix_timestamp=self.c_ts_prefix_var.get(),
            copy_only=self.c_copy_var.get(),
            skip_duplicates=self.c_skip_dup_var.get(),
        )
        if not dry_run:
            verb = "COPY" if c_params.copy_only else "MOVE"
            targets_display = "\n".join(str(p) for p in target_paths)
            extra = " (mirrored to all targets)" if len(target_paths) > 1 else ""
            if not messagebox.askyesno(
                "Confirm Collect",
                f"{verb} {len(chosen)} matched file(s){extra} into:\n{targets_display}?",
            ):
                return

        self._set_busy(True, "Previewing collection..." if dry_run else f"Collecting {len(chosen)} file(s)...")

        def _worker() -> None:
            try:
                batch_id, outcomes = collect_matches(self.engine, chosen, c_params, dry_run=dry_run)
                self._ui_queue.put(("collect_done", (dry_run, batch_id, outcomes)))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_organize(self, dry_run: bool) -> None:
        if self._busy:
            return
        try:
            self._sync_config_from_ui()
        except Exception as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return

        sources = [Path(s) for s in self.cfg.source_folders]
        if not sources:
            messagebox.showwarning("No Source Folders", "Add at least one source folder first.")
            return

        for row in self.org_tree.get_children():
            self.org_tree.delete(row)

        label = "Previewing (Dry Run)..." if dry_run else "Organizing files..."
        self._set_busy(True, label)

        def _worker() -> None:
            try:
                batch_id, results = self.engine.scan_and_organize(dry_run=dry_run, sources=sources)
                self._ui_queue.put(("organize_done", (dry_run, batch_id, results)))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _run_undo(self) -> None:
        if self._busy:
            return
        if not messagebox.askyesno("Undo Last Batch", "Revert all file moves from the most recent batch?"):
            return
        self._set_busy(True, "Reverting last batch...")

        def _worker() -> None:
            try:
                batch_id, reverted, errors = self.engine.undo_last_batch()
                self._ui_queue.put(("undo_done", (batch_id, reverted, errors)))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _toggle_watch(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None
            self.btn_watch.configure(text="Start Auto-Watch")
            self.watch_badge.configure(text="● Watcher: Stopped", bg="#F1F5F9", fg=MUTED)
            self.status_var.set("Auto-watcher stopped.")
            return

        try:
            self._sync_config_from_ui()
        except Exception as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return

        self._watcher = FolderWatcher(self.cfg, on_file_ready=self.engine.process_file)
        self.btn_watch.configure(text="Stop Auto-Watch")
        self.watch_badge.configure(text="● Watcher: Active", bg="#DCFCE7", fg=SUCCESS)
        self.status_var.set(f"Auto-watching: {self.cfg.resolved_watch_folder()}")

        def _watch_worker() -> None:
            if self._watcher is not None:
                self._watcher.watch_forever()

        self._watch_thread = threading.Thread(target=_watch_worker, daemon=True)
        self._watch_thread.start()

    def _refresh_reviews(self) -> None:
        for row in self.review_tree.get_children():
            self.review_tree.delete(row)
        pending = self.store.get_pending_reviews()
        self.notebook.tab(self.tab_review, text=f"  Quarantine Review ({len(pending)})  ")
        for item in pending:
            self.review_tree.insert(
                "",
                "end",
                iid=str(item.review_id),
                values=(
                    f"#{item.review_id}",
                    item.quarantined_path,
                    item.existing_original_path,
                    item.category,
                    item.financial_year or "-",
                    _fmt_bytes(item.file_size),
                    _fmt_mtime(item.quarantined_path),
                    _fmt_mtime(item.existing_original_path),
                ),
            )

    def _get_selected_review_id(self) -> int | None:
        sel = self.review_tree.selection()
        if not sel:
            messagebox.showinfo("Select Item", "Select a quarantined duplicate row first.")
            return None
        return int(sel[0])

    def _open_selected_review(self, is_dup: bool) -> None:
        rid = self._get_selected_review_id()
        if rid is None:
            return
        item = self.store.get_review_by_id(rid)
        if item is None:
            return
        _open_path(item.quarantined_path if is_dup else item.existing_original_path)

    def _resolve_selected(self, decision: ReviewDecision) -> None:
        rid = self._get_selected_review_id()
        if rid is None:
            return
        prompts = {
            ReviewDecision.KEEP_ORIGINAL_DELETE_DUP: "Keep the existing original and DELETE the quarantined duplicate?",
            ReviewDecision.PROMOTE_DUP_AS_ORIGINAL: "DELETE the old original and promote this quarantined copy as the official original?",
            ReviewDecision.KEEP_BOTH: "Release the duplicate and keep BOTH copies in the target folder?",
        }
        if not messagebox.askyesno("Confirm Review Decision", prompts[decision]):
            return
        try:
            _, msg = self.engine.apply_review_decision(rid, decision)
            self.status_var.set(msg)
            self._refresh_reviews()
            self._refresh_status_tab()
        except Exception as exc:
            messagebox.showerror("Review Action Failed", str(exc))

    def _refresh_rules_ui(self) -> None:
        for row in self.rules_tree.get_children():
            self.rules_tree.delete(row)
        for kw, folder in self.cfg.name_keywords.items():
            self.rules_tree.insert("", "end", values=(kw, folder))

    def _add_keyword_rule(self) -> None:
        kw = self.new_kw_var.get().strip()
        folder = self.new_folder_var.get().strip()
        if not kw or not folder:
            messagebox.showwarning("Missing Fields", "Enter both a keyword and target folder name.")
            return
        self.cfg.name_keywords[kw] = folder
        save_config(self.cfg, self.config_path)
        self.new_kw_var.set("")
        self.new_folder_var.set("")
        self._refresh_rules_ui()
        self.status_var.set(f"Saved rule: '{kw}' -> '{folder}'")

    def _delete_keyword_rule(self) -> None:
        sel = self.rules_tree.selection()
        if not sel:
            return
        kw = self.rules_tree.item(sel[0], "values")[0]
        self.cfg.name_keywords.pop(kw, None)
        save_config(self.cfg, self.config_path)
        self._refresh_rules_ui()
        self.status_var.set(f"Deleted rule '{kw}'.")

    def _save_settings(self) -> None:
        try:
            self._sync_config_from_ui()
            save_config(self.cfg, self.config_path)
            self.status_var.set(f"Settings saved to {self.config_path.name}.")
        except Exception as exc:
            messagebox.showerror("Save Failed", str(exc))

    def _rebuild_index(self) -> None:
        if self._busy:
            return
        self._set_busy(True, "Rebuilding target folder index...")

        def _worker() -> None:
            try:
                count = self.engine.rebuild_index()
                self._ui_queue.put(("index_done", count))
            except Exception as exc:
                self._ui_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_status_tab(self) -> None:
        stats = self.store.get_stats()
        for k, var in self.stat_vars.items():
            var.set(str(stats.get(k, 0)))

        for row in self.log_tree.get_children():
            self.log_tree.delete(row)
        for rec in self.store.get_recent_actions(limit=50):
            self.log_tree.insert(
                "",
                "end",
                values=(
                    rec.timestamp,
                    rec.action.value,
                    rec.source,
                    rec.destination,
                    "REVERTED" if rec.reverted else "ACTIVE",
                ),
            )

    # ------------------------------------------------------------ Event Queue
    def _open_unmatched_decision_dialog(self, unmatched_plans: list[MovePlan]) -> None:
        """Let the user decide where remaining unmatched files should go:
        (1) Single folder name, (2) Upload Excel/CSV/TXT list & re-match,
        (3) Place openly in target root, (4) Leave untouched, or (5) Default rules."""
        dlg = tk.Toplevel(self)
        dlg.title(f"Unmatched Files ({len(unmatched_plans)}) — Choose Where to Put Them")
        dlg.geometry("760x460")
        dlg.configure(bg=BG)
        dlg.transient(self)
        dlg.grab_set()

        ttk.Label(
            dlg,
            text=(
                f"{len(unmatched_plans)} file(s) did not match any existing or listed folder in:\n"
                f"{self.cfg.resolved_target_folder()}"
            ),
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w", padx=14, pady=(12, 4))
        ttk.Label(
            dlg,
            text="Select specific rows to act on only those, or leave unselected to apply your choice to ALL unmatched files:",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=14, pady=(0, 8))

        frame = ttk.Frame(dlg)
        frame.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        tree = ttk.Treeview(frame, columns=("file", "category", "fy", "size", "path"), show="headings", selectmode="extended")
        for col, (lbl, w) in {
            "file": ("File Name", 180),
            "category": ("Suggested Type", 120),
            "fy": ("FY", 85),
            "size": ("Size", 70),
            "path": ("Current Location", 260),
        }.items():
            tree.heading(col, text=lbl)
            tree.column(col, width=w, anchor="w")

        for idx, p in enumerate(unmatched_plans):
            tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(p.source.name, p.category or "-", p.financial_year or "-", _fmt_bytes(p.file_size), str(p.source)),
            )
        ysb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        def _selected_paths() -> list[Path]:
            sel = tree.selection()
            chosen = [unmatched_plans[int(i)] for i in sel] if sel else unmatched_plans
            return [p.source for p in chosen]

        def _remove_handled(handled: set[Path]) -> None:
            for iid in list(tree.get_children()):
                p = unmatched_plans[int(iid)].source
                if p in handled or not p.exists():
                    tree.delete(iid)
            if not tree.get_children():
                dlg.destroy()

        def _to_single_folder() -> None:
            folder_name = simpledialog.askstring(
                "Single Folder Name",
                "Enter folder name to create inside Target Path\n(files will be sorted inside it by your steps/FY/Date):",
                parent=dlg,
            )
            if not folder_name or not folder_name.strip():
                return
            paths = _selected_paths()
            _, outcomes = self.engine.route_files_to_folder(paths, folder_name.strip())
            self._refresh_status_tab()
            self.status_var.set(f"Moved {len(outcomes)} unmatched file(s) to '{folder_name.strip()}'.")
            _remove_handled(set(paths))

        def _upload_list_and_rematch() -> None:
            file_path = filedialog.askopenfilename(
                parent=dlg,
                title="Upload Excel / CSV / TXT Folder List",
                filetypes=[("Excel / CSV / Text", "*.xlsx *.csv *.tsv *.txt"), ("All Files", "*.*")],
            )
            if not file_path:
                return
            try:
                loaded = load_folder_names_from_file(Path(file_path))
                if not loaded:
                    messagebox.showinfo("No Names Found", "No folder names found in Column A.", parent=dlg)
                    return
                created = create_named_target_folders(self.cfg.resolved_target_folder(), loaded)
                merged = parse_folder_name_list("\n".join(self.cfg.named_folders + loaded))
                self.cfg.named_folders = merged
                self.cfg.target_mode = "smart_route"
                save_config(self.cfg, self.config_path)

                existing_lb = set(self.targets_listbox.get(0, "end"))
                for cp in created:
                    if str(cp) not in existing_lb:
                        self.targets_listbox.insert("end", str(cp))
                        existing_lb.add(str(cp))

                paths = _selected_paths()
                moved_set: set[Path] = set()
                for sp in paths:
                    res_plan = self.engine.process_file(sp, dry_run=False)
                    if res_plan.action in {ActionType.ORGANIZE, ActionType.ORGANIZE_VERSION_UPGRADE}:
                        moved_set.add(sp)
                self._refresh_status_tab()
                messagebox.showinfo(
                    "Re-Match Complete",
                    f"Created/verified {len(created)} folder(s).\nMatched & moved {len(moved_set)} of {len(paths)} file(s).",
                    parent=dlg,
                )
                _remove_handled(moved_set)
            except Exception as exc:
                messagebox.showerror("Import / Match Failed", str(exc), parent=dlg)

        def _place_openly() -> None:
            paths = _selected_paths()
            _, outcomes = self.engine.place_files_openly_in_target(paths)
            self._refresh_status_tab()
            self.status_var.set(f"Placed {len(outcomes)} unmatched file(s) openly in {self.cfg.resolved_target_folder()}.")
            _remove_handled(set(paths))

        def _use_default_rules() -> None:
            paths = _selected_paths()
            prev = self.cfg.hold_unmatched_for_decision
            self.cfg.hold_unmatched_for_decision = False
            try:
                for sp in paths:
                    self.engine.process_file(sp, dry_run=False)
            finally:
                self.cfg.hold_unmatched_for_decision = prev
            self._refresh_status_tab()
            self.status_var.set(f"Routed {len(paths)} file(s) using standard default rules.")
            _remove_handled(set(paths))

        bar = ttk.Frame(dlg)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(bar, text="Single Folder Name...", style="Primary.TButton", command=_to_single_folder).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Upload Excel List & Re-Match...", command=_upload_list_and_rematch).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Place Openly in Target Root", command=_place_openly).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Use Standard Rules", command=_use_default_rules).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Leave Untouched", command=dlg.destroy).pack(side="right")

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                kind, data = self._ui_queue.get_nowait()
                if kind == "organize_done":
                    dry_run, batch_id, results = data
                    for plan in results:
                        self._insert_plan_row(plan, dry_run=dry_run)
                    moved = sum(1 for r in results if r.action == ActionType.ORGANIZE)
                    upgraded = sum(1 for r in results if r.action == ActionType.ORGANIZE_VERSION_UPGRADE)
                    dups = sum(1 for r in results if r.action == ActionType.QUARANTINE_DUPLICATE)
                    unmatched = [r for r in results if r.action == ActionType.SKIP_UNMATCHED]
                    skipped = sum(
                        1 for r in results
                        if r.action in {ActionType.SKIP_TEMP, ActionType.SKIP_MISSING, ActionType.SKIP_SAME_PATH}
                    )
                    mode = "DRY RUN" if dry_run else "DONE"
                    self._set_busy(
                        False,
                        f"[{mode}] Batch {batch_id}: organized={moved}, upgraded={upgraded}, quarantined={dups}, unmatched={len(unmatched)}, skipped={skipped}",
                    )
                    self._refresh_reviews()
                    self._refresh_status_tab()
                    if dups and not dry_run:
                        messagebox.showinfo(
                            "Quarantine Review Ready",
                            f"{dups} exact duplicate(s) were safely moved to _Quarantine.\nOpen the 'Quarantine Review' tab to confirm which copy to keep or delete.",
                        )
                    if unmatched and not dry_run:
                        self._open_unmatched_decision_dialog(unmatched)
                elif kind == "undo_done":
                    batch_id, reverted, errors = data
                    if not batch_id:
                        self._set_busy(False, "No reversible batch found.")
                    else:
                        self._set_busy(False, f"[UNDO] Batch {batch_id}: reverted={reverted}, warnings={len(errors)}")
                    self._refresh_reviews()
                    self._refresh_status_tab()
                elif kind == "index_done":
                    self._set_busy(False, f"Indexed {data} existing file(s) in target folder.")
                    self._refresh_status_tab()
                elif kind == "search_done":
                    query, matches = data
                    self._search_results = matches
                    for idx, res in enumerate(matches):
                        self.search_tree.insert(
                            "",
                            "end",
                            iid=str(idx),
                            values=(
                                res.match_type,
                                f"{int(res.score * 100)}%",
                                res.path.name,
                                res.financial_year,
                                res.category,
                                _fmt_bytes(res.file_size),
                                res.modified_at.strftime("%Y-%m-%d %H:%M"),
                                res.snippet,
                            ),
                            tags=(res.match_type,),
                        )
                    self.btn_search.configure(state="normal")
                    self._set_busy(False, f"Found {len(matches)} match(es) for '{query}'.")
                elif kind == "collect_done":
                    dry_run, batch_id, outcomes = data
                    outcomes_list: list[CollectOutcome] = outcomes
                    self._set_busy(
                        False,
                        f"[{'DRY RUN' if dry_run else 'COLLECTED'}] Batch {batch_id}: {len(outcomes_list)} item(s) processed.",
                    )
                    lines = [f"[{o.action}] {o.source.name}\n   -> {o.destination}" for o in outcomes_list[:12]]
                    if len(outcomes_list) > 12:
                        lines.append(f"...and {len(outcomes_list) - 12} more.")
                    messagebox.showinfo(
                        "Collect Preview (No Files Moved)" if dry_run else "Collection Complete",
                        "\n".join(lines) or "No files processed.",
                    )
                    self._refresh_status_tab()
                elif kind == "engine_event":
                    event_name, payload = data
                    if self._watcher is not None and event_name in {"file.organized", "file.upgraded", "file.duplicate"}:
                        self._insert_plan_row(payload["plan"], dry_run=False)
                        self._refresh_reviews()
                        self._refresh_status_tab()
                elif kind == "error":
                    self.btn_search.configure(state="normal")
                    self._set_busy(False, f"Error: {data}")
                    messagebox.showerror("Error", str(data))
        except queue.Empty:
            pass
        finally:
            self.after(120, self._drain_ui_queue)

    def _on_close(self) -> None:
        try:
            self._sync_config_from_ui()
            save_config(self.cfg, self.config_path)
        except Exception:
            pass
        if self._watcher is not None:
            self._watcher.stop()
        self.destroy()


def launch_gui(base_dir: Path | None = None, config_path: Path | None = None) -> int:
    app = OrganizerGUI(base_dir=base_dir, config_path=config_path)
    app.mainloop()
    return 0
