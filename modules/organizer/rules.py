"""Financial Year, Category, and Date-based folder organization rules."""

from __future__ import annotations

import csv
import re
import zipfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from core.contracts import AppConfig


def sanitize_folder_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]+', "_", name).strip().strip(".")


def parse_folder_name_list(raw: str) -> list[str]:
    """Parse folder names separated by commas and/or newlines, preserving order."""
    names: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,\r\n]+", raw):
        cleaned = sanitize_folder_name(part)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            names.append(cleaned)
    return names


_HEADER_WORDS = {"folder", "folder name", "folder_name", "folders", "name", "directory", "target folder"}


def _read_xlsx_first_column(path: Path) -> list[str]:
    """Read non-empty cells from an .xlsx workbook (uses openpyxl if installed, else stdlib XML)."""
    try:
        import openpyxl  # type: ignore[import-not-found]

        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            ws = wb.active
            values: list[str] = []
            for row in ws.iter_rows(values_only=True):
                if row and row[0] is not None:
                    s = str(row[0]).strip()
                    if s:
                        values.append(s)
            return values
        finally:
            wb.close()
    except ImportError:
        pass

    # Pure standard-library .xlsx fallback (zero external dependencies)
    with zipfile.ZipFile(path) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                if si.tag.endswith("}si"):
                    parts = [el.text or "" for el in si.iter() if el.tag.endswith("}t")]
                    shared.append("".join(parts))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                return []
            sheet_name = sheets[0]

        s_root = ET.fromstring(zf.read(sheet_name))
        values = []
        for row in s_root.iter():
            if not row.tag.endswith("}row"):
                continue
            for cell in row:
                if not cell.tag.endswith("}c"):
                    continue
                ref = cell.attrib.get("r", "")
                col_letters = "".join(ch for ch in ref if ch.isalpha())
                if col_letters and col_letters != "A":
                    continue
                cell_type = cell.attrib.get("t", "")
                if cell_type == "inlineStr":
                    txt = "".join(el.text or "" for el in cell.iter() if el.tag.endswith("}t")).strip()
                    if txt:
                        values.append(txt)
                else:
                    v_el = next((el for el in cell if el.tag.endswith("}v")), None)
                    if v_el is not None and v_el.text is not None:
                        raw_val = v_el.text.strip()
                        if cell_type == "s":
                            idx = int(raw_val)
                            if 0 <= idx < len(shared):
                                txt = shared[idx].strip()
                                if txt:
                                    values.append(txt)
                        elif raw_val:
                            values.append(raw_val)
                break  # Only first column
        return values


def load_folder_names_from_file(path: Path) -> list[str]:
    """Load folder names from an Excel (.xlsx), CSV (.csv), or text (.txt) file."""
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Folder list file not found: {p}")

    suffix = p.suffix.lower()
    raw_items: list[str] = []

    if suffix == ".xlsx":
        raw_items = _read_xlsx_first_column(p)
    elif suffix in {".csv", ".tsv"}:
        delim = "\t" if suffix == ".tsv" else ","
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, delimiter=delim)
            for row in reader:
                if row and row[0].strip():
                    raw_items.append(row[0].strip())
    elif suffix == ".txt":
        with p.open("r", encoding="utf-8-sig") as f:
            raw_items = [line.strip() for line in f if line.strip()]
    else:
        raise ValueError(
            f"Unsupported file format '{suffix}'. Use .xlsx, .csv, .tsv, or .txt."
        )

    # Skip a typical header row like "Folder Name" in row 1
    if raw_items and raw_items[0].strip().lower() in _HEADER_WORDS:
        raw_items = raw_items[1:]

    return parse_folder_name_list("\n".join(raw_items))


def create_named_target_folders(target_root: Path, folder_names: list[str]) -> list[Path]:
    """Physically create all specified named folders inside target_root in one go."""
    root = target_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for raw_name in folder_names:
        cleaned = sanitize_folder_name(raw_name)
        if not cleaned:
            continue
        folder_path = root / cleaned
        folder_path.mkdir(parents=True, exist_ok=True)
        created.append(folder_path)
    return created


def compute_financial_year(dt: datetime, fy_start_month: int = 4) -> str:
    """Return financial year label such as 'FY 2026-27'.

    With fy_start_month=4 (Indian Financial Year):
    - 2026-03-31 -> 'FY 2025-26'
    - 2026-04-01 -> 'FY 2026-27'
    - 2026-12-19 -> 'FY 2026-27'
    """
    if fy_start_month == 1:
        return f"FY {dt.year}"
    if dt.month >= fy_start_month:
        start_year = dt.year
        end_year = dt.year + 1
    else:
        start_year = dt.year - 1
        end_year = dt.year
    return f"FY {start_year}-{str(end_year)[-2:]}"


def get_reference_date(path: Path, date_source: str = "modified") -> datetime:
    stat = path.stat()
    if date_source == "created":
        return datetime.fromtimestamp(stat.st_ctime)
    return datetime.fromtimestamp(stat.st_mtime)


def should_ignore_file(path: Path, cfg: AppConfig) -> tuple[bool, str]:
    name_lower = path.name.lower()
    if name_lower in cfg.ignore_filenames:
        return True, f"Ignored system file '{path.name}'"
    if path.suffix.lower() in cfg.ignore_extensions:
        return True, f"Ignored temporary extension '{path.suffix}'"
    return False, ""


def _date_parts(dt: datetime, date_folder_format: str) -> list[str]:
    if date_folder_format == "month":
        return [dt.strftime("%Y-%m (%b)")]
    if date_folder_format == "month_day":
        return [dt.strftime("%Y-%m (%b)"), dt.strftime("%Y-%m-%d")]
    return [dt.strftime("%Y-%m-%d")]


def build_hierarchy_destination(
    source: Path,
    target_root: Path,
    levels: list[str],
    ref_date: datetime,
    fy_label: str,
    category: str,
    matched_folder_name: str | None = None,
    prefix_timestamp: bool = False,
) -> Path:
    """Build destination path from an ordered multi-step hierarchy pipeline.

    Supported level tokens:
      - 'named_folder'   : Matched folder from user's list (omitted if no match)
      - 'financial_year' : e.g. 'FY 2025-26'
      - 'calendar_year'  : e.g. '2026'
      - 'month'          : e.g. '2026-12 (Dec)'
      - 'date'           : e.g. '2026-12-19'
      - 'document_type'  : e.g. 'Tax & GST', 'Blog & Articles'
      - 'extension'      : e.g. 'PDF', 'XLSX', 'DOCX'
    """
    parts: list[str] = []
    for raw_level in levels:
        lvl = raw_level.strip().lower()
        if not lvl or lvl == "none":
            continue
        if lvl == "named_folder":
            if matched_folder_name:
                parts.append(sanitize_folder_name(matched_folder_name))
        elif lvl == "financial_year":
            parts.append(fy_label)
        elif lvl == "calendar_year":
            parts.append(str(ref_date.year))
        elif lvl == "month":
            parts.append(ref_date.strftime("%Y-%m (%b)"))
        elif lvl == "date":
            parts.append(ref_date.strftime("%Y-%m-%d"))
        elif lvl == "document_type":
            parts.append(sanitize_folder_name(category))
        elif lvl == "extension":
            ext = source.suffix.lstrip(".").upper() or "NO_EXT"
            parts.append(ext)

    filename = source.name
    if prefix_timestamp:
        stamp = ref_date.strftime("%Y-%m-%d_%H%M%S_")
        if not filename.startswith(stamp[:10]):
            filename = f"{stamp}{filename}"

    return target_root.expanduser().resolve().joinpath(*parts) / filename


def preview_hierarchy_example(target_root: Path, levels: list[str]) -> str:
    """Return a readable live path preview for the GUI hierarchy builder."""
    sample = Path("invoice.pdf")
    demo = build_hierarchy_destination(
        source=sample,
        target_root=target_root,
        levels=levels,
        ref_date=datetime(2026, 12, 19, 10, 30),
        fy_label="FY 2026-27",
        category="Tax & GST",
        matched_folder_name="Dholka",
    )
    return str(demo)


class FinancialYearOrganizer:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def build_destination(
        self,
        source: Path,
        ref_date: datetime | None = None,
        category: str | None = None,
        is_financial_related: bool = True,
        detected_fy: str | None = None,
        target_root_override: Path | None = None,
    ) -> tuple[Path, str | None]:
        """Compute destination path honoring folder_layout, category, and FY relevance."""
        dt = ref_date or get_reference_date(source, self.cfg.date_source)
        fy_label = detected_fy or compute_financial_year(dt, self.cfg.fy_start_month)
        cat_label = (category or self.cfg.default_category).strip()
        target_root = (target_root_override or self.cfg.resolved_target_folder()).expanduser().resolve()
        date_segs = _date_parts(dt, self.cfg.date_folder_format)

        layout = self.cfg.folder_layout
        if layout == "fy_date":
            parts = [fy_label, *date_segs]
            used_fy: str | None = fy_label
        elif layout == "category_fy_date":
            if is_financial_related:
                parts = [cat_label, fy_label, *date_segs]
                used_fy = fy_label
            else:
                parts = [cat_label, *date_segs]
                used_fy = None
        else:  # "fy_category_date"
            if is_financial_related:
                parts = [fy_label, cat_label, *date_segs]
                used_fy = fy_label
            else:
                parts = [cat_label, *date_segs]
                used_fy = None

        filename = source.name
        if self.cfg.prefix_timestamp_on_name:
            stamp = dt.strftime("%Y-%m-%d_%H%M%S_")
            if not filename.startswith(stamp[:10]):
                filename = f"{stamp}{filename}"

        return target_root.joinpath(*parts) / filename, used_fy

    def build_duplicate_destination(
        self,
        source: Path,
        ref_date: datetime | None = None,
        category: str | None = None,
        is_financial_related: bool = True,
        detected_fy: str | None = None,
    ) -> tuple[Path, str | None]:
        dt = ref_date or get_reference_date(source, self.cfg.date_source)
        fy_label = detected_fy or compute_financial_year(dt, self.cfg.fy_start_month)
        dup_root = self.cfg.resolved_duplicates_folder()
        if is_financial_related or self.cfg.folder_layout == "fy_date":
            return dup_root / fy_label / source.name, fy_label
        cat_label = (category or self.cfg.default_category).strip()
        return dup_root / cat_label / source.name, None

    def build_version_archive_destination(
        self,
        existing_file: Path,
        fy_label: str | None = None,
        category: str | None = None,
    ) -> Path:
        arch_root = self.cfg.resolved_versions_archive_folder()
        bucket = fy_label or (category or self.cfg.default_category)
        stamp = datetime.fromtimestamp(existing_file.stat().st_mtime).strftime("%Y%m%d_%H%M%S")
        archived_name = f"{existing_file.stem}_old_{stamp}{existing_file.suffix}"
        return arch_root / bucket / archived_name
