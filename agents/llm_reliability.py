"""Bounded timeout, retry, rate-limit, and fallback controller for Groq via LiteLLM."""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
from collections.abc import AsyncGenerator, Callable
from email.utils import parsedate_to_datetime
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.models.lite_llm import LiteLlm
from pydantic import Field, PrivateAttr
from typing_extensions import override

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _import_litellm() -> Any:
    """Import litellm lazily so module import never triggers dotenv side effects."""
    import litellm

    return litellm


def _import_openai() -> Any:
    """Import openai lazily alongside litellm."""
    import openai

    return openai


def validate_groq_model(model_name: str) -> str:
    """Validate that model_name uses the groq/ prefix and resolves to provider 'groq'."""
    cleaned = (model_name or "").strip()
    if not cleaned.startswith("groq/") or len(cleaned) <= len("groq/"):
        raise ValueError(
            f"Invalid Groq model '{model_name}': expected 'groq/<model_id>'."
        )
    litellm = _import_litellm()
    try:
        provider_info = litellm.get_llm_provider(cleaned)
        provider = provider_info[1] if isinstance(provider_info, (tuple, list)) else ""
    except Exception as exc:
        raise ValueError(f"Unrecognized Groq model '{cleaned}': {exc}") from exc
    if str(provider).lower() != "groq":
        raise ValueError(
            f"Model '{cleaned}' resolved to provider '{provider}', expected 'groq'."
        )
    return cleaned


def is_known_groq_model(model_name: str) -> bool:
    """Return True if model_name is a valid Groq model known to LiteLLM's catalog."""
    try:
        cleaned = validate_groq_model(model_name)
    except ValueError:
        return False
    litellm = _import_litellm()
    groq_models = set(getattr(litellm, "groq_models", ()))
    model_cost = getattr(litellm, "model_cost", {})
    stripped = cleaned.removeprefix("groq/")
    return cleaned in groq_models or cleaned in model_cost or stripped in model_cost


def validate_fallback_groq_model(
    fallback_model: str | None, primary_model: str
) -> str | None:
    """Return validated Groq fallback model if distinct and supported, else None."""
    if not fallback_model or not fallback_model.strip():
        return None
    cleaned = fallback_model.strip()
    if cleaned == primary_model.strip():
        return None
    if not is_known_groq_model(cleaned):
        logger.warning(
            "Configured fallback_model_name '%s' is not a valid supported Groq model; fallback disabled.",
            cleaned,
        )
        return None
    return cleaned


def is_retryable_llm_error(exc: BaseException) -> bool:
    """Classify transient rate-limit/timeout/connection/5xx errors vs permanent errors."""
    litellm = _import_litellm()
    openai = _import_openai()
    non_retryable = (
        asyncio.CancelledError,
        litellm.AuthenticationError,
        openai.AuthenticationError,
        litellm.PermissionDeniedError,
        openai.PermissionDeniedError,
        litellm.BadRequestError,
        openai.BadRequestError,
        litellm.UnprocessableEntityError,
        openai.UnprocessableEntityError,
        ValueError,
        TypeError,
    )
    if isinstance(exc, non_retryable):
        return False
    retryable = (
        litellm.RateLimitError,
        openai.RateLimitError,
        litellm.Timeout,
        openai.APITimeoutError,
        asyncio.TimeoutError,
        TimeoutError,
        litellm.APIConnectionError,
        openai.APIConnectionError,
        ConnectionError,
        OSError,
        litellm.InternalServerError,
        openai.InternalServerError,
        litellm.ServiceUnavailableError,
    )
    if isinstance(exc, retryable):
        return True
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in _RETRYABLE_STATUS_CODES or status_code >= 500
    return False


def _lookup_retry_after_header(headers: Any) -> Any:
    """Read Retry-After header case-insensitively from HTTP header mappings."""
    if hasattr(headers, "get"):
        for key in ("retry-after", "Retry-After"):
            raw = headers.get(key)
            if raw is not None:
                return raw
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                return value
    return None


def extract_retry_after_seconds(
    exc: BaseException,
    *,
    max_delay: float,
    now: datetime.datetime | None = None,
) -> float | None:
    """Extract Retry-After delay (delta-seconds or HTTP-date), validated and clamped.

    Returns None when absent, malformed, or non-finite (NaN/Inf). Negative
    numeric values and past HTTP-dates clamp to 0.0; valid delays clamp to max_delay.
    """
    if not math.isfinite(max_delay) or max_delay < 0:
        return None

    headers = getattr(exc, "headers", None)
    if headers is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
    if not headers:
        return None

    raw_val = _lookup_retry_after_header(headers)
    if raw_val is None or isinstance(raw_val, bool):
        return None

    text = str(raw_val).strip()
    if not text:
        return None

    parsed: float | None = None
    try:
        candidate = float(text)
    except (ValueError, TypeError):
        candidate = None

    if candidate is not None:
        if not math.isfinite(candidate):
            return None
        parsed = candidate
    else:
        try:
            dt = parsedate_to_datetime(text)
        except (ValueError, TypeError, OverflowError):
            return None
        if dt is None or dt.tzinfo is None:
            return None
        reference = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=datetime.timezone.utc)
        delta = (dt.astimezone(datetime.timezone.utc) - reference.astimezone(datetime.timezone.utc)).total_seconds()
        if not math.isfinite(delta):
            return None
        parsed = delta

    if parsed <= 0:
        return 0.0
    return min(parsed, max_delay)


def classify_llm_error(exc: BaseException) -> Any:
    """Map an upstream LLM/provider exception into a safe, typed AppError or None.

    Never exposes raw provider messages, credentials, or response bodies.
    """
    from app.exceptions import (
        ProviderBadRequestError,
        ProviderConfigurationError,
        ProviderRateLimitError,
        ProviderTimeoutError,
        ProviderUnavailableError,
    )

    litellm = _import_litellm()
    openai = _import_openai()
    status_code = getattr(exc, "status_code", None)
    code_int = status_code if isinstance(status_code, int) else None

    if (
        isinstance(
            exc,
            (
                litellm.AuthenticationError,
                openai.AuthenticationError,
                litellm.PermissionDeniedError,
                openai.PermissionDeniedError,
            ),
        )
        or code_int in {401, 403}
    ):
        return ProviderConfigurationError(
            "The AI assistant is temporarily misconfigured. Your data remains safe."
        )

    if (
        isinstance(
            exc,
            (
                litellm.BadRequestError,
                openai.BadRequestError,
                litellm.UnprocessableEntityError,
                openai.UnprocessableEntityError,
            ),
        )
        or code_int in {400, 422}
    ):
        return ProviderBadRequestError(
            "The AI service could not process this request."
        )

    if (
        isinstance(exc, (litellm.RateLimitError, openai.RateLimitError))
        or code_int == 429
    ):
        retry_after = extract_retry_after_seconds(exc, max_delay=60.0)
        return ProviderRateLimitError(
            "The AI service is temporarily busy. Please try again shortly.",
            retry_after_seconds=retry_after,
        )

    if (
        isinstance(
            exc,
            (asyncio.TimeoutError, TimeoutError, litellm.Timeout, openai.APITimeoutError),
        )
        or code_int == 408
    ):
        return ProviderTimeoutError(
            "The AI request timed out. Please try again."
        )

    if (
        isinstance(
            exc,
            (
                litellm.APIConnectionError,
                openai.APIConnectionError,
                ConnectionError,
                litellm.InternalServerError,
                openai.InternalServerError,
                litellm.ServiceUnavailableError,
            ),
        )
        or (code_int is not None and code_int >= 500)
    ):
        return ProviderUnavailableError(
            "The AI service is temporarily unavailable. Please try again."
        )

    return None


def compute_backoff_delay(
    attempt: int,
    *,
    base_delay: float,
    max_delay: float,
    exc: BaseException,
) -> float:
    """Compute bounded delay respecting Retry-After when supplied."""
    retry_after = extract_retry_after_seconds(exc, max_delay=max_delay)
    if retry_after is not None:
        return retry_after
    return min(max_delay, base_delay * (2**attempt))


class ReliableGroqLlm(BaseLlm):
    """ADK BaseLlm wrapper providing bounded timeouts, retries, and validated Groq fallback."""

    fallback_model: str | None = None
    api_key: str | None = Field(default=None, exclude=True)
    request_timeout_seconds: float = 25.0
    max_retries: int = 2
    retry_base_delay_seconds: float = 0.5
    retry_max_delay_seconds: float = 8.0
    llm_factory: Callable[[str], BaseLlm] | None = Field(default=None, exclude=True)

    _primary_llm: BaseLlm | None = PrivateAttr(default=None)
    _validated_fallback: str | None = PrivateAttr(default=None)
    _last_model_used: str = PrivateAttr(default="")

    def model_post_init(self, __context: Any) -> None:
        validate_groq_model(self.model)
        self._validated_fallback = validate_fallback_groq_model(
            self.fallback_model, self.model
        )
        self._last_model_used = self.model
        self._primary_llm = self._build_client(self.model)

    def _build_client(self, target_model: str) -> BaseLlm:
        if self.llm_factory is not None:
            return self.llm_factory(target_model)
        kwargs: dict[str, Any] = {
            "timeout": self.request_timeout_seconds,
            "num_retries": 0,
        }
        if self.api_key:
            kwargs["api_key"] = self.api_key
        return LiteLlm(model=target_model, **kwargs)

    @property
    def _additional_args(self) -> dict[str, Any]:
        """Expose underlying LiteLlm _additional_args for inspection/testing."""
        if self._primary_llm is not None and hasattr(self._primary_llm, "_additional_args"):
            return dict(getattr(self._primary_llm, "_additional_args"))
        args: dict[str, Any] = {
            "timeout": self.request_timeout_seconds,
            "num_retries": 0,
        }
        if self.api_key:
            args["api_key"] = self.api_key
        return args

    @property
    @override
    def capabilities(self):  # type: ignore[override]
        if self._primary_llm is not None:
            return self._primary_llm.capabilities
        return super().capabilities

    async def _invoke_once(
        self, client: BaseLlm, llm_request: LlmRequest, stream: bool
    ) -> list[LlmResponse]:
        responses: list[LlmResponse] = []
        async for item in client.generate_content_async(llm_request, stream=stream):
            responses.append(item)
        return responses

    @override
    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        primary_client = self._primary_llm or self._build_client(self.model)
        last_exc: BaseException | None = None

        for attempt in range(self.max_retries + 1):
            try:
                responses = await self._invoke_once(primary_client, llm_request, stream)
                self._last_model_used = self.model
                for resp in responses:
                    yield resp
                return
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                last_exc = exc
                if not is_retryable_llm_error(exc):
                    raise
                if attempt < self.max_retries:
                    delay = compute_backoff_delay(
                        attempt,
                        base_delay=self.retry_base_delay_seconds,
                        max_delay=self.retry_max_delay_seconds,
                        exc=exc,
                    )
                    logger.warning(
                        "Transient LLM error (%s) on model=%s attempt=%d/%d; retrying in %.2fs.",
                        type(exc).__name__,
                        self.model,
                        attempt + 1,
                        self.max_retries + 1,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)

        if self._validated_fallback is not None:
            logger.warning(
                "Primary model=%s exhausted retries (%s); attempting validated fallback=%s.",
                self.model,
                type(last_exc).__name__ if last_exc else "error",
                self._validated_fallback,
            )
            fallback_client = self._build_client(self._validated_fallback)
            responses = await self._invoke_once(fallback_client, llm_request, stream)
            self._last_model_used = self._validated_fallback
            for resp in responses:
                yield resp
            return

        if last_exc is not None:
            raise last_exc
