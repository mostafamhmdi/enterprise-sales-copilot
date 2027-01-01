from app.rag.parser import load_knowledge_docs
from app.rag.retriever import search_knowledge


def test_load_all_seven_knowledge_docs():
    """باید دقیقاً هر ۷ سند پوشه knowledge بدون خطا بارگذاری شوند."""
    docs = load_knowledge_docs()
    assert len(docs) == 7
    assert {d.doc_id for d in docs} == {
        "CRM-01", "FIN-01", "FIN-02", "OPS-01", "OPS-02", "SAL-01", "SAL-02"
    }


def test_discount_today_returns_sal02_and_excludes_archived_sal01():
    res = search_knowledge("سقف تخفیف مشتری طلایی امروز چقدر است؟")
    doc_ids = [d["doc_id"] for d in res["documents"]]

    assert res["status"] == "ok"
    assert res["include_history"] is False
    assert res["effective_date"] == "2026-12-31"
    assert doc_ids[0] == "SAL-02"
    assert "SAL-01" not in doc_ids


def test_discount_2025_returns_sal01_and_excludes_sal02():
    res = search_knowledge("سقف تخفیف مشتری طلایی در سال ۲۰۲۵ چقدر بود؟")
    doc_ids = [d["doc_id"] for d in res["documents"]]

    assert res["status"] == "ok"
    assert res["include_history"] is False
    assert doc_ids[0] == "SAL-01"
    assert "SAL-02" not in doc_ids


def test_discount_comparison_returns_both_versions():
    res = search_knowledge("سقف تخفیف مشتری طلایی در سال ۲۰۲۵ را با امروز مقایسه کن")
    doc_ids = [d["doc_id"] for d in res["documents"]]

    assert res["status"] == "ok"
    assert res["include_history"] is True
    assert "SAL-01" in doc_ids
    assert "SAL-02" in doc_ids


def test_policy_queries_retrieve_expected_documents():
    """پرسش‌های کلیدی سیاستی باید سند مرجع خود را در رتبه اول پیدا کنند."""
    overdue = search_knowledge("بدهی معوق چطور محاسبه می‌شود؟")
    assert overdue["documents"][0]["doc_id"] == "FIN-02"

    active = search_knowledge("تعریف مشتری فعال چیست؟")
    assert active["documents"][0]["doc_id"] == "CRM-01"

    cancel = search_knowledge("شرایط ابطال پیش‌فاکتور چیست؟")
    assert cancel["documents"][0]["doc_id"] in {"OPS-01", "OPS-02"}


def test_irrelevant_query_returns_no_relevant_docs():
    """برای پرسش خارج از اسناد شرکت نباید سند بی‌ربط برگردد."""
    res = search_knowledge("سیاست مرخصی سالانه کارمندان چیست؟")

    assert res["status"] == "no_relevant_docs"
    assert res["count"] == 0
    assert res["documents"] == []