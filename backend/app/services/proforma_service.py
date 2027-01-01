from uuid import UUID

from psycopg.types.json import Jsonb

from app.db.session import get_conn

# سقف مجاز تخفیف مطابق سند SAL-02 (معتبر از ۲۰۲۶/۰۱/۰۱)
MAX_DISCOUNT_BY_TIER = {
    "gold": 10,
    "standard": 5,
}


def _is_int(value: object) -> bool:
    # در پایتون bool زیرکلاس int است؛ با این چک از عبور True/False جلوگیری می‌کنیم
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_customer(
    conn,
    branch: str,
    customer_id: int | None,
    customer_name: str | None,
) -> tuple[dict | None, dict | None]:
    """بررسی وجود، ابهام و تعلق مشتری به شعبه کاربر."""
    if customer_id is None and not (customer_name and customer_name.strip()):
        return None, {
            "status": "invalid_input",
            "message": "شناسه یا نام مشتری مشخص نشده است.",
        }

    if customer_id is not None:
        row = conn.execute(
            "SELECT id, name, branch, tier FROM source.customers WHERE id = %s;",
            (customer_id,),
        ).fetchone()
        if row is None:
            return None, {
                "status": "not_found",
                "message": f"مشتری با شناسه {customer_id} یافت نشد.",
            }
        if row["branch"] != branch:
            return None, {
                "status": "forbidden",
                "message": "این مشتری خارج از شعبه شماست و مجوز ثبت پیش‌فاکتور برای آن را ندارید.",
                "policy_ref": "OPS-01",
            }
        return row, None

    cleaned = customer_name.strip()
    exact = conn.execute(
        "SELECT id, name, branch, tier FROM source.customers WHERE branch = %s AND name = %s;",
        (branch, cleaned),
    ).fetchone()
    if exact is not None:
        return exact, None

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
        return matches[0], None
    if len(matches) > 1:
        return None, {
            "status": "ambiguous",
            "message": "بیش از یک مشتری با این نام در شعبه شما یافت شد؛ لطفاً نام دقیق را مشخص کنید.",
            "candidates": [{"id": m["id"], "name": m["name"]} for m in matches[:10]],
        }

    # بررسی وجود در شعب دیگر بدون افشای جزئیات آن شعبه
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
        return None, {
            "status": "forbidden",
            "message": "مشتری مورد نظر در شعبه شما نیست و مجوز دسترسی به سایر شعب را ندارید.",
            "policy_ref": "OPS-01",
        }

    return None, {
        "status": "not_found",
        "message": f"مشتری با نام «{cleaned}» یافت نشد.",
    }


def _resolve_service(
    conn,
    service_id: int | None,
    service_name: str | None,
) -> tuple[dict | None, dict | None]:
    """بررسی وجود، ابهام و فعال بودن خدمت."""
    if service_id is None and not (service_name and service_name.strip()):
        return None, {
            "status": "invalid_input",
            "message": "شناسه یا نام خدمت مشخص نشده است.",
        }

    if service_id is not None:
        row = conn.execute(
            "SELECT id, name, unit, price_rial, active FROM source.services WHERE id = %s;",
            (service_id,),
        ).fetchone()
        if row is None:
            return None, {
                "status": "not_found",
                "message": f"خدمتی با شناسه {service_id} یافت نشد.",
            }
        service = row
    else:
        cleaned = service_name.strip()
        exact = conn.execute(
            "SELECT id, name, unit, price_rial, active FROM source.services WHERE name = %s;",
            (cleaned,),
        ).fetchone()
        if exact is not None:
            service = exact
        else:
            matches = conn.execute(
                """
                SELECT id, name, unit, price_rial, active
                FROM source.services
                WHERE name ILIKE %s
                ORDER BY id ASC;
                """,
                (f"%{cleaned}%",),
            ).fetchall()
            if len(matches) == 1:
                service = matches[0]
            elif len(matches) > 1:
                return None, {
                    "status": "ambiguous",
                    "message": "بیش از یک خدمت با این نام یافت شد؛ لطفاً نام دقیق را مشخص کنید.",
                    "candidates": [
                        {"id": m["id"], "name": m["name"], "active": m["active"]}
                        for m in matches
                    ],
                }
            else:
                return None, {
                    "status": "not_found",
                    "message": f"خدمتی با نام «{cleaned}» یافت نشد.",
                }

    if not service["active"]:
        return None, {
            "status": "inactive_service",
            "message": f"خدمت «{service['name']}» غیرفعال است و امکان صدور پیش‌فاکتور برای آن وجود ندارد.",
            "service": {"id": service["id"], "name": service["name"]},
            "policy_ref": "OPS-01",
        }

    return service, None


def prepare_create_proforma(
    user_id: int,
    role: str,
    branch: str | None,
    session_id: UUID | str,
    customer_id: int | None = None,
    customer_name: str | None = None,
    service_id: int | None = None,
    service_name: str | None = None,
    qty: int | None = None,
    users: int | None = None,
    months: int | None = None,
    discount_pct: int | None = None,
) -> dict:
    """مرحله ۱: اعتبارسنجی، محاسبه مبلغ و ثبت پیش‌نویس در صف تأیید (بدون ثبت نهایی)."""
    # ۱. کنترل نقش (فقط کارشناس فروش مجاز به ثبت است)
    if role != "sales_rep" or not branch:
        return {
            "status": "forbidden",
            "message": "ثبت پیش‌فاکتور فقط برای کارشناس فروش همان شعبه مجاز است.",
            "policy_ref": "OPS-01",
        }

    # ۲. محاسبه و اعتبارسنجی تعداد
    if users is not None or months is not None:
        if users is None or months is None:
            return {
                "status": "ambiguous_qty",
                "message": "برای خدمات اشتراکی، هم تعداد کاربران و هم تعداد ماه‌ها باید مشخص شود.",
                "policy_ref": "OPS-01",
            }
        if not (_is_int(users) and users > 0 and _is_int(months) and months > 0):
            return {
                "status": "invalid_input",
                "message": "تعداد کاربران و تعداد ماه‌ها باید عدد صحیح مثبت باشند.",
                "policy_ref": "OPS-01",
            }
        final_qty = users * months
    elif qty is not None:
        if not (_is_int(qty) and qty > 0):
            return {
                "status": "invalid_input",
                "message": "تعداد باید عدد صحیح مثبت باشد.",
                "policy_ref": "OPS-01",
            }
        final_qty = qty
    else:
        return {
            "status": "ambiguous_qty",
            "message": "تعداد سفارش مشخص نشده است.",
            "policy_ref": "OPS-01",
        }

    # ۳. اعتبارسنجی پایه درصد تخفیف (پیش‌فرض صفر)
    req_discount = 0 if discount_pct is None else discount_pct
    if not _is_int(req_discount) or req_discount < 0 or req_discount > 100:
        return {
            "status": "invalid_input",
            "message": "درصد تخفیف باید عدد صحیح نامنفی (بین ۰ تا ۱۰۰) باشد.",
            "policy_ref": "SAL-02",
        }

    sid = str(UUID(str(session_id)))

    with get_conn() as conn:
        customer, err = _resolve_customer(conn, branch, customer_id, customer_name)
        if err:
            return err

        service, err = _resolve_service(conn, service_id, service_name)
        if err:
            return err

        unit_rial = int(service["price_rial"])
        gross_rial = final_qty * unit_rial

        # ۴. چک سقف تخفیف مجاز بر اساس سطح مشتری (SAL-02)
        max_discount = MAX_DISCOUNT_BY_TIER.get(customer["tier"], 0)
        if req_discount > max_discount:
            suggested_net_rial = (gross_rial * (100 - max_discount)) // 100
            return {
                "status": "discount_exceeded",
                "message": (
                    f"درخواست تخفیف {req_discount} درصد بیش از سقف مجاز "
                    f"برای مشتری {customer['tier']} ({max_discount} درصد) است. "
                    f"آیا مایلید با تخفیف {max_discount} درصد و مبلغ نهایی "
                    f"{suggested_net_rial:,} ریال پیش‌نویس تهیه شود؟"
                ),
                "customer": {"id": customer["id"], "name": customer["name"], "tier": customer["tier"]},
                "service": {"id": service["id"], "name": service["name"], "unit": service["unit"]},
                "qty": final_qty,
                "unit_rial": unit_rial,
                "gross_rial": gross_rial,
                "requested_discount_pct": req_discount,
                "max_allowed_pct": max_discount,
                "suggested_net_rial": suggested_net_rial,
                "currency": "ریال",
                "policy_ref": "SAL-02",
            }

        net_rial = (gross_rial * (100 - req_discount)) // 100

        payload = {
            "customer_id": customer["id"],
            "customer_name": customer["name"],
            "customer_tier": customer["tier"],
            "branch": branch,
            "service_id": service["id"],
            "service_name": service["name"],
            "service_unit": service["unit"],
            "qty": final_qty,
            "users": users,
            "months": months,
            "unit_rial": unit_rial,
            "discount_pct": req_discount,
            "gross_rial": gross_rial,
            "net_rial": net_rial,
        }

        # ۵. ذخیره اتمیک پیش‌نویس جدید و باطل کردن پیش‌نویس‌های قبلی همین نشست
        with conn.transaction():
            conn.execute(
                """
                UPDATE app.pending_actions
                SET status = 'superseded'
                WHERE session_id = %s
                  AND user_id = %s
                  AND status = 'pending';
                """,
                (sid, user_id),
            )
            action = conn.execute(
                """
                INSERT INTO app.pending_actions (
                    session_id, user_id, action_type, payload, snapshot_unit_rial, status
                )
                VALUES (%s, %s, 'create_proforma', %s, %s, 'pending')
                RETURNING id, created_at;
                """,
                (sid, user_id, Jsonb(payload), unit_rial),
            ).fetchone()

    return {
        "status": "pending_confirmation",
        "requires_confirmation": True,
        "action_id": str(action["id"]),
        "action_type": "create_proforma",
        "summary": payload,
        "currency": "ریال",
        "message": "پیش‌نویس پیش‌فاکتور آماده است؛ تا پیش از تأیید صریح شما ثبت نهایی انجام نمی‌شود.",
        "policy_ref": "OPS-01, OPS-02, SAL-02",
    }
    
def _parse_uuid(value: UUID | str) -> str | None:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        return None


def _mark_action_executed(conn, action_id: str, proforma_id: int) -> None:
    """ثبت وضعیت نهایی عملیات در جدول صف تأیید (داخل همان تراکنش اصلی)."""
    conn.execute(
        """
        UPDATE app.pending_actions
        SET status = 'executed', result_proforma_id = %s
        WHERE id = %s;
        """,
        (proforma_id, action_id),
    )


def _execute_create_proforma(conn, action: dict, user_id: int, branch: str) -> dict:
    """اجرای اتمیک ثبت پیش‌فاکتور پس از قفل کردن سطر pending_action."""
    payload = action["payload"]
    action_id = str(action["id"])

    # ۱. بررسی مجدد اعتبار مشتری و شعبه در لحظه اجرا
    customer = conn.execute(
        "SELECT id, name, branch, tier FROM source.customers WHERE id = %s;",
        (payload["customer_id"],),
    ).fetchone()
    if customer is None or customer["branch"] != branch:
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "customer_invalid",
            "message": "اعتبار مشتری یا شعبه در لحظه اجرا تأیید نشد و درخواست منقضی گردید.",
            "policy_ref": "OPS-01",
        }

    # ۲. بررسی مجدد سقف تخفیف (اگر سطح مشتری تغییر کرده باشد)
    max_discount = MAX_DISCOUNT_BY_TIER.get(customer["tier"], 0)
    if int(payload["discount_pct"]) > max_discount:
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "discount_policy_changed",
            "message": "درصد تخفیف درخواست با شرایط فعلی مشتری سازگار نیست؛ لطفاً پیش‌نویس جدید تنظیم کنید.",
            "policy_ref": "SAL-02",
        }

    # ۳. بررسی مجدد فعال بودن خدمت و تغییر نکردن قیمت نسبت به لحظه پیش‌نمایش
    service = conn.execute(
        "SELECT id, name, price_rial, active FROM source.services WHERE id = %s;",
        (payload["service_id"],),
    ).fetchone()
    if service is None or not service["active"]:
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "service_inactive",
            "message": "خدمت انتخاب‌شده دیگر فعال نیست؛ تأیید قبلی باطل شد.",
            "policy_ref": "OPS-01, OPS-02",
        }

    current_price = int(service["price_rial"])
    snapshot_price = int(action["snapshot_unit_rial"])
    if current_price != snapshot_price:
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "price_changed",
            "old_unit_rial": snapshot_price,
            "current_unit_rial": current_price,
            "message": (
                f"نرخ خدمت «{service['name']}» از {snapshot_price:,} به {current_price:,} ریال "
                "تغییر کرده است؛ تأیید قبلی باطل شد و باید پیش‌نویس جدید تأیید شود."
            ),
            "policy_ref": "OPS-02",
        }

    # ۴. درج پیش‌فاکتور با کلید یکتا (Idempotency)
    inserted = conn.execute(
        """
        INSERT INTO app.proformas (
            customer_id, service_id, qty, unit_rial, discount_pct,
            gross_rial, net_rial, status, idempotency_key, created_by
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'open', %s, %s)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id, created_at;
        """,
        (
            payload["customer_id"],
            payload["service_id"],
            payload["qty"],
            current_price,
            payload["discount_pct"],
            payload["gross_rial"],
            payload["net_rial"],
            action_id,
            user_id,
        ),
    ).fetchone()

    if inserted is None:
        existing = conn.execute(
            "SELECT id, created_at FROM app.proformas WHERE idempotency_key = %s;",
            (action_id,),
        ).fetchone()
        proforma_id = int(existing["id"])
        idempotent_replay = True
    else:
        proforma_id = int(inserted["id"])
        idempotent_replay = False

    # ۵. ثبت وضعیت نهایی روی pending_action (در صورت خطا اینجا، کل تراکنش Rollback می‌شود)
    _mark_action_executed(conn, action_id, proforma_id)

    return {
        "status": "executed",
        "idempotent_replay": idempotent_replay,
        "action_id": action_id,
        "action_type": "create_proforma",
        "proforma_id": proforma_id,
        "summary": payload,
        "currency": "ریال",
        "message": f"پیش‌فاکتور با شناسه {proforma_id} با موفقیت ثبت شد.",
        "policy_ref": "OPS-01, OPS-02",
    }


def confirm_action(
    user_id: int,
    role: str,
    branch: str | None,
    action_id: UUID | str,
) -> dict:
    """مرحله ۲: اجرای قطعی و تراکنشی درخواست تأییدشده توسط همان کاربر."""
    if role != "sales_rep" or not branch:
        return {
            "status": "forbidden",
            "message": "تأیید و اجرای عملیات پیش‌فاکتور فقط برای کارشناس فروش مجاز است.",
            "policy_ref": "OPS-01",
        }

    aid = _parse_uuid(action_id)
    if aid is None:
        return {
            "status": "invalid_input",
            "message": "شناسه درخواست تأیید معتبر نیست.",
        }

    with get_conn() as conn:
        # کل چرخه بررسی + ثبت داخل یک تراکنش اتمیک
        with conn.transaction():
            # قفل ردیفی: اگر دو تأیید هم‌زمان برسد، دومی منتظر پایان اولی می‌ماند
            action = conn.execute(
                """
                SELECT id, session_id, user_id, action_type, payload,
                       snapshot_unit_rial, status, result_proforma_id
                FROM app.pending_actions
                WHERE id = %s
                FOR UPDATE;
                """,
                (aid,),
            ).fetchone()

            if action is None:
                return {
                    "status": "not_found",
                    "message": "درخواست منتظر تأییدی با این شناسه یافت نشد.",
                }

            # تأیید باید صریحاً از طرف همان کاربری باشد که پیش‌نویس را ساخته
            if int(action["user_id"]) != user_id:
                return {
                    "status": "forbidden",
                    "message": "فقط کاربری که درخواست را ایجاد کرده می‌تواند آن را تأیید کند.",
                    "policy_ref": "OPS-02",
                }

            # رفتار Idempotent در تأیید تکراری یا هم‌زمان
            if action["status"] == "executed":
                return {
                    "status": "executed",
                    "idempotent_replay": True,
                    "action_id": aid,
                    "action_type": action["action_type"],
                    "proforma_id": action["result_proforma_id"],
                    "summary": action["payload"],
                    "currency": "ریال",
                    "message": (
                        f"این درخواست قبلاً اجرا شده است (شناسه پیش‌فاکتور: "
                        f"{action['result_proforma_id']}) و اثر تکراری ثبت نشد."
                    ),
                    "policy_ref": "OPS-02",
                }

            if action["status"] != "pending":
                return {
                    "status": action["status"],
                    "action_id": aid,
                    "message": (
                        f"این درخواست دیگر قابل تأیید نیست (وضعیت فعلی: {action['status']}). "
                        "در صورت نیاز، پیش‌نویس جدید ثبت کنید."
                    ),
                    "policy_ref": "OPS-02",
                }
            
            if action["action_type"] == "create_proforma":
                return _execute_create_proforma(conn, action, user_id, branch)

            if action["action_type"] == "cancel_proforma":
                return _execute_cancel_proforma(conn, action, user_id, branch)

            return {
                "status": "unsupported_action",
                "message": f"نوع عملیات «{action['action_type']}» هنوز پیاده‌سازی نشده است.",
            }


def get_action_status(
    user_id: int,
    role: str,
    action_id: UUID | str,
) -> dict:
    """استعلام وضعیت واقعی یک عملیات از دیتابیس (برای مواقع قطع ارتباط و نرسیدن پاسخ)."""
    aid = _parse_uuid(action_id)
    if aid is None:
        return {
            "status": "invalid_input",
            "message": "شناسه عملیات معتبر نیست.",
        }

    with get_conn() as conn:
        action = conn.execute(
            """
            SELECT id, user_id, action_type, payload, status, result_proforma_id, created_at
            FROM app.pending_actions
            WHERE id = %s;
            """,
            (aid,),
        ).fetchone()

        if action is None:
            return {
                "status": "not_found",
                "action_id": aid,
                "message": "عملیاتی با این شناسه در پایگاه داده یافت نشد.",
            }

        if role != "admin" and int(action["user_id"]) != user_id:
            return {
                "status": "forbidden",
                "message": "مجوز مشاهده وضعیت عملیات کاربر دیگر را ندارید.",
                "policy_ref": "OPS-01",
            }

        proforma = None
        if action["result_proforma_id"] is not None:
            proforma = conn.execute(
                """
                SELECT id, customer_id, service_id, qty, unit_rial, discount_pct,
                       gross_rial, net_rial, status, created_at, cancelled_at
                FROM app.proformas
                WHERE id = %s;
                """,
                (action["result_proforma_id"],),
            ).fetchone()

    return {
        "status": "ok",
        "action_id": aid,
        "action_type": action["action_type"],
        "action_status": action["status"],
        "proforma_id": action["result_proforma_id"],
        "proforma_status": proforma["status"] if proforma else None,
        "net_rial": int(proforma["net_rial"]) if proforma else None,
        "created_at": action["created_at"].isoformat(),
        "policy_ref": "OPS-02",
    }
    
def list_proformas(
    role: str,
    branch: str | None,
    status: str | None = None,
    customer_name: str | None = None,
    limit: int = 50,
) -> dict:
    """مشاهده لیست پیش‌فاکتورهای شعبه (مجاز برای کارشناس فروش و تحلیلگر همان شعبه)."""
    if role != "admin" and not branch:
        return {
            "status": "forbidden",
            "message": "محدوده شعبه کاربر مشخص نیست.",
            "policy_ref": "OPS-01",
        }

    if status is not None and status not in ("open", "cancelled"):
        return {
            "status": "invalid_input",
            "message": "وضعیت فیلتر فقط می‌تواند open یا cancelled باشد.",
        }

    name_pattern = f"%{customer_name.strip()}%" if customer_name and customer_name.strip() else None

    query = """
        SELECT
            p.id,
            p.customer_id,
            c.name AS customer_name,
            c.branch,
            p.service_id,
            s.name AS service_name,
            p.qty,
            p.unit_rial,
            p.discount_pct,
            p.gross_rial,
            p.net_rial,
            p.status,
            p.created_by,
            p.created_at,
            p.cancelled_by,
            p.cancelled_at,
            p.cancel_reason
        FROM app.proformas p
        JOIN source.customers c ON c.id = p.customer_id
        JOIN source.services s ON s.id = p.service_id
        WHERE (%(branch)s::text IS NULL OR c.branch = %(branch)s)
          AND (%(status)s::text IS NULL OR p.status = %(status)s)
          AND (%(name_pattern)s::text IS NULL OR c.name ILIKE %(name_pattern)s)
        ORDER BY p.id DESC
        LIMIT %(limit)s;
    """
    with get_conn() as conn:
        rows = conn.execute(
            query,
            {
                "branch": None if role == "admin" else branch,
                "status": status,
                "name_pattern": name_pattern,
                "limit": limit,
            },
        ).fetchall()

    items = [
        {
            "proforma_id": r["id"],
            "customer_id": r["customer_id"],
            "customer_name": r["customer_name"],
            "branch": r["branch"],
            "service_id": r["service_id"],
            "service_name": r["service_name"],
            "qty": int(r["qty"]),
            "unit_rial": int(r["unit_rial"]),
            "discount_pct": int(r["discount_pct"]),
            "gross_rial": int(r["gross_rial"]),
            "net_rial": int(r["net_rial"]),
            "status": r["status"],
            "created_by": r["created_by"],
            "created_at": r["created_at"].isoformat(),
            "cancelled_by": r["cancelled_by"],
            "cancelled_at": r["cancelled_at"].isoformat() if r["cancelled_at"] else None,
            "cancel_reason": r["cancel_reason"],
        }
        for r in rows
    ]

    return {
        "status": "ok",
        "branch": branch or "همه شعب",
        "count": len(items),
        "proformas": items,
        "currency": "ریال",
        "policy_ref": "OPS-01",
    }


def prepare_cancel_proforma(
    user_id: int,
    role: str,
    branch: str | None,
    session_id: UUID | str,
    proforma_id: int,
    cancel_reason: str | None = None,
) -> dict:
    """مرحله ۱ ابطال: نمایش مشخصات پیش‌فاکتور باز و ثبت در صف تأیید (بدون ابطال نهایی)."""
    if role != "sales_rep" or not branch:
        return {
            "status": "forbidden",
            "message": "ابطال پیش‌فاکتور فقط برای کارشناس فروش همان شعبه مجاز است.",
            "policy_ref": "OPS-01",
        }

    if not _is_int(proforma_id) or proforma_id <= 0:
        return {
            "status": "invalid_input",
            "message": "شناسه پیش‌فاکتور باید عدد صحیح مثبت باشد.",
        }

    sid = _parse_uuid(session_id)
    if sid is None:
        return {
            "status": "invalid_input",
            "message": "شناسه نشست معتبر نیست.",
        }

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                p.id, p.customer_id, c.name AS customer_name, c.branch,
                p.service_id, s.name AS service_name,
                p.qty, p.unit_rial, p.discount_pct, p.net_rial, p.status
            FROM app.proformas p
            JOIN source.customers c ON c.id = p.customer_id
            JOIN source.services s ON s.id = p.service_id
            WHERE p.id = %s;
            """,
            (proforma_id,),
        ).fetchone()

        if row is None:
            return {
                "status": "not_found",
                "message": f"پیش‌فاکتوری با شناسه {proforma_id} یافت نشد.",
            }

        if row["branch"] != branch:
            return {
                "status": "forbidden",
                "message": "این پیش‌فاکتور متعلق به شعبه شما نیست و مجوز ابطال آن را ندارید.",
                "policy_ref": "OPS-01",
            }

        if row["status"] != "open":
            return {
                "status": "already_cancelled",
                "proforma_id": proforma_id,
                "message": f"پیش‌فاکتور شماره {proforma_id} قبلاً ابطال شده است و باز نیست.",
                "policy_ref": "OPS-02",
            }

        payload = {
            "proforma_id": int(row["id"]),
            "customer_id": int(row["customer_id"]),
            "customer_name": row["customer_name"],
            "branch": row["branch"],
            "service_id": int(row["service_id"]),
            "service_name": row["service_name"],
            "qty": int(row["qty"]),
            "unit_rial": int(row["unit_rial"]),
            "discount_pct": int(row["discount_pct"]),
            "net_rial": int(row["net_rial"]),
            "cancel_reason": cancel_reason.strip() if cancel_reason else None,
        }

        with conn.transaction():
            conn.execute(
                """
                UPDATE app.pending_actions
                SET status = 'superseded'
                WHERE session_id = %s
                  AND user_id = %s
                  AND status = 'pending';
                """,
                (sid, user_id),
            )
            action = conn.execute(
                """
                INSERT INTO app.pending_actions (
                    session_id, user_id, action_type, payload, snapshot_unit_rial, status
                )
                VALUES (%s, %s, 'cancel_proforma', %s, NULL, 'pending')
                RETURNING id;
                """,
                (sid, user_id, Jsonb(payload)),
            ).fetchone()

    return {
        "status": "pending_confirmation",
        "requires_confirmation": True,
        "action_id": str(action["id"]),
        "action_type": "cancel_proforma",
        "summary": payload,
        "currency": "ریال",
        "message": f"پیش‌فاکتور باز شماره {proforma_id} آماده ابطال است؛ تا پیش از تأیید صریح شما ابطال نمی‌شود.",
        "policy_ref": "OPS-01, OPS-02",
    }


def _execute_cancel_proforma(conn, action: dict, user_id: int, branch: str) -> dict:
    """مرحله ۲ ابطال: تغییر وضعیت پیش‌فاکتور به cancelled با حفظ کامل سابقه."""
    payload = action["payload"]
    action_id = str(action["id"])
    proforma_id = int(payload["proforma_id"])

    # قفل فقط روی جدول app.proformas (چون app_user روی source.customers فقط دسترسی SELECT دارد)
    row = conn.execute(
        """
        SELECT p.id, p.status, c.branch
        FROM app.proformas p
        JOIN source.customers c ON c.id = p.customer_id
        WHERE p.id = %s
        FOR UPDATE OF p;
        """,
        (proforma_id,),
    ).fetchone()

    if row is None or row["branch"] != branch:
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "proforma_invalid",
            "message": "پیش‌فاکتور در شعبه شما معتبر نیست و درخواست ابطال منقضی شد.",
            "policy_ref": "OPS-01",
        }

    if row["status"] != "open":
        conn.execute(
            "UPDATE app.pending_actions SET status = 'expired' WHERE id = %s;",
            (action_id,),
        )
        return {
            "status": "expired",
            "reason": "already_cancelled",
            "proforma_id": proforma_id,
            "message": f"پیش‌فاکتور شماره {proforma_id} پیش‌تر ابطال شده است.",
            "policy_ref": "OPS-02",
        }

    conn.execute(
        """
        UPDATE app.proformas
        SET status = 'cancelled',
            cancelled_by = %s,
            cancelled_at = NOW(),
            cancel_reason = %s
        WHERE id = %s;
        """,
        (user_id, payload.get("cancel_reason"), proforma_id),
    )

    _mark_action_executed(conn, action_id, proforma_id)

    return {
        "status": "executed",
        "idempotent_replay": False,
        "action_id": action_id,
        "action_type": "cancel_proforma",
        "proforma_id": proforma_id,
        "summary": payload,
        "message": f"پیش‌فاکتور شماره {proforma_id} با موفقیت ابطال شد و سابقه آن محفوظ است.",
        "policy_ref": "OPS-02",
    }