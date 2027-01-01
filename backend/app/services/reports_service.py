from datetime import date

from app.config import get_settings
from app.db.session import get_conn
from calendar import monthrange
from datetime import date, timedelta

def get_net_sales(
    branch: str,
    start_date: date,
    end_date: date,
    service_id: int | None = None,
) -> dict:
    """گزارش ۱: محاسبه فروش خالص در بازه درخواستی (شامل ابتدا و انتها) با فیلتر اختیاری خدمت."""
    query = """
        SELECT
            COALESCE(SUM(l.qty * l.unit_rial * (100 - l.discount_pct) / 100), 0)::bigint AS net_sales_rial,
            COUNT(DISTINCT i.id) AS invoice_count
        FROM source.invoices i
        JOIN source.customers c ON c.id = i.customer_id
        JOIN source.lines l ON l.invoice_id = i.id
        WHERE c.branch = %(branch)s
          AND i.status = 'posted'
          AND i.issued >= %(start_date)s
          AND i.issued <= %(end_date)s
          AND (%(service_id)s::int IS NULL OR l.service_id = %(service_id)s);
    """
    with get_conn() as conn:
        row = conn.execute(
            query,
            {
                "branch": branch,
                "start_date": start_date,
                "end_date": end_date,
                "service_id": service_id,
            },
        ).fetchone()

        service_name = None
        if service_id is not None:
            svc = conn.execute(
                "SELECT name FROM source.services WHERE id = %s;",
                (service_id,),
            ).fetchone()
            service_name = svc["name"] if svc else None

    return {
        "branch": branch,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "service_id": service_id,
        "service_name": service_name,
        "net_sales_rial": int(row["net_sales_rial"]),
        "invoice_count": int(row["invoice_count"]),
        "currency": "ریال",
        "policy_ref": "FIN-01",
    }


def get_top_services(
    branch: str,
    start_date: date,
    end_date: date,
    limit: int = 3,
) -> dict:
    """گزارش ۲: سه خدمت برتر بر اساس فروش خالص (در تساوی، شناسه کوچک‌تر مقدم است)."""
    query = """
        SELECT
            s.id AS service_id,
            s.name AS service_name,
            SUM(l.qty * l.unit_rial * (100 - l.discount_pct) / 100)::bigint AS net_sales_rial
        FROM source.invoices i
        JOIN source.customers c ON c.id = i.customer_id
        JOIN source.lines l ON l.invoice_id = i.id
        JOIN source.services s ON s.id = l.service_id
        WHERE c.branch = %(branch)s
          AND i.status = 'posted'
          AND i.issued >= %(start_date)s
          AND i.issued <= %(end_date)s
        GROUP BY s.id, s.name
        ORDER BY net_sales_rial DESC, s.id ASC
        LIMIT %(limit)s;
    """
    with get_conn() as conn:
        rows = conn.execute(
            query,
            {
                "branch": branch,
                "start_date": start_date,
                "end_date": end_date,
                "limit": limit,
            },
        ).fetchall()

    return {
        "branch": branch,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "services": [
            {
                "service_id": r["service_id"],
                "service_name": r["service_name"],
                "net_sales_rial": int(r["net_sales_rial"]),
            }
            for r in rows
        ],
        "currency": "ریال",
        "policy_ref": "FIN-01",
    }


def get_overdue_receivables(
    branch: str,
    as_of_date: date | None = None,
) -> dict:
    """گزارش ۳: مشتریان دارای بدهی معوق و مانده معوق هر کدام در تاریخ مبنا."""
    target_date = as_of_date or get_settings().as_of_date

    # دو CTE جداگانه برای جلوگیری از تله تکثیر ردیف‌ها (Fan-out Join)
    query = """
        WITH invoice_totals AS (
            SELECT
                i.id AS invoice_id,
                i.customer_id,
                c.name AS customer_name,
                SUM(l.qty * l.unit_rial * (100 - l.discount_pct) / 100)::bigint AS net_total_rial
            FROM source.invoices i
            JOIN source.customers c ON c.id = i.customer_id
            JOIN source.lines l ON l.invoice_id = i.id
            WHERE c.branch = %(branch)s
              AND i.status = 'posted'
              AND i.due < %(as_of_date)s
            GROUP BY i.id, i.customer_id, c.name
        ),
        paid_totals AS (
            SELECT
                p.invoice_id,
                SUM(p.amount_rial)::bigint AS paid_rial
            FROM source.payments p
            WHERE p.paid_on <= %(as_of_date)s
            GROUP BY p.invoice_id
        ),
        overdue_invoices AS (
            SELECT
                it.customer_id,
                it.customer_name,
                it.invoice_id,
                (it.net_total_rial - COALESCE(pt.paid_rial, 0)) AS overdue_rial
            FROM invoice_totals it
            LEFT JOIN paid_totals pt ON pt.invoice_id = it.invoice_id
            WHERE (it.net_total_rial - COALESCE(pt.paid_rial, 0)) > 0
        )
        SELECT
            customer_id,
            customer_name,
            COUNT(invoice_id) AS overdue_invoice_count,
            SUM(overdue_rial)::bigint AS overdue_rial
        FROM overdue_invoices
        GROUP BY customer_id, customer_name
        ORDER BY overdue_rial DESC, customer_id ASC;
    """
    with get_conn() as conn:
        rows = conn.execute(
            query,
            {"branch": branch, "as_of_date": target_date},
        ).fetchall()

    customers = [
        {
            "customer_id": r["customer_id"],
            "customer_name": r["customer_name"],
            "overdue_invoice_count": int(r["overdue_invoice_count"]),
            "overdue_rial": int(r["overdue_rial"]),
        }
        for r in rows
    ]

    return {
        "branch": branch,
        "as_of_date": target_date.isoformat(),
        "customer_count": len(customers),
        "total_overdue_rial": sum(c["overdue_rial"] for c in customers),
        "customers": customers,
        "currency": "ریال",
        "policy_ref": "FIN-02",
    }
    
    
    
    
def get_active_customers_count(
    branch: str,
    as_of_date: date | None = None,
) -> dict:
    """گزارش ۴: تعداد مشتریان فعال در تاریخ مبنا (روز گزارش و ۸۹ روز پیش از آن)."""
    target_date = as_of_date or get_settings().as_of_date
    window_start = target_date - timedelta(days=89)

    query = """
        SELECT COUNT(DISTINCT i.customer_id) AS active_customer_count
        FROM source.invoices i
        JOIN source.customers c ON c.id = i.customer_id
        WHERE c.branch = %(branch)s
          AND i.status = 'posted'
          AND i.issued >= %(window_start)s
          AND i.issued <= %(as_of_date)s;
    """
    with get_conn() as conn:
        row = conn.execute(
            query,
            {
                "branch": branch,
                "window_start": window_start,
                "as_of_date": target_date,
            },
        ).fetchone()

    return {
        "branch": branch,
        "as_of_date": target_date.isoformat(),
        "window_start": window_start.isoformat(),
        "window_days": 90,
        "active_customer_count": int(row["active_customer_count"]),
        "policy_ref": "CRM-01",
    }


def compare_two_months_sales(
    branch: str,
    year1: int,
    month1: int,
    year2: int,
    month2: int,
    service_id: int | None = None,
) -> dict:
    """گزارش ۵: مقایسه فروش خالص دو ماه با مبلغ تغییر و درصد تغییر نسبت به ماه اول."""
    start1 = date(year1, month1, 1)
    end1 = date(year1, month1, monthrange(year1, month1)[1])
    start2 = date(year2, month2, 1)
    end2 = date(year2, month2, monthrange(year2, month2)[1])

    sales1 = get_net_sales(branch, start1, end1, service_id=service_id)
    sales2 = get_net_sales(branch, start2, end2, service_id=service_id)

    m1_val = sales1["net_sales_rial"]
    m2_val = sales2["net_sales_rial"]
    change_rial = m2_val - m1_val

    if m1_val == 0:
        change_pct = None
        pct_note = "فروش خالص ماه اول صفر است؛ به دلیل تقسیم بر صفر، محاسبه درصد تغییر امکان‌پذیر نیست."
    else:
        change_pct = round((change_rial / m1_val) * 100, 2)
        pct_note = None

    return {
        "branch": branch,
        "service_id": service_id,
        "service_name": sales1["service_name"],
        "month1": {
            "label": f"{year1:04d}-{month1:02d}",
            "start_date": start1.isoformat(),
            "end_date": end1.isoformat(),
            "net_sales_rial": m1_val,
        },
        "month2": {
            "label": f"{year2:04d}-{month2:02d}",
            "start_date": start2.isoformat(),
            "end_date": end2.isoformat(),
            "net_sales_rial": m2_val,
        },
        "change_rial": change_rial,
        "change_pct": change_pct,
        "pct_note": pct_note,
        "currency": "ریال",
        "policy_ref": "FIN-01",
    }


def get_customer_purchase_history(
    branch: str,
    start_date: date,
    end_date: date,
    customer_id: int | None = None,
    customer_name: str | None = None,
) -> dict:
    """گزارش ۶: سابقه خرید یک مشتری در بازه مشخص با تفکیک ابهام، نبود داده و نداشتن مجوز."""
    if customer_id is None and not (customer_name and customer_name.strip()):
        return {
            "status": "invalid_input",
            "message": "شناسه یا نام مشتری مشخص نشده است.",
        }

    with get_conn() as conn:
        customer = None

        if customer_id is not None:
            row = conn.execute(
                "SELECT id, name, branch, tier FROM source.customers WHERE id = %s;",
                (customer_id,),
            ).fetchone()
            if row is None:
                return {
                    "status": "not_found",
                    "branch": branch,
                    "message": f"مشتری با شناسه {customer_id} یافت نشد.",
                }
            if row["branch"] != branch:
                return {
                    "status": "forbidden",
                    "branch": branch,
                    "message": "این مشتری خارج از محدوده شعبه شماست و مجوز دسترسی به اطلاعات آن را ندارید.",
                }
            customer = row
        else:
            cleaned = customer_name.strip()
            # ۱. اول جستجوی دقیق در شعبه خود کاربر
            exact = conn.execute(
                "SELECT id, name, branch, tier FROM source.customers WHERE branch = %s AND name = %s;",
                (branch, cleaned),
            ).fetchone()

            if exact is not None:
                customer = exact
            else:
                # ۲. جستجوی جزئی در شعبه خود کاربر
                matches = conn.execute(
                    """
                    SELECT id, name, branch, tier
                    FROM source.customers
                    WHERE branch = %s AND name ILIKE %s
                    ORDER BY id ASC;
                    """,
                    (branch, f"%{cleaned}%"),
                ).fetchall()

                if len(matches) == 1:
                    customer = matches[0]
                elif len(matches) > 1:
                    return {
                        "status": "ambiguous",
                        "branch": branch,
                        "message": "بیش از یک مشتری با این نام در شعبه شما وجود دارد؛ لطفاً نام دقیق را مشخص کنید.",
                        "candidates": [{"id": m["id"], "name": m["name"]} for m in matches[:10]],
                    }
                else:
                    # ۳. بررسی وجود مشتری در شعبه دیگر (بدون افشای جزئیات آن شعبه)
                    other = conn.execute(
                        """
                        SELECT 1
                        FROM source.customers
                        WHERE branch <> %s AND (name = %s OR name ILIKE %s)
                        LIMIT 1;
                        """,
                        (branch, cleaned, f"%{cleaned}%"),
                    ).fetchone()
                    if other is not None:
                        return {
                            "status": "forbidden",
                            "branch": branch,
                            "message": "مشتری مورد نظر در شعبه شما نیست و مجوز دسترسی به داده‌های سایر شعب را ندارید.",
                        }
                    return {
                        "status": "not_found",
                        "branch": branch,
                        "message": f"مشتری با نام «{cleaned}» یافت نشد.",
                    }

        # ۴. استخراج ردیف‌های فاکتور قطعی مشتری در بازه درخواستی
        rows = conn.execute(
            """
            SELECT
                i.id AS invoice_id,
                i.issued AS invoice_date,
                s.id AS service_id,
                s.name AS service_name,
                l.qty,
                l.unit_rial,
                l.discount_pct,
                (l.qty * l.unit_rial * (100 - l.discount_pct) / 100)::bigint AS net_rial
            FROM source.invoices i
            JOIN source.lines l ON l.invoice_id = i.id
            JOIN source.services s ON s.id = l.service_id
            WHERE i.customer_id = %(customer_id)s
              AND i.status = 'posted'
              AND i.issued >= %(start_date)s
              AND i.issued <= %(end_date)s
            ORDER BY i.issued ASC, i.id ASC, s.id ASC;
            """,
            {
                "customer_id": customer["id"],
                "start_date": start_date,
                "end_date": end_date,
            },
        ).fetchall()

    items = [
        {
            "invoice_id": r["invoice_id"],
            "invoice_date": r["invoice_date"].isoformat(),
            "service_id": r["service_id"],
            "service_name": r["service_name"],
            "qty": int(r["qty"]),
            "unit_rial": int(r["unit_rial"]),
            "discount_pct": int(r["discount_pct"]),
            "net_rial": int(r["net_rial"]),
        }
        for r in rows
    ]

    return {
        "status": "ok",
        "branch": branch,
        "customer": {
            "id": customer["id"],
            "name": customer["name"],
            "tier": customer["tier"],
        },
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "has_data": len(items) > 0,
        "line_count": len(items),
        "total_net_rial": sum(x["net_rial"] for x in items),
        "items": items,
        "currency": "ریال",
        "policy_ref": "FIN-01",
    }