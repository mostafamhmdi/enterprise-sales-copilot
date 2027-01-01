from datetime import date

from app.services.reports_service import (
    compare_two_months_sales,
    get_active_customers_count,
    get_customer_purchase_history,
    get_net_sales,
    get_overdue_receivables,
    get_top_services,
)


def test_december_total_sales_matches_check_sql():
    """مجموع فروش دسامبر ۲۰۲۶ کل شعب باید دقیقاً برابر عدد مرجع check.sql باشد."""
    branches = ["تهران", "اصفهان", "مشهد", "تبریز"]
    total = sum(
        get_net_sales(b, date(2026, 12, 1), date(2026, 12, 31))["net_sales_rial"]
        for b in branches
    )
    assert total == 99_160_900_000


def test_net_sales_service_filter_and_inactive_service():
    """فیلتر روی خدمت فعال مبلغ مثبت و روی خدمت غیرفعال ۸ (بدون فروش) صفر برمی‌گرداند."""
    active_res = get_net_sales("تهران", date(2026, 12, 1), date(2026, 12, 31), service_id=1)
    inactive_res = get_net_sales("تهران", date(2026, 12, 1), date(2026, 12, 31), service_id=8)

    assert active_res["net_sales_rial"] > 0
    assert active_res["service_name"] == "اشتراک مالی"
    assert inactive_res["net_sales_rial"] == 0
    assert inactive_res["invoice_count"] == 0


def test_top_services_sorted_and_limited_to_three():
    """حداکثر ۳ خدمت برتر، مرتب‌شده نزولی بر اساس مبلغ و صعودی بر اساس شناسه در تساوی."""
    res = get_top_services("تهران", date(2026, 12, 1), date(2026, 12, 31))
    services = res["services"]

    assert len(services) == 3
    for i in range(len(services) - 1):
        curr_s, next_s = services[i], services[i + 1]
        assert (curr_s["net_sales_rial"] > next_s["net_sales_rial"]) or (
            curr_s["net_sales_rial"] == next_s["net_sales_rial"]
            and curr_s["service_id"] < next_s["service_id"]
        )


def test_overdue_receivables_valid_and_positive():
    """مانده معوق همه مشتریان لیست‌شده باید اکیداً مثبت و مرتب‌شده باشد."""
    res = get_overdue_receivables("تهران")

    assert res["as_of_date"] == "2026-12-31"
    assert res["policy_ref"] == "FIN-02"
    assert res["customer_count"] > 0
    assert all(c["overdue_rial"] > 0 for c in res["customers"])
    assert res["total_overdue_rial"] == sum(c["overdue_rial"] for c in res["customers"])


def test_active_customers_90_day_window():
    """بازه ۹۰ روزه منتهی به 2026-12-31 باید دقیقاً از 2026-10-03 شروع شود."""
    res = get_active_customers_count("تهران")

    assert res["window_start"] == "2026-10-03"
    assert res["as_of_date"] == "2026-12-31"
    assert res["window_days"] == 90
    assert res["active_customer_count"] > 0
    assert res["policy_ref"] == "CRM-01"


def test_compare_two_months_normal_and_zero_base():
    """مقایسه عادی درصد دارد؛ اما وقتی ماه اول صفر است درصد None و توضیح دلیل برمی‌گردد."""
    normal = compare_two_months_sales("تهران", 2026, 11, 2026, 12)
    assert normal["change_rial"] == normal["month2"]["net_sales_rial"] - normal["month1"]["net_sales_rial"]
    assert normal["change_pct"] is not None
    assert normal["pct_note"] is None

    zero_base = compare_two_months_sales("تهران", 2024, 11, 2026, 12)
    assert zero_base["month1"]["net_sales_rial"] == 0
    assert zero_base["change_pct"] is None
    assert zero_base["pct_note"] is not None


def test_customer_purchase_history_states_and_branch_isolation():
    """تفکیک دقیق ۵ حالت: دارای خرید، بدون خرید، مبهم، خارج از شعبه و ناموجود."""
    start, end = date(2026, 1, 1), date(2026, 12, 31)

    ok_res = get_customer_purchase_history("تهران", start, end, customer_name="آریا گستر")
    assert ok_res["status"] == "ok" and ok_res["has_data"] is True and ok_res["line_count"] > 0

    no_data = get_customer_purchase_history("تهران", start, end, customer_id=297)
    assert no_data["status"] == "ok" and no_data["has_data"] is False and no_data["line_count"] == 0

    ambiguous = get_customer_purchase_history("تهران", start, end, customer_name="داده سپهر")
    assert ambiguous["status"] == "ambiguous" and len(ambiguous["candidates"]) > 1

    forbidden = get_customer_purchase_history("تهران", start, end, customer_name="آریا صنعت")
    assert forbidden["status"] == "forbidden"

    not_found = get_customer_purchase_history("تهران", start, end, customer_name="شرکت خیالی وجود ندارد")
    assert not_found["status"] == "not_found"