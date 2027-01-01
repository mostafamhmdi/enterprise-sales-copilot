from collections.abc import Callable
from dataclasses import dataclass, field
import time
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from app.config import get_settings


class LLMClientError(RuntimeError):
    """خطای پایه هنگام شکست همه کلیدها و مدل‌های Gemini."""


class LLMQuotaExhaustedError(LLMClientError):
    """زمانی پرتاب می‌شود که سهمیه همه کلیدها و مدل‌ها تمام شده باشد."""


@dataclass
class LLMCallResult:
    response: Any
    text: str
    function_calls: list[Any]
    model: str
    key_index: int  # شماره کلید (۱، ۲، ...) بدون افشای خود کلید
    latency_ms: int
    token_usage: dict[str, int]
    fallback_events: list[dict[str, Any]] = field(default_factory=list)


def _extract_text(response: Any) -> str:
    """استخراج ایمن متن پاسخ بدون ایجاد هشدار هنگام وجود function_call."""
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return ""
    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) or []
    texts = [
        p.text
        for p in parts
        if getattr(p, "text", None) and not getattr(p, "thought", False)
    ]
    return "".join(texts).strip()


def _extract_token_usage(response: Any) -> dict[str, int]:
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return {"prompt_tokens": 0, "candidates_tokens": 0, "total_tokens": 0}
    return {
        "prompt_tokens": int(getattr(meta, "prompt_token_count", 0) or 0),
        "candidates_tokens": int(getattr(meta, "candidates_token_count", 0) or 0),
        "total_tokens": int(getattr(meta, "total_token_count", 0) or 0),
    }


def _classify_error(exc: Exception) -> str:
    """دسته‌بندی دقیق خطاها برای تفکیک سهمیه (تغییر کلید) از شلوغی مدل (تغییر مدل)."""
    code = getattr(exc, "code", None)
    msg = str(exc).upper()

    # ۱. خطای سهمیه / مصرف بیش از حد -> تغییر API Key
    if (
        code == 429
        or "RESOURCE_EXHAUSTED" in msg
        or "QUOTA" in msg
        or "USAGE EXCEEDED" in msg
        or "RATE_LIMIT" in msg
    ):
        return "quota"

    # ۲. خطای شلوغی مدل / تایم‌اوت سرور -> ۵ ثانیه صبر با همان کلید، سپس تغییر مدل
    if (
        code in (500, 502, 503, 504)
        or "HIGH DEMAND" in msg
        or "OVERLOADED" in msg
        or "UNAVAILABLE" in msg
        or "DEADLINE_EXCEEDED" in msg
        or isinstance(exc, TimeoutError)
    ):
        return "high_demand"

    # ۳. نامعتبر بودن کلید -> تغییر API Key
    if code in (401, 403) or "API_KEY_INVALID" in msg or ("INVALID_ARGUMENT" in msg and "API KEY" in msg):
        return "invalid_key"

    # ۴. موجود نبودن نام مدل -> تغییر مدل با همان کلید
    if code == 404 or "NOT_FOUND" in msg:
        return "model_not_found"

    return "other"


class GeminiClient:
    def __init__(
        self,
        api_keys: list[str] | None = None,
        models: list[str] | None = None,
        timeout_seconds: int | None = None,
        quota_cooldown_seconds: int | None = None,
        high_demand_retry_delay_seconds: float = 5.0,
        client_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        settings = get_settings()
        self.api_keys = api_keys if api_keys is not None else settings.resolved_llm_api_keys
        self.models = models if models is not None else settings.resolved_llm_models
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else settings.llm_timeout_seconds
        self.quota_cooldown_seconds = (
            quota_cooldown_seconds
            if quota_cooldown_seconds is not None
            else settings.llm_quota_cooldown_seconds
        )
        self.high_demand_retry_delay_seconds = high_demand_retry_delay_seconds

        if not self.api_keys:
            raise ValueError("هیچ کلید API برای Gemini در فایل .env تنظیم نشده است.")
        if not self.models:
            raise ValueError("هیچ مدلی برای Gemini در فایل .env تنظیم نشده است.")

        self._client_factory = client_factory or self._default_client_factory
        self._clients: dict[int, Any] = {}
        self._key_cursor: int = 0
        self._cooldown_until: dict[tuple[str, int], float] = {}

    @staticmethod
    def _default_client_factory(api_key: str, timeout_seconds: int) -> genai.Client:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=timeout_seconds * 1000),
        )

    def _get_client(self, key_idx: int) -> Any:
        if key_idx not in self._clients:
            self._clients[key_idx] = self._client_factory(
                self.api_keys[key_idx],
                self.timeout_seconds,
            )
        return self._clients[key_idx]

    def _pick_available_key(
        self,
        model_name: str,
        preferred_key_idx: int,
        tried_keys_for_model: set[int],
        invalid_keys: set[int],
        ignore_cooldown: bool,
    ) -> int | None:
        """انتخاب کلید فعال؛ اولویت اول همیشه با کلید فعلی است مگر اینکه سهمیه‌اش پر شده باشد."""
        now = time.monotonic()
        n = len(self.api_keys)
        for offset in range(n):
            idx = (preferred_key_idx + offset) % n
            if idx in invalid_keys or idx in tried_keys_for_model:
                continue
            if not ignore_cooldown and now < self._cooldown_until.get((model_name, idx), 0.0):
                continue
            return idx
        return None

    def generate(
        self,
        contents: Any,
        system_instruction: str | None = None,
        tools: list[Any] | None = None,
        temperature: float = 0.0,
    ) -> LLMCallResult:
        config_kwargs: dict[str, Any] = {"temperature": temperature}
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if tools:
            config_kwargs["tools"] = tools
            config_kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(
                disable=True
            )
        gen_config = types.GenerateContentConfig(**config_kwargs)

        fallback_events: list[dict[str, Any]] = []
        last_error: Exception | None = None
        saw_quota = False
        invalid_keys: set[int] = set()

        # دور اول با احترام به cooldown؛ اگر همه ترکیب‌ها در cooldown بودند، یک دور آزمایشی انجام می‌دهیم
        for ignore_cooldown in (False, True):
            tried_any = False
            preferred_key_idx = self._key_cursor

            for model_name in self.models:
                tried_keys_for_model: set[int] = set()

                while True:
                    key_idx = self._pick_available_key(
                        model_name=model_name,
                        preferred_key_idx=preferred_key_idx,
                        tried_keys_for_model=tried_keys_for_model,
                        invalid_keys=invalid_keys,
                        ignore_cooldown=ignore_cooldown,
                    )
                    if key_idx is None:
                        # کلید سالمی برای این مدل نمانده -> برو سراغ مدل بعدی
                        break

                    tried_any = True
                    client = self._get_client(key_idx)

                    # حلقه تلاش روی همین (مدل، کلید): فقط در high_demand یک بار پس از ۵ ثانیه تکرار می‌شود
                    high_demand_retried = False
                    move_to_next_model = False

                    while True:
                        started = time.perf_counter()
                        try:
                            response = client.models.generate_content(
                                model=model_name,
                                contents=contents,
                                config=gen_config,
                            )
                            latency_ms = int((time.perf_counter() - started) * 1000)
                            self._key_cursor = key_idx
                            return LLMCallResult(
                                response=response,
                                text=_extract_text(response),
                                function_calls=list(getattr(response, "function_calls", None) or []),
                                model=model_name,
                                key_index=key_idx + 1,
                                latency_ms=latency_ms,
                                token_usage=_extract_token_usage(response),
                                fallback_events=fallback_events,
                            )
                        except (genai_errors.APIError, TimeoutError, Exception) as exc:
                            kind = _classify_error(exc)
                            last_error = exc

                            # حالت ۱: شلوغی مدل (High Demand) -> ۵ ثانیه صبر با همان کلید، بعد تغییر مدل بدون تغییر کلید
                            if kind == "high_demand":
                                if not high_demand_retried:
                                    high_demand_retried = True
                                    fallback_events.append(
                                        {
                                            "model": model_name,
                                            "key_index": key_idx + 1,
                                            "reason": "high_demand_retry_wait",
                                            "wait_seconds": self.high_demand_retry_delay_seconds,
                                            "detail": str(exc)[:180],
                                        }
                                    )
                                    time.sleep(self.high_demand_retry_delay_seconds)
                                    continue

                                fallback_events.append(
                                    {
                                        "model": model_name,
                                        "key_index": key_idx + 1,
                                        "reason": "high_demand_switch_model",
                                        "detail": str(exc)[:180],
                                    }
                                )
                                # کلید (preferred_key_idx) عمداً عوض نمی‌شود! فقط مدل عوض می‌شود
                                move_to_next_model = True
                                break

                            # حالت ۲: اتمام سهمیه -> تغییر API Key روی همین مدل
                            if kind == "quota":
                                saw_quota = True
                                fallback_events.append(
                                    {
                                        "model": model_name,
                                        "key_index": key_idx + 1,
                                        "reason": "quota_switch_key",
                                        "detail": str(exc)[:180],
                                    }
                                )
                                self._cooldown_until[(model_name, key_idx)] = (
                                    time.monotonic() + self.quota_cooldown_seconds
                                )
                                tried_keys_for_model.add(key_idx)
                                preferred_key_idx = (key_idx + 1) % len(self.api_keys)
                                self._key_cursor = preferred_key_idx
                                break

                            # حالت ۳: کلید نامعتبر -> حذف کلید و رفتن به کلید بعدی
                            if kind == "invalid_key":
                                fallback_events.append(
                                    {
                                        "model": model_name,
                                        "key_index": key_idx + 1,
                                        "reason": "invalid_key_switch_key",
                                        "detail": str(exc)[:180],
                                    }
                                )
                                invalid_keys.add(key_idx)
                                preferred_key_idx = (key_idx + 1) % len(self.api_keys)
                                self._key_cursor = preferred_key_idx
                                break

                            # حالت ۴: مدل یافت نشد یا خطای دیگر -> تغییر مدل بدون تغییر کلید
                            fallback_events.append(
                                {
                                    "model": model_name,
                                    "key_index": key_idx + 1,
                                    "reason": kind,
                                    "detail": str(exc)[:180],
                                }
                            )
                            move_to_next_model = True
                            break

                    if move_to_next_model:
                        break

            if tried_any:
                break

        if saw_quota:
            raise LLMQuotaExhaustedError(
                f"سهمیه همه کلیدها و مدل‌های Gemini پر شده است. آخرین خطا: {last_error}"
            ) from last_error
        raise LLMClientError(
            f"فراخوانی Gemini روی همه کلیدها و مدل‌ها ناموفق بود. آخرین خطا: {last_error}"
        ) from last_error


_default_client: GeminiClient | None = None


def get_llm_client() -> GeminiClient:
    global _default_client
    if _default_client is None:
        _default_client = GeminiClient()
    return _default_client