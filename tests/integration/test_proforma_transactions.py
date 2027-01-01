from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from app.config import get_settings
from app.db.session import get_conn
from app.services import proforma_service
from app.services.proforma_service import (
    confirm_action,
    get_action_status,
    prepare_cancel_proforma,
    prepare_create_proforma,
)


@pytest.fixture
def test_session_id():
    """ساخت یک نشست اختصاصی برای هر تست و پاک‌سازی فقط رکوردهای همین تست در پایان."""
    sid = str(uuid4())
    yield sid

    # پاک‌سازی رکوردهای تستی با حساب مدیر (چون app_user مجوز DELETE ندارد)
    settings = get_settings()
    with psycopg.connect(settings.database_admin_url) as conn:
        with conn.transaction():
            rows = conn.execute(
                "DELETE FROM app.pending_actions WHERE session_id = %s RETURNING id;",
                (sid,),
            ).fetchall()
            action_ids = [r[0] for r in rows]
            if action_ids:
                conn.execute(
                    "DELETE FROM app.proformas WHERE idempotency_key = ANY(%s);",
                    (action_ids,),
                )


def test_concurrent_confirm_creates_single_proforma(test_session_id):
    """تست هم‌زمانی واقعی: ۵ درخواست تأیید هم‌زمان باید فقط ۱ پیش‌فاکتور در دیتابیس بسازند."""
    prep = prepare_create_proforma(
        user_id=1,
        role="sales_rep",
        branch="تهران",
        session_id=test_session_id,
        customer_name="آریا گستر",
        service_name="اشتراک مالی",
        users=5,
        months=2,
        discount_pct=10,
    )
    assert prep["status"] == "pending_confirmation"
    action_id = prep["action_id"]

    # با Barrier هر ۵ ترد دقیقاً در یک لحظه به دیتابیس حمله می‌کنند
    workers = 5
    barrier = Barrier(workers)

    def worker():
        barrier.wait()
        return confirm_action(1, "sales_rep", "تهران", action_id)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(lambda _: worker(), range(workers)))

    assert all(r["status"] == "executed" for r in results)
    proforma_ids = {r["proforma_id"] for r in results}
    assert len(proforma_ids) == 1

    # دقیقاً یکی اجرای اصلی بوده و ۴ تای دیگر Idempotent Replay بوده‌اند
    fresh_runs = [r for r in results if r["idempotent_replay"] is False]
    replays = [r for r in results if r["idempotent_replay"] is True]
    assert len(fresh_runs) == 1
    assert len(replays) == workers - 1

    # بررسی وضعیت واقعی دیتابیس
    with get_conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM app.proformas WHERE idempotency_key = %s;",
            (action_id,),
        ).fetchone()["n"]
    assert count == 1


def test_mid_transaction_error_rolls_back_completely(test_session_id, monkeypatch):
    """تست Atomicity: خطای وسط ثبت نباید هیچ سطر ناقصی در app.proformas باقی بگذارد."""
    prep = prepare_create_proforma(
        user_id=1,
        role="sales_rep",
        branch="تهران",
        session_id=test_session_id,
        customer_name="آریا گستر",
        service_name="اشتراک مالی",
        users=5,
        months=2,
        discount_pct=10,
    )
    action_id = prep["action_id"]

    # تزریق خطای عمدی دقیقاً بعد از INSERT در app.proformas و قبل از پایان تراکنش
    def simulated_crash(conn, aid, pid):
        raise RuntimeError("Simulated mid-transaction failure")

    monkeypatch.setattr(proforma_service, "_mark_action_executed", simulated_crash)

    with pytest.raises(RuntimeError, match="Simulated mid-transaction failure"):
        confirm_action(1, "sales_rep", "تهران", action_id)

    # بررسی وضعیت واقعی دیتابیس: باید کل تراکنش Rollback شده باشد
    with get_conn() as conn:
        proforma_count = conn.execute(
            "SELECT COUNT(*) AS n FROM app.proformas WHERE idempotency_key = %s;",
            (action_id,),
        ).fetchone()["n"]
        action_row = conn.execute(
            "SELECT status, result_proforma_id FROM app.pending_actions WHERE id = %s;",
            (action_id,),
        ).fetchone()

    assert proforma_count == 0
    assert action_row["status"] == "pending"
    assert action_row["result_proforma_id"] is None


def test_price_change_invalidates_pending_action(test_session_id):
    """تغییر قیمت بین زمان پیش‌نمایش و تأیید باید تأیید قبلی را باطل کند."""
    prep = prepare_create_proforma(
        user_id=1,
        role="sales_rep",
        branch="تهران",
        session_id=test_session_id,
        customer_name="آریا گستر",
        service_name="اشتراک مالی",
        users=5,
        months=2,
        discount_pct=10,
    )
    action_id = prep["action_id"]

    # شبیه‌سازی اختلاف قیمت بدون دست زدن به جدول مرجع source.services
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE app.pending_actions SET snapshot_unit_rial = snapshot_unit_rial - 100000 WHERE id = %s;",
                (action_id,),
            )

    res = confirm_action(1, "sales_rep", "تهران", action_id)
    assert res["status"] == "expired"
    assert res["reason"] == "price_changed"

    with get_conn() as conn:
        proforma_count = conn.execute(
            "SELECT COUNT(*) AS n FROM app.proformas WHERE idempotency_key = %s;",
            (action_id,),
        ).fetchone()["n"]
        action_status = conn.execute(
            "SELECT status FROM app.pending_actions WHERE id = %s;",
            (action_id,),
        ).fetchone()["status"]

    assert proforma_count == 0
    assert action_status == "expired"


def test_cross_branch_and_role_authorization_against_db(test_session_id):
    """تست دسترسی: تحلیلگر و کارشناس شعبه دیگر نتوانند ثبت یا ابطال انجام دهند."""
    # ۱. تحلیلگر تهران نتواند ثبت کند
    r_analyst = prepare_create_proforma(
        user_id=2, role="analyst", branch="تهران", session_id=test_session_id,
        customer_name="آریا گستر", service_name="اشتراک مالی", users=5, months=2,
    )
    assert r_analyst["status"] == "forbidden"

    # ۲. کارشناس اصفهان نتواند برای مشتری تهران پیش‌فاکتور بزند
    r_other_branch = prepare_create_proforma(
        user_id=3, role="sales_rep", branch="اصفهان", session_id=test_session_id,
        customer_name="آریا گستر", service_name="اشتراک مالی", users=5, months=2,
    )
    assert r_other_branch["status"] == "forbidden"

    # ۳. کارشناس تهران یک پیش‌فاکتور واقعی ثبت می‌کند
    prep = prepare_create_proforma(
        user_id=1, role="sales_rep", branch="تهران", session_id=test_session_id,
        customer_name="آریا گستر", service_name="اشتراک مالی", users=5, months=2,
    )
    created = confirm_action(1, "sales_rep", "تهران", prep["action_id"])
    pid = created["proforma_id"]

    # ۴. نه تحلیلگر تهران و نه کارشناس اصفهان نتوانند آن را ابطال کنند
    assert prepare_cancel_proforma(2, "analyst", "تهران", test_session_id, pid)["status"] == "forbidden"
    assert prepare_cancel_proforma(3, "sales_rep", "اصفهان", test_session_id, pid)["status"] == "forbidden"

    # بررسی وضعیت واقعی دیتابیس: پیش‌فاکتور همچنان باید open باشد
    with get_conn() as conn:
        status = conn.execute(
            "SELECT status FROM app.proformas WHERE id = %s;",
            (pid,),
        ).fetchone()["status"]
    assert status == "open"


def test_cancel_preserves_history_and_status_lookup(test_session_id):
    """ابطال باید سابقه را حفظ کند، تکرارش Idempotent باشد و استعلام وضعیت دقیق برگردد."""
    prep = prepare_create_proforma(
        user_id=1, role="sales_rep", branch="تهران", session_id=test_session_id,
        customer_name="آریا گستر", service_name="اشتراک مالی", users=5, months=2, discount_pct=10,
    )
    pid = confirm_action(1, "sales_rep", "تهران", prep["action_id"])["proforma_id"]

    cancel_prep = prepare_cancel_proforma(
        user_id=1, role="sales_rep", branch="تهران", session_id=test_session_id,
        proforma_id=pid, cancel_reason="تغییر نیاز مشتری",
    )
    assert cancel_prep["status"] == "pending_confirmation"

    c1 = confirm_action(1, "sales_rep", "تهران", cancel_prep["action_id"])
    c2 = confirm_action(1, "sales_rep", "تهران", cancel_prep["action_id"])
    assert c1["status"] == "executed" and c1["idempotent_replay"] is False
    assert c2["status"] == "executed" and c2["idempotent_replay"] is True

    # بررسی وضعیت واقعی دیتابیس (سابقه حذف نشده باشد)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status, cancelled_by, cancelled_at, cancel_reason FROM app.proformas WHERE id = %s;",
            (pid,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "cancelled"
    assert row["cancelled_by"] == 1
    assert row["cancelled_at"] is not None
    assert row["cancel_reason"] == "تغییر نیاز مشتری"

    # بررسی تابع استعلام وضعیت واقعی (برای سناریوی نرسیدن پاسخ)
    lookup = get_action_status(1, "sales_rep", cancel_prep["action_id"])
    assert lookup["status"] == "ok"
    assert lookup["action_status"] == "executed"
    assert lookup["proforma_status"] == "cancelled"