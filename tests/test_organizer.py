"""Automated unit & integration tests for the offline Smart File Organizer."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from core.contracts import ActionType, AppConfig, ReviewDecision
from core.engine import OrganizerEngine
from modules.classifier.document_classifier import detect_financial_year_in_text
from modules.organizer.rules import (
    compute_financial_year,
    create_named_target_folders,
    load_folder_names_from_file,
)
from modules.scanner.version_detector import normalize_version_key
from modules.search.collector import (
    CollectParams,
    SearchParams,
    collect_matches,
    search_files,
)
from storage.db import LocalStore


class FinancialYearAndDetectionTests(unittest.TestCase):
    def test_indian_fy_boundaries(self) -> None:
        self.assertEqual(compute_financial_year(datetime(2026, 3, 31), 4), "FY 2025-26")
        self.assertEqual(compute_financial_year(datetime(2026, 4, 1), 4), "FY 2026-27")
        self.assertEqual(compute_financial_year(datetime(2026, 12, 19), 4), "FY 2026-27")
        self.assertEqual(compute_financial_year(datetime(2027, 1, 15), 4), "FY 2026-27")

    def test_calendar_year_option(self) -> None:
        self.assertEqual(compute_financial_year(datetime(2026, 2, 1), 1), "FY 2026")

    def test_detect_fy_in_document_text(self) -> None:
        self.assertEqual(detect_financial_year_in_text("GSTR-3B return for FY 2025-26"), "FY 2025-26")
        self.assertEqual(detect_financial_year_in_text("Income Tax AY 2026-27 Filing"), "FY 2025-26")
        self.assertEqual(detect_financial_year_in_text("Audit Report 2024-2025"), "FY 2024-25")
        self.assertIsNone(detect_financial_year_in_text("Weekend travel blog post draft"))

    def test_normalize_version_key(self) -> None:
        self.assertEqual(normalize_version_key(Path("audit_report.pdf")), "audit report.pdf")
        self.assertEqual(normalize_version_key(Path("audit_report_v2.pdf")), "audit report.pdf")
        self.assertEqual(normalize_version_key(Path("audit_report (1)_final.pdf")), "audit report.pdf")
        self.assertEqual(normalize_version_key(Path("2026-12-19_audit_report_updated.pdf")), "audit report.pdf")


class OrganizerIntegrationTests(unittest.TestCase):
    def _make_engine(self, root: Path, **overrides) -> tuple[AppConfig, OrganizerEngine, LocalStore]:
        watch = Path(overrides.pop("watch_folder", str(root / "Downloads")))
        target = overrides.pop("target_folder", str(root / "Organized"))
        sources = overrides.pop("source_folders", [str(watch)])
        watch.mkdir(parents=True, exist_ok=True)
        cfg = AppConfig(
            watch_folder=str(watch),
            target_folder=str(target),
            source_folders=sources,
            duplicates_folder="_Quarantine",
            versions_archive_folder="_Versions_Archive",
            db_path=str(root / "data" / "test.db"),
            log_path=str(root / "data" / "test.log"),
            fy_start_month=4,
            folder_layout=overrides.pop("folder_layout", "fy_date"),
            date_folder_format="month_day",
            **overrides,
        )
        store = LocalStore(Path(cfg.db_path))
        return cfg, OrganizerEngine(cfg=cfg, store=store), store

    def _set_mtime(self, path: Path, dt: datetime) -> None:
        ts = dt.timestamp()
        os.utime(path, (ts, ts))

    def test_dry_run_makes_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root)
            f1 = Path(cfg.watch_folder) / "invoice.pdf"
            f1.write_bytes(b"hello invoice data")
            f2 = Path(cfg.watch_folder) / "invoice_copy.pdf"
            f2.write_bytes(b"hello invoice data")
            self._set_mtime(f1, datetime(2026, 4, 1, 10, 0))
            self._set_mtime(f2, datetime(2026, 4, 1, 10, 5))

            _, results = engine.scan_and_organize(dry_run=True)
            self.assertTrue(f1.exists())
            self.assertTrue(f2.exists())
            actions = [r.action for r in results]
            self.assertIn(ActionType.ORGANIZE, actions)
            self.assertIn(ActionType.QUARANTINE_DUPLICATE, actions)

    def test_organize_deduplicate_skip_temp_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, store = self._make_engine(root)
            watch = Path(cfg.watch_folder)
            target = Path(cfg.target_folder)

            march_file = watch / "fy_old.txt"
            march_file.write_bytes(b"march 31 content")
            self._set_mtime(march_file, datetime(2026, 3, 31, 18, 0))

            april_file = watch / "fy_new.txt"
            april_file.write_bytes(b"april 1 content")
            self._set_mtime(april_file, datetime(2026, 4, 1, 9, 0))

            dup_file = watch / "fy_new_renamed_copy.txt"
            dup_file.write_bytes(b"april 1 content")
            self._set_mtime(dup_file, datetime(2026, 12, 19, 12, 0))

            temp_file = watch / "movie.mp4.crdownload"
            temp_file.write_bytes(b"partial")

            batch_id, results = engine.scan_and_organize(dry_run=False)
            self.assertEqual(len(results), 4)

            expected_march = target / "FY 2025-26" / "2026-03 (Mar)" / "2026-03-31" / "fy_old.txt"
            expected_april = target / "FY 2026-27" / "2026-04 (Apr)" / "2026-04-01" / "fy_new.txt"
            expected_dup = target / "_Quarantine" / "FY 2026-27" / "fy_new_renamed_copy.txt"

            self.assertTrue(expected_march.exists())
            self.assertTrue(expected_april.exists())
            self.assertTrue(expected_dup.exists())
            self.assertTrue(temp_file.exists())
            # Duplicate must be waiting in pending review queue, NOT deleted!
            self.assertEqual(len(store.get_pending_reviews()), 1)

            undone_batch, reverted, errors = engine.undo_last_batch()
            self.assertEqual(undone_batch, batch_id)
            self.assertEqual(reverted, 3)
            self.assertEqual(errors, [])
            self.assertTrue(march_file.exists())
            self.assertTrue(april_file.exists())
            self.assertTrue(dup_file.exists())

    def test_content_classification_fy_and_multi_folder_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root, folder_layout="fy_category_date")
            folder_a = root / "Scattered_A"
            folder_b = root / "Scattered_B"
            folder_a.mkdir()
            folder_b.mkdir()
            target = Path(cfg.target_folder)

            # Blog draft (no FY text) -> should go under Blog & Articles WITHOUT FY folder
            blog = folder_a / "notes_doc.txt"
            blog.write_text("This is a blog article draft about productivity habits.", encoding="utf-8")
            self._set_mtime(blog, datetime(2026, 12, 19, 10, 0))

            # Tax document mentioning FY 2025-26 despite Dec 2026 file date -> routes to FY 2025-26/Tax & GST
            tax = folder_b / "filing.txt"
            tax.write_text("GSTR-9 Annual Return Summary for FY 2025-26 submitted.", encoding="utf-8")
            self._set_mtime(tax, datetime(2026, 12, 19, 11, 0))

            engine.scan_and_organize(sources=[folder_a, folder_b], dry_run=False)

            expected_blog = target / "Blog & Articles" / "2026-12 (Dec)" / "2026-12-19" / "notes_doc.txt"
            expected_tax = target / "FY 2025-26" / "Tax & GST" / "2026-12 (Dec)" / "2026-12-19" / "filing.txt"
            self.assertTrue(expected_blog.exists())
            self.assertTrue(expected_tax.exists())

    def test_version_upgrade_archives_older_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root, folder_layout="fy_category_date")
            watch = Path(cfg.watch_folder)
            target = Path(cfg.target_folder)

            v1 = watch / "audit_report.txt"
            v1.write_text("Audit Draft version 1 for FY 2026-27", encoding="utf-8")
            self._set_mtime(v1, datetime(2026, 10, 1, 9, 0))
            engine.process_file(v1)

            v2 = watch / "audit_report_v2.txt"
            v2.write_text("Audit Final version 2 updated figures for FY 2026-27", encoding="utf-8")
            self._set_mtime(v2, datetime(2026, 12, 19, 15, 0))
            plan = engine.process_file(v2)

            self.assertEqual(plan.action, ActionType.ORGANIZE_VERSION_UPGRADE)
            self.assertTrue(plan.is_newer_version)
            self.assertTrue(plan.destination.exists())
            archived = list((target / "_Versions_Archive").rglob("audit_report_old_*.txt"))
            self.assertEqual(len(archived), 1)

    def test_quarantine_review_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, store = self._make_engine(root, folder_layout="fy_category_date")
            watch = Path(cfg.watch_folder)

            orig = watch / "statement.txt"
            orig.write_text("Bank statement NEFT summary FY 2026-27", encoding="utf-8")
            self._set_mtime(orig, datetime(2026, 12, 19, 10, 0))
            orig_plan = engine.process_file(orig)

            dup1 = watch / "statement_copy1.txt"
            dup1.write_text("Bank statement NEFT summary FY 2026-27", encoding="utf-8")
            self._set_mtime(dup1, datetime(2026, 12, 19, 11, 0))
            engine.process_file(dup1)

            pending = store.get_pending_reviews()
            self.assertEqual(len(pending), 1)
            q_file = Path(pending[0].quarantined_path)
            self.assertTrue(q_file.exists())
            self.assertTrue(orig_plan.destination.exists())

            # Decision 1: Keep original & delete duplicate ONLY on explicit instruction
            engine.apply_review_decision(pending[0].review_id, ReviewDecision.KEEP_ORIGINAL_DELETE_DUP)
            self.assertFalse(q_file.exists())
            self.assertTrue(orig_plan.destination.exists())
            self.assertEqual(len(store.get_pending_reviews()), 0)

            # Decision 2: Promote duplicate as new official original
            dup2 = watch / "statement_official.txt"
            dup2.write_text("Bank statement NEFT summary FY 2026-27", encoding="utf-8")
            self._set_mtime(dup2, datetime(2026, 12, 19, 12, 0))
            engine.process_file(dup2)
            pending2 = store.get_pending_reviews()
            self.assertEqual(len(pending2), 1)
            engine.apply_review_decision(pending2[0].review_id, ReviewDecision.PROMOTE_DUP_AS_ORIGINAL)
            self.assertFalse(orig_plan.destination.exists())
            promoted = orig_plan.destination.parent / "statement_official.txt"
            self.assertTrue(promoted.exists())

    def test_interactive_category_prompt_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root, folder_layout="fy_category_date")
            watch = Path(cfg.watch_folder)
            target = Path(cfg.target_folder)

            doc = watch / "my_notes.txt"
            doc.write_text("Personal ideas and sketches", encoding="utf-8")
            self._set_mtime(doc, datetime(2026, 12, 19, 16, 0))

            engine.process_file(
                doc,
                category_prompter=lambda p, suggested, fy, reason: "Client_ABC",
            )
            expected = target / "Client_ABC" / "2026-12 (Dec)" / "2026-12-19" / "my_notes.txt"
            self.assertTrue(expected.exists())

    def test_collision_handling_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root, folder_layout="fy_date")
            watch = Path(cfg.watch_folder)
            target = Path(cfg.target_folder)

            dest_dir = target / "FY 2026-27" / "2026-12 (Dec)" / "2026-12-19"
            dest_dir.mkdir(parents=True, exist_ok=True)
            existing = dest_dir / "report.pdf"
            existing.write_bytes(b"older different report")

            incoming = watch / "report.pdf"
            incoming.write_bytes(b"brand new report content")
            self._set_mtime(incoming, datetime(2026, 12, 19, 14, 0))

            engine.scan_and_organize(dry_run=False)
            self.assertEqual(existing.read_bytes(), b"older different report")
            renamed = dest_dir / "report_1.pdf"
            self.assertTrue(renamed.exists())
            self.assertEqual(renamed.read_bytes(), b"brand new report content")

    def test_gui_and_cli_modules_import_cleanly(self) -> None:
        import app_gui
        from ui import cli, gui

        parser = cli.build_parser()
        args = parser.parse_args(["gui"])
        self.assertEqual(args.command, "gui")
        s_args = parser.parse_args(["search", "Dholka", "--by-fy", "--dry-run"])
        self.assertEqual(s_args.command, "search")
        self.assertEqual(s_args.query, "Dholka")
        o_args = parser.parse_args(["organize", "--target", "A", "--target", "B", "--mirror-all-targets"])
        self.assertEqual(len(o_args.target), 2)
        self.assertTrue(o_args.mirror_all_targets)
        self.assertTrue(callable(gui.launch_gui))
        self.assertTrue(callable(app_gui.main))

    def test_web_server_serves_html_and_api_state(self) -> None:
        import json
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from ui.web_server import AppState, _make_handler

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            state = AppState(base_dir=root, config_path=cfg_path)
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("Smart Organizer", html)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertIn("stats", data)
                    self.assertIn("config", data)
                    self.assertIn("hierarchy_preview", data)
            finally:
                server.shutdown()
                server.server_close()

    def test_multi_target_mirror_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t1 = root / "PrimaryHub"
            t2 = root / "BackupHub"
            t3 = root / "ClientHub"
            cfg, engine, _ = self._make_engine(
                root,
                folder_layout="fy_category_date",
                target_folders=[str(t1), str(t2), str(t3)],
                target_mode="mirror_to_all",
            )
            watch = Path(cfg.watch_folder)
            doc = watch / "gst_return.txt"
            doc.write_text("GSTR-3B return FY 2025-26", encoding="utf-8")
            self._set_mtime(doc, datetime(2026, 12, 19, 10, 0))

            engine.scan_and_organize(dry_run=False)

            rel = Path("FY 2025-26") / "Tax & GST" / "2026-12 (Dec)" / "2026-12-19" / "gst_return.txt"
            self.assertTrue((t1 / rel).exists())
            self.assertTrue((t2 / rel).exists())
            self.assertTrue((t3 / rel).exists())

            # Undo restores original AND removes both mirrored copies
            _, reverted, errors = engine.undo_last_batch()
            self.assertEqual(reverted, 3)
            self.assertEqual(errors, [])
            self.assertTrue(doc.exists())
            self.assertFalse((t1 / rel).exists())
            self.assertFalse((t2 / rel).exists())
            self.assertFalse((t3 / rel).exists())

    def test_smart_route_specific_target_folder_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_hub = root / "DefaultHub"
            dholka_hub = root / "Dholka"
            cfg, engine, _ = self._make_engine(
                root,
                folder_layout="fy_category_date",
                target_folders=[str(default_hub), str(dholka_hub)],
                target_mode="smart_route",
            )
            watch = Path(cfg.watch_folder)

            # Content mentions "Dholka" -> must route into Dholka folder (with FY/Category/Date inside!)
            doc_dholka = watch / "branch_filing.txt"
            doc_dholka.write_text("GSTR-1 invoice register for Dholka branch FY 2025-26", encoding="utf-8")
            self._set_mtime(doc_dholka, datetime(2026, 12, 19, 10, 0))

            # Unrelated blog draft -> must fall back to DefaultHub using standard rules
            doc_other = watch / "notes.txt"
            doc_other.write_text("General blog article draft about productivity.", encoding="utf-8")
            self._set_mtime(doc_other, datetime(2026, 12, 19, 11, 0))

            engine.scan_and_organize(dry_run=False)

            expected_dholka = dholka_hub / "FY 2025-26" / "Tax & GST" / "2026-12 (Dec)" / "2026-12-19" / "branch_filing.txt"
            expected_other = default_hub / "Blog & Articles" / "2026-12 (Dec)" / "2026-12-19" / "notes.txt"
            self.assertTrue(expected_dholka.exists())
            self.assertTrue(expected_other.exists())

    def test_bulk_create_named_folders_fuzzy_match_and_excel_csv_import(self) -> None:
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Test CSV import (skips header row "Folder Name")
            csv_path = root / "folders.csv"
            csv_path.write_text("Folder Name\nDholka\nGST\nAudit\nDholka\n", encoding="utf-8")
            self.assertEqual(load_folder_names_from_file(csv_path), ["Dholka", "GST", "Audit"])

            # 2. Test real .xlsx import via openpyxl
            xlsx_path = root / "folders.xlsx"
            try:
                import openpyxl  # type: ignore[import-not-found]

                wb = openpyxl.Workbook()
                ws = wb.active
                ws.append(["Folder Name"])
                ws.append(["Dholka"])
                ws.append(["Rent Bills"])
                wb.save(str(xlsx_path))
                wb.close()
            except ImportError:
                with zipfile.ZipFile(xlsx_path, "w") as zf:
                    zf.writestr(
                        "xl/sharedStrings.xml",
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<si><t>Folder Name</t></si>'
                        '<si><t>Dholka</t></si>'
                        '<si><t>Rent Bills</t></si>'
                        '</sst>',
                    )
                    zf.writestr(
                        "xl/worksheets/sheet1.xml",
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                        '<sheetData>'
                        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
                        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
                        '<row r="3"><c r="A3" t="s"><v>2</v></c></row>'
                        '</sheetData></worksheet>',
                    )
            self.assertEqual(load_folder_names_from_file(xlsx_path), ["Dholka", "Rent Bills"])

            # 3. Physically create folders in one go and verify fuzzy routing + fallback
            target_root = root / "TargetHub"
            names = load_folder_names_from_file(xlsx_path)
            created = create_named_target_folders(target_root, names)
            self.assertEqual(len(created), 2)
            self.assertTrue((target_root / "Dholka").is_dir())
            self.assertTrue((target_root / "Rent Bills").is_dir())

            cfg, engine, _ = self._make_engine(
                root,
                target_folder=str(target_root),
                target_folders=[str(target_root)],
                named_folders=names,
                target_mode="smart_route",
                folder_layout="fy_category_date",
            )
            watch = Path(cfg.watch_folder)
            # Re-bind target_folder because _make_engine overrides default if passed
            engine.cfg.target_folder = str(target_root)
            engine.cfg.target_folders = [str(target_root)]

            # Nearby/fuzzy spelling in filename ("Dholaka" -> "Dholka")
            f_fuzzy = watch / "Dholaka_receipt.txt"
            f_fuzzy.write_text("Vendor invoice FY 2025-26", encoding="utf-8")
            self._set_mtime(f_fuzzy, datetime(2026, 12, 19, 9, 0))

            # Unrelated file -> stays in TargetHub root under standard category rules
            f_other = watch / "weekend_post.txt"
            f_other.write_text("Personal blog draft about cooking.", encoding="utf-8")
            self._set_mtime(f_other, datetime(2026, 12, 19, 10, 0))

            engine.scan_and_organize(dry_run=False)

            dholka_hits = list((target_root / "Dholka").rglob("Dholaka_receipt.txt"))
            self.assertEqual(len(dholka_hits), 1)
            self.assertIn("FY 2025-26", str(dholka_hits[0]))

            blog_hits = list((target_root / "Blog & Articles").rglob("weekend_post.txt"))
            self.assertEqual(len(blog_hits), 1)

    def test_custom_multi_step_hierarchy_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "TargetHub"
            create_named_target_folders(target_root, ["Dholka", "GST"])

            # Step 1: Name (from list) -> Step 2: Financial Year -> Step 3: Document Type
            cfg, engine, _ = self._make_engine(
                root,
                target_folder=str(target_root),
                target_folders=[str(target_root)],
                named_folders=["Dholka", "GST"],
                target_mode="smart_route",
                hierarchy_levels=["named_folder", "financial_year", "document_type"],
            )
            watch = Path(cfg.watch_folder)

            f_dholka = watch / "branch_return.txt"
            f_dholka.write_text("GSTR-3B filing for Dholka branch FY 2025-26", encoding="utf-8")
            self._set_mtime(f_dholka, datetime(2026, 12, 19, 10, 0))

            f_other = watch / "travel_post.txt"
            f_other.write_text("Blog article about weekend travel", encoding="utf-8")
            self._set_mtime(f_other, datetime(2026, 12, 19, 11, 0))

            engine.scan_and_organize(dry_run=False)

            expected_dholka = target_root / "Dholka" / "FY 2025-26" / "Tax & GST" / "branch_return.txt"
            expected_other = target_root / "FY 2026-27" / "Blog & Articles" / "travel_post.txt"
            self.assertTrue(expected_dholka.exists())
            self.assertTrue(expected_other.exists())

    def test_prefer_existing_target_folders_and_unmatched_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_root = root / "TargetHub"
            # Pre-create an existing folder on disk WITHOUT adding it to named_folders
            (target_root / "Ahmedabad").mkdir(parents=True, exist_ok=True)

            cfg, engine, _ = self._make_engine(
                root,
                target_folder=str(target_root),
                target_folders=[str(target_root)],
                named_folders=[],
                prefer_existing_target_folders=True,
                hold_unmatched_for_decision=True,
                target_mode="smart_route",
                hierarchy_levels=["named_folder", "financial_year", "document_type"],
            )
            watch = Path(cfg.watch_folder)

            # Nearby typo ("Ahemdabad" -> existing "Ahmedabad") must match FIRST automatically!
            f_match = watch / "Ahemdabad_invoice.txt"
            f_match.write_text("Invoice GST summary FY 2025-26", encoding="utf-8")
            self._set_mtime(f_match, datetime(2026, 12, 19, 9, 0))

            # Unmatched file must be HELD untouched (SKIP_UNMATCHED)
            f_unmatched = watch / "mystery_file.txt"
            f_unmatched.write_text("Random notes with no matching folder name", encoding="utf-8")
            self._set_mtime(f_unmatched, datetime(2026, 12, 19, 10, 0))

            # Second unmatched file to test placing openly in target root
            f_open = watch / "loose_note.txt"
            f_open.write_text("Another note to place openly", encoding="utf-8")
            self._set_mtime(f_open, datetime(2026, 12, 19, 11, 0))

            _, results = engine.scan_and_organize(dry_run=False)
            actions = {r.source.name: r.action for r in results}
            self.assertEqual(actions["Ahemdabad_invoice.txt"], ActionType.ORGANIZE)
            self.assertEqual(actions["mystery_file.txt"], ActionType.SKIP_UNMATCHED)
            self.assertEqual(actions["loose_note.txt"], ActionType.SKIP_UNMATCHED)

            # Existing folder got the matched file with FY + DocType inside it!
            self.assertTrue(
                (target_root / "Ahmedabad" / "FY 2025-26" / "Invoices & Bills" / "Ahemdabad_invoice.txt").exists()
            )
            # Held unmatched files stay untouched until user directs
            self.assertTrue(f_unmatched.exists())
            self.assertTrue(f_open.exists())

            # Decision A: Route mystery_file.txt to user-chosen single folder "ReviewLater"
            _, routed = engine.route_files_to_folder([f_unmatched], "ReviewLater")
            self.assertEqual(len(routed), 1)
            self.assertEqual(routed[0].action, ActionType.ORGANIZE)
            self.assertTrue((target_root / "ReviewLater" / "FY 2026-27" / "Study & Notes" / "mystery_file.txt").exists())

            # Decision B: Place loose_note.txt openly at target root (no subfolder)
            engine.place_files_openly_in_target([f_open])
            self.assertTrue((target_root / "loose_note.txt").exists())

    def test_in_place_same_source_and_target_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            same_dir = root / "AllInOneFolder"
            same_dir.mkdir(parents=True, exist_ok=True)
            # Pre-create an existing folder inside the same directory with an already-organized file
            existing_sub = same_dir / "Dholka"
            existing_sub.mkdir()
            already_there = existing_sub / "old_record.txt"
            already_there.write_text("Existing organized file", encoding="utf-8")

            cfg, engine, _ = self._make_engine(
                root,
                watch_folder=str(same_dir),
                source_folders=[str(same_dir)],
                target_folder=str(same_dir),
                target_folders=[str(same_dir)],
                prefer_existing_target_folders=True,
                target_mode="smart_route",
                hierarchy_levels=["named_folder", "financial_year", "document_type"],
            )

            # Loose files sitting directly at root of same_dir MUST be organized into subfolders!
            loose_match = same_dir / "Dholaka_bill.txt"
            loose_match.write_text("Vendor invoice FY 2025-26", encoding="utf-8")
            self._set_mtime(loose_match, datetime(2026, 12, 19, 9, 0))

            loose_other = same_dir / "gst_filing.txt"
            loose_other.write_text("GSTR-1 return FY 2025-26", encoding="utf-8")
            self._set_mtime(loose_other, datetime(2026, 12, 19, 10, 0))

            engine.scan_and_organize(sources=[same_dir], dry_run=False)

            # Already-organized file inside Dholka/ stays untouched
            self.assertTrue(already_there.exists())
            # Loose files routed cleanly into their respective subfolders inside same_dir
            self.assertFalse(loose_match.exists())
            self.assertFalse(loose_other.exists())
            self.assertTrue((same_dir / "Dholka" / "FY 2025-26" / "Invoices & Bills" / "Dholaka_bill.txt").exists())
            self.assertTrue((same_dir / "FY 2025-26" / "Tax & GST" / "gst_filing.txt").exists())

    def test_search_exact_fuzzy_content_and_collect_with_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, engine, _ = self._make_engine(root, folder_layout="fy_category_date")
            watch = Path(cfg.watch_folder)
            collect_root = root / "ClientHub"

            # 1. Exact filename match
            f_exact = watch / "Dholka_Tax_Summary.txt"
            f_exact.write_text("Annual GST report for FY 2025-26", encoding="utf-8")
            self._set_mtime(f_exact, datetime(2026, 5, 10, 11, 30))

            # 2. Nearby / fuzzy filename match ("Dholaka" vs "Dholka")
            f_fuzzy = watch / "Dholaka_bill.txt"
            f_fuzzy.write_text("Vendor invoice for local transport", encoding="utf-8")
            self._set_mtime(f_fuzzy, datetime(2026, 12, 19, 10, 0))

            # 3. Unrelated filename, match INSIDE document content
            f_content = watch / "scan_0099.txt"
            f_content.write_text("Property audit notes prepared at Dholka branch for AY 2026-27.", encoding="utf-8")
            self._set_mtime(f_content, datetime(2026, 12, 19, 12, 0))

            # 4. Non-matching file (should NOT be returned)
            f_other = watch / "Mumbai_notes.txt"
            f_other.write_text("Unrelated conference notes from Mumbai.", encoding="utf-8")

            matches = search_files(
                cfg,
                SearchParams(
                    query="Dholka",
                    sources=[watch],
                    recursive=True,
                    search_filename=True,
                    search_content=True,
                    fuzzy=True,
                ),
            )
            names = {m.path.name for m in matches}
            self.assertEqual(names, {"Dholka_Tax_Summary.txt", "Dholaka_bill.txt", "scan_0099.txt"})
            match_types = {m.path.name: m.match_type for m in matches}
            self.assertEqual(match_types["Dholka_Tax_Summary.txt"], "name_exact")
            self.assertEqual(match_types["Dholaka_bill.txt"], "name_fuzzy")
            self.assertEqual(match_types["scan_0099.txt"], "content_exact")

            # Collect into custom destination organized by Keyword + FY + Category + Date + Timestamp prefix
            c_params = CollectParams(
                query_label="Dholka",
                target_folder=collect_root,
                group_by_keyword=True,
                include_fy=True,
                include_category=True,
                date_folder_format="month",
                prefix_timestamp=True,
                copy_only=False,
            )
            _, outcomes = collect_matches(engine, matches, c_params, dry_run=False)
            self.assertEqual(len(outcomes), 3)
            for o in outcomes:
                self.assertEqual(o.action, "MOVED")
                self.assertTrue(o.destination.exists())
                self.assertIn("Dholka", str(o.destination))

            # FY detected from text (AY 2026-27 -> FY 2025-26) should be honored
            scan_dest = [o.destination for o in outcomes if "scan_0099" in o.destination.name][0]
            self.assertIn("FY 2025-26", str(scan_dest))

            # Undo restores all 3 snatched files back to Downloads
            _, reverted, errors = engine.undo_last_batch()
            self.assertEqual(reverted, 3)
            self.assertEqual(errors, [])
            self.assertTrue(f_exact.exists())
            self.assertTrue(f_fuzzy.exists())
            self.assertTrue(f_content.exists())


if __name__ == "__main__":
    unittest.main()
