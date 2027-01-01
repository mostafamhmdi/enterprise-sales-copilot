import time
from typing import Any

from google.genai import types
from psycopg.types.json import Jsonb

from app.agent.llm_client import (
    GeminiClient,
    LLMClientError,
    LLMQuotaExhaustedError,
    get_llm_client,
)
from app.agent.prompts import build_system_prompt
from app.agent.tools import UserContext, execute_tool, get_gemini_tools
from app.config import get_settings
from app.db.session import get_conn
from app.services.instructions_service import get_active_instructions

MAX_TOOL_STEPS = 6
HISTORY_TURNS_LIMIT = 10


def _load_chat_history(session_id: str, user_id: int, limit: int = HISTORY_TURNS_LIMIT) -> list[dict]:
    """بارگذاری آخرین نوبت‌های گفت‌وگو برای حفظ زمینه در چت چندنوبتی."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT user_message, assistant_message
            FROM (
                SELECT id, user_message, assistant_message
                FROM app.chat_turns
                WHERE session_id = %s AND user_id = %s
                ORDER BY id DESC
                LIMIT %s
            ) recent
            ORDER BY id ASC;
            """,
            (session_id, user_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def _get_active_pending_action(session_id: str, user_id: int) -> dict | None:
    """بررسی وجود پیش‌نویس در انتظار تأیید در نشست فعلی برای دقت در مکالمه چندنوبتی."""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id, action_type, payload, created_at
            FROM app.pending_actions
            WHERE session_id = %s
              AND user_id = %s
              AND status = 'pending'
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            (session_id, user_id),
        ).fetchone()
    if row is None:
        return None
    return {
        "action_id": str(row["id"]),
        "action_type": row["action_type"],
        "payload": row["payload"],
    }


def _save_chat_turn(
    ctx: UserContext,
    user_message: str,
    assistant_message: str,
    trace: dict[str, Any],
    latency_ms: int,
    token_usage: dict[str, int],
) -> int:
    """ذخیره نوبت گفت‌وگو و مسیر کامل اجرا (Trace) در دیتابیس."""
    with get_conn() as conn:
        with conn.transaction():
            row = conn.execute(
                """
                INSERT INTO app.chat_turns (
                    session_id, user_id, user_message, assistant_message,
                    trace, latency_ms, token_usage
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """,
                (
                    ctx.session_id,
                    ctx.user_id,
                    user_message,
                    assistant_message,
                    Jsonb(trace),
                    latency_ms,
                    Jsonb(token_usage),
                ),
            ).fetchone()
    return int(row["id"])


def _extract_model_content(response: Any, function_calls: list[Any]) -> types.Content:
    """حفظ دقیق Content بازگشتی مدل (شامل thought_signature در مدل‌های جدید Gemini)."""
    candidates = getattr(response, "candidates", None) or []
    if candidates and getattr(candidates[0], "content", None) is not None:
        return candidates[0].content

    parts = [
        types.Part.from_function_call(
            name=fc.name,
            args=dict(getattr(fc, "args", None) or {}),
        )
        for fc in function_calls
    ]
    return types.Content(role="model", parts=parts)


def run_chat_turn(
    user_message: str,
    ctx: UserContext,
    llm_client: GeminiClient | None = None,
    max_steps: int = MAX_TOOL_STEPS,
) -> dict[str, Any]:
    """اجرای یک نوبت کامل گفت‌وگو: بارگذاری زمینه، حلقه ابزارها، تولید پاسخ و ثبت Trace."""
    started = time.perf_counter()
    settings = get_settings()
    client = llm_client or get_llm_client()

    # ۱. خواندن دستورالعمل‌های فعال مدیر و تاریخچه نشست
    active_instructions = get_active_instructions()
    history_rows = _load_chat_history(ctx.session_id, ctx.user_id)
    pending_action = _get_active_pending_action(ctx.session_id, ctx.user_id)

    # ۲. ساخت System Prompt (به‌علاوه یادآوری پیش‌نویس بازِ فعلی در صورت وجود)
    system_prompt = build_system_prompt(
        user_role=ctx.role,
        user_branch=ctx.branch,
        as_of_date=settings.as_of_date,
        active_instructions=active_instructions,
    )
    if pending_action is not None:
        system_prompt += (
            "\n\n## وضعیت صف تأیید این نشست (فقط جهت ارجاع در صورت تأیید صریح کاربر)\n"
            f"- یک درخواست منتظر تأیید فعال وجود دارد: action_id=`{pending_action['action_id']}` | "
            f"نوع: `{pending_action['action_type']}` | جزئیات: {pending_action['payload']}\n"
            "- فقط اگر کاربر در همین پیام صریحاً آن را تأیید کرد `confirm_action` را صدا بزن؛ "
            "اگر جزئیات را تغییر داد یا درخواست جدیدی داد، دوباره مرحله `prepare` را اجرا کن."
        )

    # ۳. آماده‌سازی کاتالوگ ابزارها و تاریخچه گفت‌وگو در قالب google-genai
    tools = get_gemini_tools()
    contents: list[types.Content] = []
    for row in history_rows:
        contents.append(
            types.Content(role="user", parts=[types.Part.from_text(text=row["user_message"])])
        )
        contents.append(
            types.Content(role="model", parts=[types.Part.from_text(text=row["assistant_message"])])
        )
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_message)]))

    # ساختار Trace برای شفافیت و نمایش در داشبورد
    trace: dict[str, Any] = {
        "user": {
            "user_id": ctx.user_id,
            "username": ctx.username,
            "role": ctx.role,
            "branch": ctx.branch,
        },
        "active_instructions": [inst["code"] for inst in active_instructions],
        "model_calls": [],
        "tool_calls": [],
        "retrieved_docs": [],
        "error": None,
    }
    total_tokens = {"prompt_tokens": 0, "candidates_tokens": 0, "total_tokens": 0}
    assistant_message = ""

    # ۴. حلقه اصلی Agent (فراخوانی LLM <-> اجرای ابزار روی دیتابیس محلی)
    try:
        for step in range(1, max_steps + 1):
            llm_res = client.generate(
                contents=contents,
                system_instruction=system_prompt,
                tools=tools,
                temperature=0.0,
            )

            for k in total_tokens:
                total_tokens[k] += llm_res.token_usage.get(k, 0)

            trace["model_calls"].append(
                {
                    "step": step,
                    "model": llm_res.model,
                    "key_index": llm_res.key_index,
                    "latency_ms": llm_res.latency_ms,
                    "token_usage": llm_res.token_usage,
                    "fallback_events": llm_res.fallback_events,
                    "function_call_count": len(llm_res.function_calls),
                }
            )

            # اگر مدل درخواستی برای اجرا نداشت، پاسخ نهایی فارسی آماده است
            if not llm_res.function_calls:
                assistant_message = llm_res.text or "پاسخی از مدل دریافت نشد."
                break

            # افزودن پیام دقیق مدل (با حفظ thought_signature) به کانتکست
            contents.append(_extract_model_content(llm_res.response, llm_res.function_calls))

            # اجرای ابزارهای درخواستی مدل روی سیستم خودمان با تزریق امن UserContext
            response_parts: list[types.Part] = []
            for fc in llm_res.function_calls:
                tool_name = fc.name
                tool_args = dict(getattr(fc, "args", None) or {})
                tool_result = execute_tool(tool_name, tool_args, ctx)

                trace["tool_calls"].append(
                    {
                        "step": step,
                        "tool_name": tool_name,
                        "args": tool_args,
                        "status": tool_result.get("status", "ok"),
                        "policy_ref": tool_result.get("policy_ref"),
                        "result": tool_result,
                    }
                )

                # استخراج اسناد RAG در یک فیلد مجزا برای نمایش خواناتر در Trace
                if tool_name == "search_knowledge" and tool_result.get("documents"):
                    for doc in tool_result["documents"]:
                        trace["retrieved_docs"].append(
                            {
                                "doc_id": doc["doc_id"],
                                "title": doc["title"],
                                "validity": doc["validity"],
                                "score": doc["score"],
                            }
                        )

                response_parts.append(
                    types.Part.from_function_response(
                        name=tool_name,
                        response=tool_result,
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))
        else:
            assistant_message = (
                "درخواست شما نیازمند گام‌های پردازشی بیش از حد مجاز شد. "
                "لطفاً پرسش خود را دقیق‌تر یا در دو پیام جداگانه مطرح کنید."
            )
            trace["error"] = "max_tool_steps_exceeded"

    except LLMQuotaExhaustedError as exc:
        trace["error"] = f"quota_exhausted: {exc}"
        assistant_message = (
            "سهمیه فعلی سرویس مدل زبانی تکمیل شده است و امکان پردازش این پیام در لحظه وجود ندارد. "
            "لطفاً کمی بعد دوباره تلاش کنید."
        )
    except LLMClientError as exc:
        trace["error"] = f"llm_error: {exc}"
        assistant_message = (
            "در برقراری ارتباط با سرویس مدل زبانی خطایی رخ داد. "
            "لطفاً لحظاتی دیگر دوباره تلاش کنید."
        )

    total_latency_ms = int((time.perf_counter() - started) * 1000)

    # ۵. ثبت نوبت گفت‌وگو و Trace در دیتابیس
    turn_id = _save_chat_turn(
        ctx=ctx,
        user_message=user_message,
        assistant_message=assistant_message,
        trace=trace,
        latency_ms=total_latency_ms,
        token_usage=total_tokens,
    )

    return {
        "turn_id": turn_id,
        "session_id": ctx.session_id,
        "assistant_message": assistant_message,
        "latency_ms": total_latency_ms,
        "token_usage": total_tokens,
        "trace": trace,
    }