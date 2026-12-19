"""Offline document reader, category classifier, and Financial Year text detector.

Works purely locally using Python standard library for plain text, markdown,
CSV, JSON, HTML, XML, and DOCX (via zipfile + XML). Uses `pypdf` automatically
if installed for PDF text extraction; otherwise classifies PDFs from filename.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from core.contracts import AppConfig, DocumentClassification

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".log",
    ".rtf",
    ".ini",
    ".yaml",
    ".yml",
    ".toml",
}

# Match explicit Financial Year expressions like: "FY 2025-26", "F.Y. 2025-2026", "FY25-26"
_FY_PATTERN = re.compile(
    r"\b(?:f\.?\s*y\.?)\s*[:\-]?\s*(20\d{2}|\d{2})\s*[-/–]\s*(20\d{2}|\d{2})\b",
    re.IGNORECASE,
)
# Match Assessment Year expressions like "AY 2026-27" -> corresponds to FY 2025-26
_AY_PATTERN = re.compile(
    r"\b(?:a\.?\s*y\.?)\s*[:\-]?\s*(20\d{2}|\d{2})\s*[-/–]\s*(20\d{2}|\d{2})\b",
    re.IGNORECASE,
)
# Match standalone consecutive year span like "2025-26" or "2025-2026"
_SPAN_PATTERN = re.compile(r"\b(20\d{2})\s*[-/–]\s*(20\d{2}|\d{2})\b")


def _normalize_fy_label(start_raw: str, end_raw: str) -> str | None:
    start_year = int(start_raw) if len(start_raw) == 4 else 2000 + int(start_raw)
    end_year = int(end_raw) if len(end_raw) == 4 else 2000 + int(end_raw)
    if end_year != start_year + 1:
        return None
    if not (1990 <= start_year <= 2099):
        return None
    return f"FY {start_year}-{str(end_year)[-2:]}"


def detect_financial_year_in_text(text: str) -> str | None:
    if not text:
        return None

    m = _FY_PATTERN.search(text)
    if m:
        label = _normalize_fy_label(m.group(1), m.group(2))
        if label:
            return label

    m = _AY_PATTERN.search(text)
    if m:
        ay_start = int(m.group(1)) if len(m.group(1)) == 4 else 2000 + int(m.group(1))
        fy_start = ay_start - 1
        return f"FY {fy_start}-{str(ay_start)[-2:]}"

    m = _SPAN_PATTERN.search(text)
    if m:
        label = _normalize_fy_label(m.group(1), m.group(2))
        if label:
            return label

    return None


def _extract_docx_text(path: Path, max_chars: int = 8000) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            raw = zf.read("word/document.xml")
        root = ET.fromstring(raw)
        texts = [el.text for el in root.iter() if el.tag.endswith("}t") and el.text]
        return " ".join(texts)[:max_chars]
    except Exception:
        return ""


def _extract_pdf_text(path: Path, max_chars: int = 8000) -> str:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return ""
    try:
        reader = PdfReader(str(path))
        chunks: list[str] = []
        total = 0
        for page in reader.pages[:5]:
            t = page.extract_text() or ""
            chunks.append(t)
            total += len(t)
            if total >= max_chars:
                break
        return "\n".join(chunks)[:max_chars]
    except Exception:
        return ""


def extract_text_offline(path: Path, max_bytes: int = 262_144) -> str:
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTENSIONS:
        try:
            with path.open("rb") as f:
                raw = f.read(max_bytes)
            return raw.decode("utf-8", errors="ignore")
        except OSError:
            return ""
    if suffix == ".docx":
        return _extract_docx_text(path)
    if suffix == ".pdf":
        return _extract_pdf_text(path)
    return ""


class DocumentClassifier:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def classify(self, path: Path) -> DocumentClassification:
        name_lower = path.stem.lower()
        suffix = path.suffix.lower()
        body_text = ""

        if self.cfg.detect_content_categories:
            body_text = extract_text_offline(path, self.cfg.max_text_read_bytes)

        combined_lower = f"{name_lower}\n{body_text.lower()}"

        # 1. Explicit user name_keywords override takes highest priority
        for keyword, folder_name in self.cfg.name_keywords.items():
            if keyword.lower() in name_lower:
                detected_fy = detect_financial_year_in_text(combined_lower)
                return DocumentClassification(
                    category=folder_name,
                    is_financial_related=detected_fy is not None,
                    detected_fy=detected_fy,
                    confidence=1.0,
                    reason=f"Matched custom keyword '{keyword}'",
                    text_sample=body_text[:120].strip(),
                )

        # 2. Score configured category rules (keywords in filename weighted higher than body)
        best_category: str | None = None
        best_score = 0.0
        best_reason = ""
        best_financial = False

        for category, rule in self.cfg.category_rules.items():
            keywords: list[str] = [k.lower() for k in rule.get("keywords", [])]
            extensions: list[str] = [e.lower() for e in rule.get("extensions", [])]
            is_fin_cat = bool(rule.get("financial", False))

            score = 0.0
            hits: list[str] = []

            for kw in keywords:
                if kw in name_lower:
                    score += 3.0
                    hits.append(f"name:{kw}")
                elif kw in combined_lower:
                    score += 1.5
                    hits.append(f"content:{kw}")

            if suffix in extensions:
                score += 1.0
                hits.append(f"ext:{suffix}")

            if score > best_score:
                best_score = score
                best_category = category
                best_financial = is_fin_cat
                best_reason = ", ".join(hits[:3])

        detected_fy = detect_financial_year_in_text(f"{path.name}\n{body_text}")
        is_financial = best_financial or (detected_fy is not None)

        if best_category is not None:
            confidence = min(1.0, best_score / 4.5)
            return DocumentClassification(
                category=best_category,
                is_financial_related=is_financial,
                detected_fy=detected_fy,
                confidence=round(confidence, 2),
                reason=f"Matched {best_category} ({best_reason})",
                text_sample=body_text[:120].strip(),
            )

        return DocumentClassification(
            category=self.cfg.default_category,
            is_financial_related=is_financial,
            detected_fy=detected_fy,
            confidence=0.0,
            reason="No specific category rule matched",
            text_sample=body_text[:120].strip(),
        )
