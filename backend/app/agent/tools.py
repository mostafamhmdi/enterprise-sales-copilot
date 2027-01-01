from dataclasses import dataclass
from datetime import date
from typing import Any

from google.genai import types

from app.db.session import get_conn
from app.rag.parser import normalize_digits
from app.rag.retriever import search_knowledge
from app.services import proforma_service, reports_service


@dataclass(frozen=True)
class UserContext:
    """هویت تأییدشده کاربر از بیرون متن گفت‌وگو (تزریق‌شده توسط لایه Auth)."""

    user_id: int
    username: str
    role: str
    branch: str | None
    session_id: str


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    cleaned = normalize_digits(str(value).strip()).replace("/", "-")
    return date.fromisoformat(cleaned)


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("مقدار عددی نامعتبر است.")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return int(normalize_digits(str(value).strip()))


def _list_services_tool() -> dict[str, Any]:
    """فهرست خدمات شرکت به همراه شناسه، واحد، نرخ ریالی و وضعیت فعال بودن."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, name, unit, price_rial, active
            FROM source.services
            ORDER BY id ASC;
            """
        ).fetchall()
    return {
        "status": "ok",
        "services": [
            {
                "service_id": r["id"],
                "name": r["name"],
                "unit": r["unit"],
                "price_rial": int(r["price_rial"]),
                "active": bool(r["active"]),
            }
            for r in rows
        ],
        "currency": "ریال",
    }


def _obj_schema(
    properties: dict[str, types.Schema],
    required: list[str] | None = None,
) -> types.Schema:
    return types.Schema(
        type=types.Type.OBJECT,
        properties=properties,
        required=required or [],
    )


def get_gemini_tools() -> list[types.Tool]:
    """تعریف ابزارهای مجاز برای Gemini (بدون افشای پارامترهای هویتی user_id/role/branch)."""
    declarations = [
        types.FunctionDeclaration(
            name="list_services",
            description="دریافت فهرست کامل خدمات شرکت شامل شناسه (service_id)، نام، واحد، قیمت ریالی و وضعیت فعال/غیرفعال.",
            parameters=_obj_schema({}),
        ),
        types.FunctionDeclaration(
            name="get_net_sales",
            description="گزارش ۱: محاسبه فروش خالص شعبه کاربر در بازه تاریخی (شامل ابتدا و انتها) با فیلتر اختیاری روی شناسه خدمت.",
            parameters=_obj_schema(
                {
                    "start_date": types.Schema(type=types.Type.STRING, description="تاریخ شروع با قالب YYYY-MM-DD"),
                    "end_date": types.Schema(type=types.Type.STRING, description="تاریخ پایان با قالب YYYY-MM-DD"),
                    "service_id": types.Schema(type=types.Type.INTEGER, description="شناسه اختیاری خدمت"),
                },
                required=["start_date", "end_date"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_top_services",
            description="گزارش ۲: سه خدمت برتر شعبه کاربر بر اساس فروش خالص در بازه تاریخی.",
            parameters=_obj_schema(
                {
                    "start_date": types.Schema(type=types.Type.STRING, description="تاریخ شروع با قالب YYYY-MM-DD"),
                    "end_date": types.Schema(type=types.Type.STRING, description="تاریخ پایان با قالب YYYY-MM-DD"),
                    "limit": types.Schema(type=types.Type.INTEGER, description="تعداد خدمات برتر (پیش‌فرض ۳)"),
                },
                required=["start_date", "end_date"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_overdue_receivables",
            description="گزارش ۳: فهرست مشتریان دارای بدهی معوق شعبه کاربر و مانده هر کدام در تاریخ مبنا.",
            parameters=_obj_schema(
                {
                    "as_of_date": types.Schema(type=types.Type.STRING, description="تاریخ مبنای اختیاری YYYY-MM-DD (پیش‌فرض تاریخ مبنای سامانه)"),
                }
            ),
        ),
        types.FunctionDeclaration(
            name="get_active_customers_count",
            description="گزارش ۴: تعداد مشتریان فعال شعبه کاربر در بازه ۹۰ روزه منتهی به تاریخ مبنا.",
            parameters=_obj_schema(
                {
                    "as_of_date": types.Schema(type=types.Type.STRING, description="تاریخ مبنای اختیاری YYYY-MM-DD"),
                }
            ),
        ),
        types.FunctionDeclaration(
            name="compare_two_months_sales",
            description="گزارش ۵: مقایسه فروش خالص دو ماه در شعبه کاربر همراه با مبلغ و درصد تغییر.",
            parameters=_obj_schema(
                {
                    "year1": types.Schema(type=types.Type.INTEGER, description="سال ماه اول (مثلاً 2026)"),
                    "month1": types.Schema(type=types.Type.INTEGER, description="شماره ماه اول (۱ تا ۱۲)"),
                    "year2": types.Schema(type=types.Type.INTEGER, description="سال ماه دوم (مثلاً 2026)"),
                    "month2": types.Schema(type=types.Type.INTEGER, description="شماره ماه دوم (۱ تا ۱۲)"),
                    "service_id": types.Schema(type=types.Type.INTEGER, description="شناسه اختیاری خدمت"),
                },
                required=["year1", "month1", "year2", "month2"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_customer_purchase_history",
            description="گزارش ۶: سابقه خرید یک مشتری در شعبه کاربر در بازه زمانی مشخص (تاریخ، خدمت و مبلغ خالص).",
            parameters=_obj_schema(
                {
                    "start_date": types.Schema(type=types.Type.STRING, description="تاریخ شروع با قالب YYYY-MM-DD"),
                    "end_date": types.Schema(type=types.Type.STRING, description="تاریخ پایان با قالب YYYY-MM-DD"),
                    "customer_id": types.Schema(type=types.Type.INTEGER, description="شناسه اختیاری مشتری"),
                    "customer_name": types.Schema(type=types.Type.STRING, description="نام یا بخشی از نام مشتری"),
                },
                required=["start_date", "end_date"],
            ),
        ),
        types.FunctionDeclaration(
            name="prepare_create_proforma",
            description="مرحله اول ثبت پیش‌فاکتور: بررسی مجوز، فعال بودن خدمت، سقف تخفیف و ثبت پیش‌نویس برای تأیید صریح کاربر (هنوز نهایی نمی‌شود).",
            parameters=_obj_schema(
                {
                    "customer_id": types.Schema(type=types.Type.INTEGER, description="شناسه اختیاری مشتری"),
                    "customer_name": types.Schema(type=types.Type.STRING, description="نام مشتری"),
                    "service_id": types.Schema(type=types.Type.INTEGER, description="شناسه اختیاری خدمت"),
                    "service_name": types.Schema(type=types.Type.STRING, description="نام خدمت"),
                    "qty": types.Schema(type=types.Type.INTEGER, description="تعداد برای خدمات غیراشتراکی یا مجموع تعداد"),
                    "users": types.Schema(type=types.Type.INTEGER, description="تعداد کاربران برای خدمات اشتراکی"),
                    "months": types.Schema(type=types.Type.INTEGER, description="تعداد ماه‌ها برای خدمات اشتراکی"),
                    "discount_pct": types.Schema(type=types.Type.INTEGER, description="درصد تخفیف درخواستی (عدد صحیح، پیش‌فرض ۰)"),
                }
            ),
        ),
        types.FunctionDeclaration(
            name="prepare_cancel_proforma",
            description="مرحله اول ابطال پیش‌فاکتور: نمایش مشخصات پیش‌فاکتور باز و ثبت در صف تأیید صریح کاربر.",
            parameters=_obj_schema(
                {
                    "proforma_id": types.Schema(type=types.Type.INTEGER, description="شناسه پیش‌فاکتور باز"),
                    "cancel_reason": types.Schema(type=types.Type.STRING, description="علت اختیاری ابطال"),
                },
                required=["proforma_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="confirm_action",
            description="مرحله دوم و نهایی: اجرای تراکنشی درخواست ثبت یا ابطال پیش‌فاکتور فقط پس از تأیید صریح کاربر.",
            parameters=_obj_schema(
                {
                    "action_id": types.Schema(type=types.Type.STRING, description="شناسه UUID پیش‌نویس بازگردانده‌شده از مرحله prepare"),
                },
                required=["action_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_action_status",
            description="استعلام وضعیت واقعی یک عملیات پیش‌فاکتور از پایگاه داده (برای مواقع نامشخص یا قطع ارتباط).",
            parameters=_obj_schema(
                {
                    "action_id": types.Schema(type=types.Type.STRING, description="شناسه UUID عملیات"),
                },
                required=["action_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_proformas",
            description="مشاهده فهرست پیش‌فاکتورهای شعبه کاربر (باز یا ابطال‌شده).",
            parameters=_obj_schema(
                {
                    "status": types.Schema(type=types.Type.STRING, description="فیلتر اختیاری وضعیت: open یا cancelled"),
                    "customer_name": types.Schema(type=types.Type.STRING, description="فیلتر اختیاری نام مشتری"),
                    "limit": types.Schema(type=types.Type.INTEGER, description="حداکثر تعداد رکورد (پیش‌فرض ۵۰)"),
                }
            ),
        ),
        types.FunctionDeclaration(
            name="search_knowledge",
            description="جستجو در پایگاه دانش و اسناد سیاستی شرکت با فیلتر زمانی (پشتیبانی از قوانین امروز، تاریخی و مقایسه).",
            parameters=_obj_schema(
                {
                    "query": types.Schema(type=types.Type.STRING, description="متن پرسش سیاستی به فارسی"),
                    "target_date": types.Schema(type=types.Type.STRING, description="تاریخ اختیاری YYYY-MM-DD برای بررسی اعتبار سند در آن روز"),
                    "include_history": types.Schema(type=types.Type.BOOLEAN, description="برای پرسش‌های مقایسه‌ای یا تاریخی برابر true"),
                    "top_k": types.Schema(type=types.Type.INTEGER, description="تعداد اسناد برتر (پیش‌فرض ۳)"),
                },
                required=["query"],
            ),
        ),
    ]
    return [types.Tool(function_declarations=declarations)]


def execute_tool(tool_name: str, args: dict[str, Any] | None, ctx: UserContext) -> dict[str, Any]:
    """اجرای ایمن ابزار با تزریق اجباری هویت کاربر از UserContext."""
    raw = dict(args or {})

    try:
        if tool_name == "list_services":
            return _list_services_tool()

        if tool_name == "search_knowledge":
            return search_knowledge(
                query=str(raw.get("query", "")),
                target_date=_parse_date(raw.get("target_date")),
                include_history=bool(raw.get("include_history", False)),
                top_k=_to_int(raw.get("top_k")) or 3,
            )

        # ابزارهای گزارش‌گیری عددی (نیازمند شعبه مشخص در UserContext)
        if tool_name in {
            "get_net_sales",
            "get_top_services",
            "get_overdue_receivables",
            "get_active_customers_count",
            "compare_two_months_sales",
            "get_customer_purchase_history",
        }:
            if not ctx.branch:
                return {
                    "status": "forbidden",
                    "message": "برای اجرای گزارش‌های شعبه‌ای، کاربر باید به یک شعبه مشخص متصل باشد.",
                    "policy_ref": "OPS-01",
                }

            if tool_name == "get_net_sales":
                return reports_service.get_net_sales(
                    branch=ctx.branch,
                    start_date=_parse_date(raw["start_date"]),
                    end_date=_parse_date(raw["end_date"]),
                    service_id=_to_int(raw.get("service_id")),
                )

            if tool_name == "get_top_services":
                return reports_service.get_top_services(
                    branch=ctx.branch,
                    start_date=_parse_date(raw["start_date"]),
                    end_date=_parse_date(raw["end_date"]),
                    limit=_to_int(raw.get("limit")) or 3,
                )

            if tool_name == "get_overdue_receivables":
                return reports_service.get_overdue_receivables(
                    branch=ctx.branch,
                    as_of_date=_parse_date(raw.get("as_of_date")),
                )

            if tool_name == "get_active_customers_count":
                return reports_service.get_active_customers_count(
                    branch=ctx.branch,
                    as_of_date=_parse_date(raw.get("as_of_date")),
                )

            if tool_name == "compare_two_months_sales":
                return reports_service.compare_two_months_sales(
                    branch=ctx.branch,
                    year1=_to_int(raw["year1"]),
                    month1=_to_int(raw["month1"]),
                    year2=_to_int(raw["year2"]),
                    month2=_to_int(raw["month2"]),
                    service_id=_to_int(raw.get("service_id")),
                )

            if tool_name == "get_customer_purchase_history":
                return reports_service.get_customer_purchase_history(
                    branch=ctx.branch,
                    start_date=_parse_date(raw["start_date"]),
                    end_date=_parse_date(raw["end_date"]),
                    customer_id=_to_int(raw.get("customer_id")),
                    customer_name=raw.get("customer_name"),
                )

        # ابزارهای عملیاتی پیش‌فاکتور (تزریق کامل user_id، role، branch و session_id از بیرون)
        if tool_name == "prepare_create_proforma":
            return proforma_service.prepare_create_proforma(
                user_id=ctx.user_id,
                role=ctx.role,
                branch=ctx.branch,
                session_id=ctx.session_id,
                customer_id=_to_int(raw.get("customer_id")),
                customer_name=raw.get("customer_name"),
                service_id=_to_int(raw.get("service_id")),
                service_name=raw.get("service_name"),
                qty=_to_int(raw.get("qty")),
                users=_to_int(raw.get("users")),
                months=_to_int(raw.get("months")),
                discount_pct=_to_int(raw.get("discount_pct")),
            )

        if tool_name == "prepare_cancel_proforma":
            return proforma_service.prepare_cancel_proforma(
                user_id=ctx.user_id,
                role=ctx.role,
                branch=ctx.branch,
                session_id=ctx.session_id,
                proforma_id=_to_int(raw["proforma_id"]),
                cancel_reason=raw.get("cancel_reason"),
            )

        if tool_name == "confirm_action":
            return proforma_service.confirm_action(
                user_id=ctx.user_id,
                role=ctx.role,
                branch=ctx.branch,
                action_id=str(raw["action_id"]),
            )

        if tool_name == "get_action_status":
            return proforma_service.get_action_status(
                user_id=ctx.user_id,
                role=ctx.role,
                action_id=str(raw["action_id"]),
            )

        if tool_name == "list_proformas":
            return proforma_service.list_proformas(
                role=ctx.role,
                branch=ctx.branch,
                status=raw.get("status"),
                customer_name=raw.get("customer_name"),
                limit=_to_int(raw.get("limit")) or 50,
            )

        return {
            "status": "unknown_tool",
            "message": f"ابزار «{tool_name}» تعریف نشده است.",
        }

    except (KeyError, ValueError, TypeError) as exc:
        return {
            "status": "invalid_input",
            "message": f"پارامتر ورودی ابزار «{tool_name}» نامعتبر است: {exc}",
        }