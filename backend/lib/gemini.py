"""Google Gemini (free tier) — the single place the app talks to the AI.

Key:   GEMINI_API_KEY  (backend .env only, never in code / logs / git)
Model: GEMINI_MODEL    (default gemini-3.1-flash-lite — free tier, accepts images)
Every failure becomes an AIError with a friendly, user-facing message.
"""

import asyncio
import logging
import os
import time

import httpx
from google import genai
from google.genai import errors, types

logger = logging.getLogger(__name__)

# gemini-3.5-flash's free tier is only ~20 requests/day, which is too small for an
# app. gemini-3.1-flash-lite is multimodal (images + text), supports structured
# output and function calling, and has a much larger free quota.
DEFAULT_MODEL = "gemini-3.1-flash-lite"

FRIENDLY = {
    "busy": "AI is busy, please try again in a minute.",
    "key": "The AI service is not set up correctly (check GEMINI_API_KEY in backend/.env).",
    "offline": "Cannot reach the AI service. Check your internet connection and try again.",
    "invalid": "The AI could not read this clearly. Please retake a sharper, well-lit photo or add a short description.",
    "error": "The AI service had a problem. Please try again.",
    "geo": "The AI model is not available from the server's region. Please try again later.",
    "missing": "The AI model is not available right now. Please try again later.",
}
HTTP_STATUS = {
    "busy": 429,
    "key": 503,
    "offline": 503,
    "invalid": 422,
    "error": 502,
    "geo": 503,
    "missing": 502,
}


class AIError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.message = FRIENDLY[kind]
        self.status = HTTP_STATUS[kind]
        # Short, secret-free provider text — used for diagnostics only.
        self.detail = detail
        super().__init__(self.message)


_client: genai.Client | None = None
_client_key: str | None = None

# A hung model must not eat the whole request budget: the SDK gives up after this
# many milliseconds, we treat it as "offline" and move to the next model.
REQUEST_TIMEOUT_MS = 20000


def model_name() -> str:
    return os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def fallback_model() -> str:
    return os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()


def is_configured() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def client() -> genai.Client:
    global _client, _client_key
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise AIError("key", "GEMINI_API_KEY is empty")
    if _client is None or key != _client_key:
        try:
            # v1beta is required for the "latest" aliases and preview models; the SDK's
            # default v1 does not serve them (404 NOT_FOUND for API version v1).
            http_options = types.HttpOptions(api_version="v1beta", timeout=REQUEST_TIMEOUT_MS)
            _client = genai.Client(api_key=key, http_options=http_options)
        except Exception:  # older SDK without http_options support
            _client = genai.Client(api_key=key)
        _client_key = key
    return _client


# Free-tier quotas are per model and per day, and individual models are frequently
# overloaded ("UNAVAILABLE: high demand") or only served in some regions. Order:
# broadly-available "lite" models first (fast, cheap), then newer/fallback models.
MODEL_FALLBACKS = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3-flash-preview",
]

# Cooldown for models that recently returned a capacity/quota error, so we don't
# waste a round-trip (and the user's time) re-probing an exhausted model.
_MODEL_COOLDOWN: dict[str, float] = {}
_COOLDOWN_SECONDS = 120.0

# Models that rejected the disabled-"thinking" flag once (HTTP 400). Remembering them
# saves a wasted round-trip on every later request.
_NO_THINKING: set[str] = set()

# Last few attempts (model + outcome) for the public /api/health/ai diagnostic.
_RECENT: list[dict] = []
_RECENT_LIMIT = 16


def last_attempts() -> list[dict]:
    return list(_RECENT)


def _record(entry: dict) -> None:
    _RECENT.append(entry)
    if len(_RECENT) > _RECENT_LIMIT:
        del _RECENT[: len(_RECENT) - _RECENT_LIMIT]


def _on_cooldown(model: str) -> bool:
    return time.time() < _MODEL_COOLDOWN.get(model, 0.0)


def _cooldown(model: str) -> None:
    _MODEL_COOLDOWN[model] = time.time() + _COOLDOWN_SECONDS


def _has_thinking(config) -> bool:
    return getattr(config, "thinking_config", None) is not None


def _without_thinking(config):
    """Same config, thinking disabled. Some models reject thinkingBudget=0 with 400."""
    try:
        return config.model_copy(update={"thinking_config": None})
    except Exception:
        return config


def _candidates() -> list[str]:
    ordered: list[str] = []
    for m in MODEL_FALLBACKS:
        if m and m not in ordered:
            ordered.append(m)
    primary = model_name()
    if primary not in ordered:
        ordered.append(primary)
    backup = fallback_model()
    if backup and backup not in ordered:
        ordered.append(backup)
    # Prefer models that are not currently on cooldown.
    return [m for m in ordered if not _on_cooldown(m)] + [m for m in ordered if _on_cooldown(m)]


async def generate(contents, config: types.GenerateContentConfig):
    """Gemini call with automatic model fallback, retries and config self-healing.

    Every model is tried with the caller's config; if a model rejects the disabled
    "thinking" setting (HTTP 400), the same model is retried without it. Capacity
    errors (429/503) are retried once, then the model is parked on a short cooldown
    so later requests skip it instead of probing it again.
    """
    _RECENT.clear()
    last_exc: AIError | None = None
    saw_busy = False

    candidates = _candidates()
    if candidates and all(_on_cooldown(m) for m in candidates):
        # Every model hit its quota/capacity limit moments ago: fail fast and tell the
        # user "AI is busy" instead of making them wait through a doomed retry storm.
        raise AIError("busy", "all models are cooling down after quota/capacity errors")

    for model in candidates:
        variant = _without_thinking(config) if model in _NO_THINKING else config
        for attempt in (1, 2):
            try:
                result = await _generate_once(contents, variant, model)
                _record({"model": model, "ok": True})
                return result
            except AIError as exc:
                _record({"model": model, "attempt": attempt, "kind": exc.kind, "detail": exc.detail[:140]})
                logger.info("model %s attempt %s failed (%s)", model, attempt, exc.kind)
                last_exc = exc

                if exc.kind in ("key", "invalid"):
                    raise  # not a per-model problem — another model won't help

                if exc.kind == "busy":
                    saw_busy = True

                # This model doesn't exist on this API version, or is blocked in this
                # region. Neither is recoverable here — just try the next model.
                if exc.kind in ("geo", "missing"):
                    break

                # A 400 usually means this model dislikes the disabled-thinking flag.
                if exc.kind == "error" and _has_thinking(variant) and attempt == 1:
                    _NO_THINKING.add(model)
                    variant = _without_thinking(variant)
                    logger.info("model %s rejected thinking config; retrying without it", model)
                    continue

                # Transient capacity/timeouts: one retry, then move on.
                if exc.kind in ("busy", "offline") and attempt == 1:
                    await asyncio.sleep(0.8)
                    continue
                if exc.kind == "busy":
                    _cooldown(model)
                break

    # Every model failed. Prefer the most user-actionable reason: "busy" (retry
    # later) beats a region/model limitation, which beats a generic error.
    if saw_busy:
        raise AIError("busy", last_exc.detail if last_exc else "") from None
    if last_exc is not None:
        raise AIError(last_exc.kind, last_exc.detail) from None
    raise AIError("error", "no usable AI model")


async def _generate_once(contents, config: types.GenerateContentConfig, model: str):
    """One Gemini call; maps SDK/network errors to AIError (never leaks the key)."""
    try:
        return await client().aio.models.generate_content(model=model, contents=contents, config=config)
    except AIError:
        raise
    except errors.ClientError as exc:
        text = str(exc).upper()
        if exc.code in (401, 403) or "API_KEY" in text or "API KEY" in text:
            logger.warning("Gemini rejected the API key (code %s)", exc.code)
            raise AIError("key", _brief(exc)) from None
        if exc.code == 429 or "RESOURCE_EXHAUSTED" in text:
            logger.warning("Gemini free-tier rate limit reached (%s)", model)
            raise AIError("busy", _brief(exc)) from None
        if exc.code == 503 or "UNAVAILABLE" in text or "OVERLOADED" in text:
            logger.warning("Gemini model %s is overloaded", model)
            raise AIError("busy", _brief(exc)) from None
        if "LOCATION IS NOT SUPPORTED" in text:
            # Google serves some models only in certain countries; Render's region may
            # not be covered. Try the next model instead of failing the request.
            logger.warning("Gemini model %s is not available from this region", model)
            raise AIError("geo", _brief(exc)) from None
        if exc.code == 404 or "NOT_FOUND" in text:
            logger.warning("Gemini model %s does not exist for this API version", model)
            raise AIError("missing", _brief(exc)) from None
        if exc.code == 400 and ("IMAGE" in text or "INLINE" in text or "MIME" in text):
            raise AIError("invalid", _brief(exc)) from None
        logger.warning("Gemini client error %s (%s): %s", exc.code, model, _brief(exc))
        raise AIError("error", _brief(exc)) from None
    except errors.ServerError as exc:
        logger.warning("Gemini server error %s (%s)", exc.code, model)
        raise AIError("busy", _brief(exc)) from None
    except (httpx.HTTPError, TimeoutError, OSError) as exc:
        logger.warning("Gemini unreachable (%s): %s", model, type(exc).__name__)
        raise AIError("offline", type(exc).__name__) from None
    except errors.APIError as exc:
        logger.warning("Gemini API error %s (%s)", getattr(exc, "code", "?"), model)
        raise AIError("error", _brief(exc)) from None


def _brief(exc) -> str:
    """Short provider message for diagnostics (no key or request body is included)."""
    msg = str(exc).replace("\n", " ").strip()
    status = getattr(exc, "status", None) or getattr(exc, "code", "")
    if status:
        return f"{status}: {msg}"[:160]
    return msg[:160]
