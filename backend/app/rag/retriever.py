from collections import Counter
from datetime import date
from functools import lru_cache
import math
from pathlib import Path
import re

from app.config import get_settings
from app.rag.parser import KnowledgeDoc, load_knowledge_docs, normalize_digits

# استانداردسازی حروف عربی/فارسی
_CHAR_NORM = str.maketrans({
    "ي": "ی",
    "ك": "ک",
    "ة": "ه",
    "أ": "ا",
    "إ": "ا",
    "آ": "ا",
    "ئ": "ی",
    "ؤ": "و",
    "\u200c": " ",  # تبدیل نیم‌فاصله به فاصله
})

# کلمات پرتکرار بی‌اثر در جستجو
_STOPWORDS = {
    "از", "در", "به", "با", "برای", "که", "است", "بود", "هست", "این", "ان",
    "یک", "هر", "بر", "تا", "یا", "و", "را", "شد", "شود", "می", "های", "ها",
    "چیست", "چقدر", "چگونه", "چطور", "ایا", "کدام", "چرا", "امروز", "سال",
    "مورد", "نظر", "باید", "فقط", "نباید", "اگر", "نیز", "هم", "روی", "توی",
}

# نگاشت مترادف‌های رایج گفت‌وگوی فروش به واژگان رسمی اسناد
_SYNONYMS = {
    "بدهی": "مطالبات",
    "معوقات": "معوق",
    "تاخیر": "تاخیر",
    "لغو": "ابطال",
    "کنسل": "ابطال",
    "پروفورما": "پیش فاکتور",
    "کاربر": "کاربران",
    "gold": "طلایی",
    "standard": "عادی",
    "معمولی": "عادی",
    "قانون": "سیاست",
    "مقررات": "سیاست",
}

_DOC_ID_RE = re.compile(r"\b[a-z]{2,4}-\d{2}\b")
_NON_WORD_RE = re.compile(r"[^\w\s-]", flags=re.UNICODE)
_YEAR_RE = re.compile(r"\b(202[0-9])\b")
_COMPARE_HINTS = ("مقایسه", "تفاوت", "تغییر", "فرق", "نسبت به", "قبلا", "قبلی")
_TODAY_HINTS = ("امروز", "فعلی", "الان", "اکنون", "جاری", "2026")


def _extract_features(text: str) -> Counter[str]:
    """نرمال‌سازی متن فارسی و تولید ویژگی‌های کلمه‌ای + 4-gram برای پوشش تغییرات صرفی."""
    cleaned = normalize_digits(text).lower().translate(_CHAR_NORM)

    # حفظ شناسه‌های سند مثل fin-01 و sal-02 پیش از حذف خط تیره
    doc_ids = _DOC_ID_RE.findall(cleaned)
    cleaned = _NON_WORD_RE.sub(" ", cleaned).replace("-", " ")

    # اعمال مترادف‌ها (برخی چندکلمه‌ای هستند مثل پیش فاکتور)
    raw_tokens = cleaned.split()
    tokens: list[str] = []
    for tok in raw_tokens:
        mapped = _SYNONYMS.get(tok, tok)
        for sub in mapped.split():
            if len(sub) >= 2 and sub not in _STOPWORDS:
                tokens.append(sub)

    features: Counter[str] = Counter()
    for did in doc_ids:
        features[f"id:{did}"] += 3.0  # وزن بالا در صورت اشاره مستقیم به شناسه سند

    for tok in tokens:
        features[f"w:{tok}"] += 1.0
        # 4-gram برای تطبیق کلمات هم‌ریشه مثل «مشتری/مشتریان» یا «تخفیف/تخفیفات»
        if len(tok) >= 4:
            for i in range(len(tok) - 3):
                features[f"g:{tok[i:i+4]}"] += 0.35

    return features


def _infer_temporal_scope(
    query: str,
    target_date: date | None,
    include_history: bool,
    as_of_date: date,
) -> tuple[date | None, bool]:
    """تشخیص خودکار بازه زمانی از متن پرسش در صورتی که تاریخ صریح ارسال نشده باشد."""
    if include_history:
        return None, True
    if target_date is not None:
        return target_date, False

    norm_q = normalize_digits(query).lower().translate(_CHAR_NORM)
    years = sorted({int(y) for y in _YEAR_RE.findall(norm_q)})
    wants_compare = any(h in norm_q for h in _COMPARE_HINTS)
    mentions_today = any(h in norm_q for h in _TODAY_HINTS)

    # اگر هم به سال گذشته (مثلاً ۲۰۲۵) اشاره شده و هم به امروز/مقایسه، همه نسخه‌ها برگردند
    if len(years) > 1 or (years and (wants_compare or (2025 in years and mentions_today))):
        return None, True

    # اگر فقط درباره یک سال تاریخی مشخص (مثلاً ۲۰۲۵) پرسیده شده
    if len(years) == 1 and years[0] != as_of_date.year:
        return date(years[0], 6, 15), False

    # حالت پیش‌فرض: اسناد معتبر در تاریخ مبنای سیستم (2026-12-31)
    return as_of_date, False


class KnowledgeRetriever:
    def __init__(self, docs: list[KnowledgeDoc]) -> None:
        self.docs = docs
        self._doc_vectors: list[dict[str, float]] = []
        self._doc_norms: list[float] = []
        self._idf: dict[str, float] = {}
        self._build_index()

    def _build_index(self) -> None:
        raw_features: list[Counter[str]] = []
        df: Counter[str] = Counter()

        for doc in self.docs:
            full_text = f"{doc.doc_id} {doc.title} {doc.content}"
            feats = _extract_features(full_text)
            raw_features.append(feats)
            for key in feats:
                df[key] += 1

        n_docs = len(self.docs)
        self._idf = {
            key: math.log((n_docs + 1) / (freq + 1)) + 1.0
            for key, freq in df.items()
        }

        for feats in raw_features:
            vec = {k: v * self._idf[k] for k, v in feats.items()}
            norm = math.sqrt(sum(val * val for val in vec.values())) or 1.0
            self._doc_vectors.append(vec)
            self._doc_norms.append(norm)

    def _score(self, query_vec: dict[str, float], query_norm: float, doc_idx: int) -> float:
        doc_vec = self._doc_vectors[doc_idx]
        dot = sum(val * doc_vec[k] for k, val in query_vec.items() if k in doc_vec)
        return dot / (query_norm * self._doc_norms[doc_idx])

    def search(
        self,
        query: str,
        target_date: date | None = None,
        include_history: bool = False,
        top_k: int = 3,
        min_score: float = 0.08,
    ) -> dict:
        as_of_date = get_settings().as_of_date
        effective_date, effective_history = _infer_temporal_scope(
            query=query,
            target_date=target_date,
            include_history=include_history,
            as_of_date=as_of_date,
        )

        q_feats = _extract_features(query)
        q_vec = {k: v * self._idf[k] for k, v in q_feats.items() if k in self._idf}
        q_norm = math.sqrt(sum(val * val for val in q_vec.values()))

        scored: list[tuple[float, KnowledgeDoc]] = []
        if q_norm > 0:
            for idx, doc in enumerate(self.docs):
                # اعمال فیلتر زمانی پیش از امتیازدهی نهایی
                if not effective_history and effective_date is not None:
                    if not doc.is_valid_on(effective_date):
                        continue

                score = self._score(q_vec, q_norm, idx)
                if score >= min_score:
                    scored.append((score, doc))

        scored.sort(key=lambda item: (-item[0], item[1].doc_id))
        top_matches = scored[:top_k]

        if not top_matches:
            return {
                "status": "no_relevant_docs",
                "query": query,
                "effective_date": effective_date.isoformat() if effective_date else None,
                "include_history": effective_history,
                "count": 0,
                "documents": [],
                "message": "سند مرتبط و معتبری در پایگاه دانش شرکت برای پاسخ به این پرسش یافت نشد.",
            }

        return {
            "status": "ok",
            "query": query,
            "effective_date": effective_date.isoformat() if effective_date else None,
            "include_history": effective_history,
            "count": len(top_matches),
            "documents": [
                {
                    "doc_id": doc.doc_id,
                    "title": doc.title,
                    "validity": doc.validity_label(),
                    "valid_from": doc.valid_from.isoformat() if doc.valid_from else None,
                    "valid_to": doc.valid_to.isoformat() if doc.valid_to else None,
                    "is_archived": doc.is_archived,
                    "valid_on_as_of_date": doc.is_valid_on(as_of_date),
                    "score": round(score, 4),
                    "content": doc.content,
                }
                for score, doc in top_matches
            ],
        }


@lru_cache
def get_retriever(knowledge_dir: str | None = None) -> KnowledgeRetriever:
    docs = load_knowledge_docs(Path(knowledge_dir) if knowledge_dir else None)
    return KnowledgeRetriever(docs)


def search_knowledge(
    query: str,
    target_date: date | None = None,
    include_history: bool = False,
    top_k: int = 3,
) -> dict:
    """رابط اصلی ابزار RAG برای استفاده در Agent و تست‌ها."""
    return get_retriever().search(
        query=query,
        target_date=target_date,
        include_history=include_history,
        top_k=top_k,
    )