"""Folder auto-watcher with debounce & zero-dependency fallback.

Uses `watchdog` when installed for instant OS events, and falls back seamlessly
to a lightweight polling watcher so the app runs offline with standard library only.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from threading import Event
from typing import Callable

from core.contracts import AppConfig
from modules.organizer.rules import should_ignore_file

logger = logging.getLogger(__name__)


def is_file_stable(path: Path, wait_seconds: float) -> bool:
    """Verify the file stopped changing size and can be opened for reading."""
    try:
        if not path.exists() or not path.is_file():
            return False
        first_size = path.stat().st_size
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        if not path.exists():
            return False
        second_size = path.stat().st_size
        if first_size != second_size:
            return False
        with path.open("rb"):
            pass
        return True
    except OSError:
        return False


class FolderWatcher:
    def __init__(
        self,
        cfg: AppConfig,
        on_file_ready: Callable[[Path], None],
    ) -> None:
        self.cfg = cfg
        self.on_file_ready = on_file_ready
        self._stop_event = Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _is_inside_excluded_dir(self, path: Path) -> bool:
        resolved = path.resolve()
        watch_dir = self.cfg.resolved_watch_folder()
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

        for target_root in self.cfg.resolved_target_folders():
            try:
                resolved.relative_to(target_root)
            except ValueError:
                continue
            # Allow watching loose files dropped directly in target when watch == target
            if watch_dir == target_root and resolved.parent == target_root:
                return False
            return True
        return False

    def _iter_candidates(self) -> list[Path]:
        watch_dir = self.cfg.resolved_watch_folder()
        if not watch_dir.exists():
            return []
        iterator = watch_dir.rglob("*") if self.cfg.recursive_scan else watch_dir.iterdir()
        files: list[Path] = []
        for entry in iterator:
            if not entry.is_file():
                continue
            if self._is_inside_excluded_dir(entry):
                continue
            ignored, _ = should_ignore_file(entry, self.cfg)
            if ignored:
                continue
            files.append(entry)
        return files

    def watch_forever(self) -> None:
        watch_dir = self.cfg.resolved_watch_folder()
        watch_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Auto-watching folder: %s", watch_dir)

        try:
            self._watch_with_watchdog(watch_dir)
        except ImportError:
            logger.info("Using built-in offline polling watcher (interval=%.1fs).", self.cfg.poll_interval_seconds)
            self._watch_with_polling()

    def _watch_with_polling(self) -> None:
        while not self._stop_event.is_set():
            for file_path in self._iter_candidates():
                if self._stop_event.is_set():
                    break
                if is_file_stable(file_path, self.cfg.debounce_seconds):
                    try:
                        self.on_file_ready(file_path)
                    except Exception:
                        logger.exception("Error processing watched file %s", file_path)
            self._stop_event.wait(self.cfg.poll_interval_seconds)

    def _watch_with_watchdog(self, watch_dir: Path) -> None:
        from watchdog.events import FileSystemEventHandler  # type: ignore[import-not-found]
        from watchdog.observers import Observer  # type: ignore[import-not-found]

        watcher = self

        class _Handler(FileSystemEventHandler):
            def _handle(self, raw_path: str | bytes) -> None:
                path = Path(raw_path.decode() if isinstance(raw_path, bytes) else raw_path)
                if not path.is_file() or watcher._is_inside_excluded_dir(path):
                    return
                ignored, _ = should_ignore_file(path, watcher.cfg)
                if ignored:
                    return
                if is_file_stable(path, watcher.cfg.debounce_seconds):
                    watcher.on_file_ready(path)

            def on_created(self, event) -> None:  # type: ignore[override]
                if not event.is_directory:
                    self._handle(event.src_path)

            def on_moved(self, event) -> None:  # type: ignore[override]
                if not event.is_directory:
                    self._handle(event.dest_path)

        observer = Observer()
        observer.schedule(_Handler(), str(watch_dir), recursive=self.cfg.recursive_scan)
        observer.start()
        logger.info("Using watchdog OS event watcher.")
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.5)
        finally:
            observer.stop()
            observer.join()
