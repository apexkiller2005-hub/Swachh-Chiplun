"""AI orchestration + Google Gemini (free tier) provider.

The app talks to the AI only through `generate()` here. Two providers can be
configured and are tried in `AI_PROVIDER_ORDER` (default: gemini, then groq):

  Gemini  GEMINI_API_KEY, GEMINI_MODEL (default gemini-3.1-flash-lite)
  Groq    GROQ_API_KEY,    GROQ_MODEL   (see lib/groq.py)

Gemini calls go direct first and, if Google rejects this host's region, are retried
automatically through the Vercel relay (`GEMINI_RELAY_URL`). A provider that fails is
parked on a short cooldown so the next request goes straight to the healthy provider,
then it is retried automatically. Every failure becomes an AIError with a friendly,
user-facing message. Keys live in backend/.env or the Render/Vercel environment only.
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

# Providers are tried in this order by default; a provider without a key is skipped.
DEFAULT_PROVIDER_ORDER = "gemini,groq"

FRIENDLY = {
    "busy": "AI is busy, please try again in a minute.",
    "key": "The AI service is not set up correctly (check the AI API keys on the server).",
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

# Relay that runs on Vercel. Render's free instances egress from a region Google
# refuses ("User location is not supported for the API use"), so when a direct call
# is geo-blocked the same request is retried through this relay.
DEFAULT_RELAY_URL = "https://swachh-chiplun.vercel.app/api/gemini"
_relay_client: genai.Client | None = None
_relay_key: str | None = None
_prefer_relay = False

# A hung model must not eat the whole request budget: the SDK gives up after this
# many milliseconds, we treat it as "offline" and move to the next model.
REQUEST_TIMEOUT_MS = 20000

# Provider-level failover state. When every configured provider is cooling down we
# fail fast with "AI is busy" instead of hammering failing providers.
_PROVIDER_COOLDOWN: dict[str, float] = {}
_PROVIDER_COOLDOWN_SECONDS = 120.0
_LAST_SUCCESS: dict = {}
_ERROR_PRIORITY = ("busy", "offline", "invalid", "geo", "missing", "key", "error")


def relay_url() -> str:
    return (os.environ.get("GEMINI_RELAY_URL", "").strip() or DEFAULT_RELAY_URL).rstrip("/")


def relay_active() -> bool:
    return _prefer_relay


def model_name() -> str:
    return os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def fallback_model() -> str:
    return os.environ.get("GEMINI_FALLBACK_MODEL", "").strip()


def gemini_configured() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def configured_providers() -> list[str]:
    """Configured providers, in the order they should be tried."""
    available: list[str] = []
    if gemini_configured():
        available.append("gemini")
    try:
        from lib import groq as groq_provider

        if groq_provider.is_configured():
            available.append("groq")
    except Exception:
        logger.exception("Groq provider could not be loaded")
    raw = os.environ.get("AI_PROVIDER_ORDER", "").strip() or DEFAULT_PROVIDER_ORDER
    ordered: list[str] = []
    for name in (part.strip().lower() for part in raw.split(",")):
        if name in available and name not in ordered:
            ordered.append(name)
    for name in available:
        if name not in ordered:
            ordered.append(name)
    return ordered


def is_configured() -> bool:
    """True when at least one AI provider (Gemini or Groq) has a key."""
    return bool(configured_providers())


def providers_info() -> dict:
    """Configured providers and their models (public health diagnostics, no keys)."""
    try:
        from lib import groq as groq_provider

        groq_ok = groq_provider.is_configured()
        groq_model = groq_provider.model_name()
        groq_vision = groq_provider.vision_model_name()
    except Exception:
        groq_ok, groq_model, groq_vision = False, "", ""
    return {
        "order": configured_providers(),
        "gemini_configured": gemini_configured(),
        "gemini_model": model_name(),
        "groq_configured": groq_ok,
        "groq_model": groq_model,
        "groq_vision_model": groq_vision,
    }


def last_success() -> dict:
    """Provider + model that answered the most recent successful generate()."""
    return dict(_LAST_SUCCESS)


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


def relay_client() -> genai.Client:
    global _relay_client, _relay_key
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise AIError("key", "GEMINI_API_KEY is empty")
    if _relay_client is None or key != _relay_key:
        http_options = types.HttpOptions(
            api_version="v1beta",
            base_url=relay_url(),
            timeout=REQUEST_TIMEOUT_MS,
        )
        _relay_client, _relay_key = genai.Client(api_key=key, http_options=http_options), key
    return _relay_client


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

# Last few attempts (provider + model + outcome) for /api/health/ai.
_RECENT: list[dict] = []
_RECENT_LIMIT = 40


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


def _candidates(force: bool = False) -> list[str]:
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
    if force:
        return ordered
    # Prefer models that are not currently on cooldown.
    return [m for m in ordered if not _on_cooldown(m)] + [m for m in ordered if _on_cooldown(m)]


async def _call_provider(name: str, contents, config, force: bool):
    if name == "groq":
        from lib import groq as groq_provider

        return await groq_provider.generate(contents, config, record=_record, force=force)
    if name == "gemini":
        return await _generate_gemini(contents, config, force=force)
    raise AIError("error", f"unknown AI provider {name}")


def _note_success(provider: str) -> None:
    ok = next(
        (a for a in reversed(_RECENT) if a.get("ok") and a.get("provider") == provider),
        None,
    )
    model = (ok or {}).get("model", "")
    if not model:  # fallback when a provider's own attempt log was not recorded
        if provider == "gemini":
            model = model_name()
        elif provider == "groq":
            try:
                from lib import groq as groq_provider

                model = groq_provider.model_name()
            except Exception:
                model = ""
    _LAST_SUCCESS.clear()
    _LAST_SUCCESS.update({"provider": provider, "model": model})


def _pick_error(failures: list[AIError]) -> AIError:
    """Pick the most user-actionable failure across providers."""
    for kind in _ERROR_PRIORITY:
        for exc in failures:
            if exc.kind == kind:
                return AIError(kind, exc.detail)
    if failures:
        return AIError(failures[-1].kind, failures[-1].detail)
    return AIError("error", "no AI provider available")


async def generate(contents, config: types.GenerateContentConfig, force: bool = False):
    """Call the configured AI providers in order (Gemini and/or Groq) with failover.

    Both providers are tried according to `AI_PROVIDER_ORDER` (default Gemini first,
    Groq as the safety net; the fallback works in both directions). A provider that
    fails is parked on a short cooldown, so the next request skips straight to the
    healthy one; once the cooldown expires the original order is tried again. If
    every provider is cooling down we fail fast with a "busy" error. `force=True`
    ignores cooldowns (used by the /api/health/ai?refresh=1 diagnostic).
    """
    _RECENT.clear()
    providers = configured_providers()
    if not providers:
        raise AIError("key", "No AI provider is configured (set GEMINI_API_KEY and/or GROQ_API_KEY)")

    now = time.time()
    fresh = [p for p in providers if force or now >= _PROVIDER_COOLDOWN.get(p, 0.0)]
    if not fresh:
        raise AIError("busy", "all AI providers are cooling down after recent failures")
    cooling = [p for p in providers if p not in fresh]

    failures: list[AIError] = []
    for name in fresh + cooling:
        try:
            result = await _call_provider(name, contents, config, force=force)
        except AIError as exc:
            failures.append(exc)
            if exc.kind != "invalid":
                _PROVIDER_COOLDOWN[name] = time.time() + _PROVIDER_COOLDOWN_SECONDS
            logger.info("provider %s failed (%s); trying next provider if any", name, exc.kind)
            continue
        except Exception as exc:  # a provider bug must not take down the other provider
            logger.exception("provider %s crashed", name)
            failures.append(AIError("error", f"{type(exc).__name__}: {str(exc)[:120]}"))
            _PROVIDER_COOLDOWN[name] = time.time() + _PROVIDER_COOLDOWN_SECONDS
            continue
        _PROVIDER_COOLDOWN.pop(name, None)
        _note_success(name)
        return result

    raise _pick_error(failures)


async def generate_from(provider: str, contents, config, force: bool = True):
    """Call exactly one configured provider (diagnostics only; normal traffic uses generate())."""
    _RECENT.clear()
    if provider == "gemini":
        if not gemini_configured():
            raise AIError("key", "GEMINI_API_KEY is empty")
    elif provider == "groq":
        from lib import groq as groq_provider

        if not groq_provider.is_configured():
            raise AIError("key", "GROQ_API_KEY is empty")
    else:
        raise AIError("error", f"unknown AI provider {provider}")
    result = await _call_provider(provider, contents, config, force=force)
    _note_success(provider)
    return result


async def _generate_gemini(contents, config: types.GenerateContentConfig, force: bool = False):
    """Gemini call with automatic model fallback, retries and config self-healing.

    Every model is tried with the caller's config; if a model rejects the disabled
    "thinking" setting (HTTP 400), the same model is retried without it. Capacity
    errors (429/503) are retried once, then the model is parked on a short cooldown
    so later requests skip it instead of probing it again.
    """
    if not gemini_configured():
        raise AIError("key", "GEMINI_API_KEY is empty")
    last_exc: AIError | None = None
    saw_busy = False

    candidates = _candidates(force=force)
    if not force and candidates and all(_on_cooldown(m) for m in candidates):
        # Every model hit its quota/capacity limit moments ago: fail fast and let the
        # orchestrator try the other provider instead of a doomed retry storm.
        raise AIError("busy", "all Gemini models are cooling down after quota/capacity errors")

    for model in candidates:
        variant = _without_thinking(config) if model in _NO_THINKING else config
        for attempt in (1, 2):
            try:
                result = await _generate_once(contents, variant, model, via_relay=_prefer_relay)
                _record(
                    {
                        "provider": "gemini",
                        "model": model,
                        "ok": True,
                        "via": "relay" if _prefer_relay else "direct",
                    }
                )
                return result
            except AIError as exc:
                _record(
                    {
                        "provider": "gemini",
                        "model": model,
                        "attempt": attempt,
                        "kind": exc.kind,
                        "detail": exc.detail[:140],
                        "via": "relay" if _prefer_relay else "direct",
                    }
                )
                logger.info("model %s attempt %s failed (%s)", model, attempt, exc.kind)
                last_exc = exc

                if exc.kind in ("key", "invalid"):
                    raise  # not a per-model problem — fall back to the other provider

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


async def _generate_once(contents, config: types.GenerateContentConfig, model: str, via_relay: bool = False):
    """One Gemini call; maps SDK/network errors to AIError (never leaks the key)."""
    global _prefer_relay
    try:
        client_ = relay_client() if via_relay else client()
        return await client_.aio.models.generate_content(model=model, contents=contents, config=config)
    except AIError:
        raise
    except errors.ClientError as exc:
        text = str(exc).upper()
        if "LOCATION IS NOT SUPPORTED" in text:
            if via_relay:
                raise AIError("geo", _brief(exc)) from None
            # Google refuses this host's region — retry the exact same call via relay.
            _prefer_relay = True
            logger.warning("Gemini geo-blocked from this host; retrying %s through relay", model)
            return await _generate_once(contents, config, model, via_relay=True)
        if exc.code in (401, 403) or "API_KEY" in text or "API KEY" in text:
            logger.warning("Gemini rejected the API key (code %s)", exc.code)
            raise AIError("key", _brief(exc)) from None
        if exc.code == 429 or "RESOURCE_EXHAUSTED" in text:
            logger.warning("Gemini free-tier rate limit reached (%s)", model)
            raise AIError("busy", _brief(exc)) from None
        if exc.code == 503 or "UNAVAILABLE" in text or "OVERLOADED" in text:
            logger.warning("Gemini model %s is overloaded", model)
            raise AIError("busy", _brief(exc)) from None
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
