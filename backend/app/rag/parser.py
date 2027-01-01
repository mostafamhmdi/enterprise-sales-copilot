from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re

from app.config import get_settings


_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_DATE_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")


@dataclass(frozen=True)
class KnowledgeDoc:
    doc_id: str
    title: str
    valid_from: date | None
    valid_to: date | None
    is_archived: bool
    content: str
    source_file: str

    def is_valid_on(self, target_date: date) -> bool:
        """بررسی اعتبار سند در یک تاریخ مشخص."""
        if self.valid_from is not None and target_date < self.valid_from:
            return False
        if self.valid_to is not None and target_date > self.valid_to:
            return False
        return True

    def validity_label(self) -> str:
        """برچسب خوانای بازه اعتبار برای نمایش در پاسخ و Trace."""
        if self.valid_from and self.valid_to:
            return f"از {self.valid_from.isoformat()} تا {self.valid_to.isoformat()}"
        if self.valid_from:
            return f"از {self.valid_from.isoformat()} تاکنون"
        return "نامشخص"


def normalize_digits(text: str) -> str:
    return text.translate(_DIGIT_MAP)


def parse_markdown_doc(file_path: Path) -> KnowledgeDoc:
    """خواندن یک فایل .md از پوشه knowledge و استخراج شناسه، عنوان و بازه اعتبار."""
    raw = file_path.read_text(encoding="utf-8").strip()
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    header = lines[0].lstrip("#").strip() if lines else file_path.stem
    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""

    parts = [p.strip() for p in header.split("|")]
    doc_id = parts[0] if len(parts) >= 1 else file_path.stem
    title = parts[1] if len(parts) >= 2 else ""
    validity_part = parts[2] if len(parts) >= 3 else header

    # استخراج تاریخ‌ها (پس از تبدیل ارقام فارسی به انگلیسی)
    normalized_validity = normalize_digits(validity_part)
    found_dates = [
        date(int(y), int(m), int(d))
        for y, m, d in _DATE_RE.findall(normalized_validity)
    ]
    valid_from = found_dates[0] if len(found_dates) >= 1 else None
    valid_to = found_dates[1] if len(found_dates) >= 2 else None

    is_archived = ("بایگانی" in title) or ("از اعتبار خارج" in body)

    return KnowledgeDoc(
        doc_id=doc_id,
        title=title,
        valid_from=valid_from,
        valid_to=valid_to,
        is_archived=is_archived,
        content=body,
        source_file=file_path.name,
    )


def load_knowledge_docs(knowledge_dir: Path | str | None = None) -> list[KnowledgeDoc]:
    """بارگذاری و پارس کردن همه فایل‌های .md در پوشه knowledge."""
    base_dir = Path(knowledge_dir) if knowledge_dir is not None else get_settings().knowledge_dir
    if not base_dir.exists():
        raise FileNotFoundError(f"پوشه دانش یافت نشد: {base_dir}")

    docs = [parse_markdown_doc(p) for p in sorted(base_dir.glob("*.md"))]
    return docs