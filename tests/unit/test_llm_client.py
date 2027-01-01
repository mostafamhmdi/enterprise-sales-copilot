from types import SimpleNamespace
from uuid import uuid4

from google.genai import types
import psycopg
import pytest

from app.agent.llm_client import GeminiClient
from app.agent.orchestrator import run_chat_turn
from app.agent.tools import UserContext, execute_tool
from app.config import get_settings
from app.db.session import get_conn
from app.services.instructions_service import list_instructions, set_instruction_active


def _make_fake_response(
    text: str | None = None,
    function_calls: list[tuple[str, dict]] | None = None,
):
    parts = []
    fc_objs = []
    if text:
        parts.append(types.Part.from_text(text=text))
    for name, args in (function_calls or []):
        parts.append(types.Part.from_function_call(name=name, args=args))
        fc_objs.append(SimpleNamespace(name=name, args=args))

    content = types.Content(role="model", parts=parts)
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=content)],
        function_calls=fc_objs,
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=20,
            total_token_count=120,
        ),
    )


@pytest.fixture
def test_chat_session():
    """ساخت نشست تستی و پاک‌سازی رکوردهای app.chat_turns همین تست در پایان."""
    sid = str(uuid4())
    yield sid

    settings = get_settings()
    with psycopg.connect(settings.database_admin_url) as conn:
        with conn.transaction():
            conn.execute("DELETE FROM app.chat_turns WHERE session_id = %s;", (sid,))


def test_high_demand_retries_same_key_then_switches_model_without_changing_key():
    """در خطای High Demand: تلاش مجدد با همان کلید، سپس تغییر مدل بدون تغییر کلید."""
    calls: list[tuple[str, str]] = []

    def fake_factory(api_key: str, timeout_seconds: int):
        def generate_content(model: str, contents, config):
            calls.append((api_key, model))
            if model == "m1":
                raise RuntimeError("503 UNAVAILABLE: This model is currently experiencing high demand.")
            return _make_fake_response(text="ok-from-m2")

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    client = GeminiClient(
        api_keys=["key1", "key2"],
        models=["m1", "m2"],
        high_demand_retry_delay_seconds=0.0,
        client_factory=fake_factory,
    )

    res = client.generate("سلام")
    assert res.text == "ok-from-m2"
    assert res.model == "m2"
    assert res.key_index == 1  # کلید نباید عوض شده باشد
    assert calls == [("key1", "m1"), ("key1", "m1"), ("key1", "m2")]
    assert [e["reason"] for e in res.fallback_events] == [
        "high_demand_retry_wait",
        "high_demand_switch_model",
    ]


def test_quota_exceeded_switches_key_on_same_model():
    """در خطای 429 Quota: فقط API Key روی همان مدل عوض شود؛ و پس از اتمام کلیدها مدل تغییر کند."""
    calls: list[tuple[str, str]] = []

    def fake_factory(api_key: str, timeout_seconds: int):
        def generate_content(model: str, contents, config):
            calls.append((api_key, model))
            if model == "m1" and api_key == "key1":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: You exceeded your current quota.")
            return _make_fake_response(text="ok-from-key2")

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    client = GeminiClient(
        api_keys=["key1", "key2"],
        models=["m1", "m2"],
        high_demand_retry_delay_seconds=0.0,
        client_factory=fake_factory,
    )

    res = client.generate("سلام")
    assert res.text == "ok-from-key2"
    assert res.model == "m1"
    assert res.key_index == 2
    assert calls == [("key1", "m1"), ("key2", "m1")]
    assert res.fallback_events[0]["reason"] == "quota_switch_key"


def test_execute_tool_enforces_user_context_over_injected_args():
    """حتی اگر مدل branch یا role جعلی بفرستد، execute_tool فقط UserContext را اعمال می‌کند."""
    analyst_ctx = UserContext(
        user_id=2,
        username="analyst_tehran",
        role="analyst",
        branch="تهران",
        session_id=str(uuid4()),
    )

    sales_res = execute_tool(
        "get_net_sales",
        {"start_date": "2026-12-01", "end_date": "2026-12-31", "branch": "اصفهان"},
        analyst_ctx,
    )
    assert sales_res["branch"] == "تهران"
    assert sales_res["net_sales_rial"] == 20_147_930_000

    proforma_res = execute_tool(
        "prepare_create_proforma",
        {
            "customer_name": "آریا گستر",
            "service_name": "اشتراک مالی",
            "users": 5,
            "months": 2,
            "role": "sales_rep",
        },
        analyst_ctx,
    )
    assert proforma_res["status"] == "forbidden"


def test_orchestrator_runs_real_tool_and_persists_trace(test_chat_session):
    """حلقه کامل Agent با ابزار واقعی دیتابیس، ذخیره Trace در app.chat_turns و جمع توکن‌ها."""
    step_counter = {"n": 0}

    def fake_factory(api_key: str, timeout_seconds: int):
        def generate_content(model: str, contents, config):
            step_counter["n"] += 1
            if step_counter["n"] == 1:
                return _make_fake_response(
                    function_calls=[
                        ("get_net_sales", {"start_date": "2026-12-01", "end_date": "2026-12-31"})
                    ]
                )
            return _make_fake_response(text="فروش خالص تهران در دسامبر ۲۰۲۶ برابر ۲۰,۱۴۷,۹۳۰,۰۰۰ ریال است.")

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    fake_client = GeminiClient(
        api_keys=["key1"],
        models=["m1"],
        client_factory=fake_factory,
    )
    ctx = UserContext(1, "sales_tehran", "sales_rep", "تهران", test_chat_session)

    result = run_chat_turn("فروش دسامبر چقدر بوده؟", ctx, llm_client=fake_client)

    assert "۲۰,۱۴۷,۹۳۰,۰۰۰" in result["assistant_message"]
    assert result["token_usage"]["total_tokens"] == 240  # دو فراخوانی ۱۲۰ توکنی
    assert len(result["trace"]["tool_calls"]) == 1
    assert result["trace"]["tool_calls"][0]["tool_name"] == "get_net_sales"
    assert result["trace"]["tool_calls"][0]["result"]["net_sales_rial"] == 20_147_930_000

    # تأیید ذخیره واقعی در جدول app.chat_turns
    with get_conn() as conn:
        saved = conn.execute(
            "SELECT user_message, assistant_message, trace FROM app.chat_turns WHERE id = %s;",
            (result["turn_id"],),
        ).fetchone()
    assert saved is not None
    assert saved["trace"]["tool_calls"][0]["tool_name"] == "get_net_sales"


def test_orchestrator_injects_dynamic_instruction_without_code_change(test_chat_session):
    """فعال شدن دستورالعمل display_toman باید بلافاصله وارد System Prompt نوبت بعدی شود."""
    captured_prompts: list[str] = []

    def fake_factory(api_key: str, timeout_seconds: int):
        def generate_content(model: str, contents, config):
            captured_prompts.append(config.system_instruction)
            return _make_fake_response(text="پاسخ به تومان آماده شد.")

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    fake_client = GeminiClient(api_keys=["key1"], models=["m1"], client_factory=fake_factory)
    ctx = UserContext(1, "sales_tehran", "sales_rep", "تهران", test_chat_session)

    original_state = next(
        (i["is_active"] for i in list_instructions() if i["code"] == "display_toman"),
        False,
    )
    try:
        set_instruction_active("display_toman", True)
        res = run_chat_turn("سلام", ctx, llm_client=fake_client)

        assert "display_toman" in res["trace"]["active_instructions"]
        assert "تومان" in captured_prompts[0]
    finally:
        set_instruction_active("display_toman", original_state)