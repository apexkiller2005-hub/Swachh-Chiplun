"""Groq (OpenAI-compatible chat completions) — the second AI provider.

Key:   GROQ_API_KEY          (backend .env / Render env only, never in code or git)
Model: GROQ_MODEL            (text/chat + hint-only classify, default openai/gpt-oss-120b)
       GROQ_VISION_MODEL     (photo classify, default qwen/qwen3.8-27b)
       GROQ_FALLBACK_MODELS  (optional comma-separated extra models)
       GROQ_REASONING_EFFORT (optional: low | medium | high | none)
       GROQ_MAX_TOKENS       (optional, default 4096)

`generate(contents, config)` accepts the same google-genai inputs the app already builds
for Gemini and returns an object with the same `.text`, `.function_calls` and
`.candidates[0].content` surface, so routers/chat.py and routers/classify.py need no
provider-specific code. Failures raise AIError (lib.gemini), so the orchestrator in
lib/gemini.py can fall back to Google Gemini (and vice versa).
"""

import asyncio
import base64
import json
import logging
import os
import time

import httpx
from google.genai import types

from lib.gemini import AIError

logger = logging.getLogger(__name__)

API_URL = "https://api.groq.com/openai/v1/chat/completions"

DEFAULT_MODEL = "openai/gpt-oss-120b"
DEFAULT_VISION_MODEL = "qwen/qwen3.8-27b"
TEXT_FALLBACKS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
VISION_FALLBACKS = ("qwen/qwen3.8-27b",)
DEFAULT_MAX_TOKENS = 4096
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# Per-model state learned from errors, so later requests don't repeat a doomed call.
_MODEL_COOLDOWN: dict[str, float] = {}
_COOLDOWN_SECONDS = 120.0
_JSON_MODE: dict[str, str] = {}  # downgrade after a response_format rejection: "object" | "none"
_NO_TOOLS: set[str] = set()  # model rejected tool/function calling
_NO_TEMPERATURE: set[str] = set()  # model rejected the temperature parameter


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def is_configured() -> bool:
    return bool(_env("GROQ_API_KEY"))


def model_name() -> str:
    return _env("GROQ_MODEL") or DEFAULT_MODEL


def vision_model_name() -> str:
    return _env("GROQ_VISION_MODEL") or DEFAULT_VISION_MODEL


def max_tokens() -> int:
    raw = _env("GROQ_MAX_TOKENS")
    if raw.isdigit():
        return max(256, min(32000, int(raw)))
    return DEFAULT_MAX_TOKENS


def _extra_models() -> list[str]:
    return [m.strip() for m in _env("GROQ_FALLBACK_MODELS").split(",") if m.strip()]


def _on_cooldown(model: str) -> bool:
    return time.time() < _MODEL_COOLDOWN.get(model, 0.0)


def _cooldown(model: str) -> None:
    _MODEL_COOLDOWN[model] = time.time() + _COOLDOWN_SECONDS


def _candidates(has_image: bool, force: bool = False) -> list[str]:
    ordered: list[str] = []

    def add(model: str) -> None:
        if model and model not in ordered:
            ordered.append(model)

    if has_image:
        add(vision_model_name())
        for model in VISION_FALLBACKS:
            add(model)
    else:
        add(model_name())
        for model in TEXT_FALLBACKS:
            add(model)
    for model in _extra_models():
        add(model)
    if force:
        return ordered
    fresh = [m for m in ordered if not _on_cooldown(m)]
    cooling = [m for m in ordered if _on_cooldown(m)]
    return fresh + cooling


# ---------------------------------------------------------------------------
# google-genai  ->  OpenAI-compatible messages / tools / schemas
# ---------------------------------------------------------------------------


def _instruction_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    parts = getattr(value, "parts", None)
    if parts:
        return "\n\n".join(p.text for p in parts if getattr(p, "text", None))
    return str(value)


def _turns(contents) -> list[tuple[str, list]]:
    """Normalise google-genai `contents` into [(role, [Part])] turns."""
    if contents is None:
        return []
    if isinstance(contents, (str, types.Part, types.Content)):
        items = [contents]
    else:
        items = list(contents)
    turns: list[tuple[str, list]] = []
    raw: list = []

    def flush() -> None:
        if raw:
            turns.append(("user", list(raw)))
            raw.clear()

    for item in items:
        if isinstance(item, str):
            raw.append(types.Part.from_text(text=item))
        elif isinstance(item, types.Part):
            raw.append(item)
        elif isinstance(item, types.Content):
            flush()
            turns.append((item.role or "user", list(item.parts or [])))
        elif hasattr(item, "parts"):
            flush()
            turns.append((getattr(item, "role", None) or "user", list(item.parts or [])))
    flush()
    return turns


def _blob_to_image_url(blob) -> str | None:
    data = getattr(blob, "data", None)
    if data is None:
        return None
    if isinstance(data, str):
        b64 = data
    else:
        b64 = base64.b64encode(bytes(data)).decode("ascii")
    mime = getattr(blob, "mime_type", None) or "image/jpeg"
    return f"data:{mime};base64,{b64}"


def _has_image(contents) -> bool:
    for _role, parts in _turns(contents):
        for part in parts:
            if getattr(part, "inline_data", None) is not None:
                return True
    return False


def _lower_schema(schema):
    """Convert google-genai schema objects / UPPERCASE types to plain JSON Schema."""
    if schema is None:
        return None
    if isinstance(schema, dict):
        out: dict = {}
        for key, value in schema.items():
            if key == "type" and isinstance(value, str):
                out[key] = value.lower()
            elif key == "properties" and isinstance(value, dict):
                out[key] = {name: _lower_schema(sub) for name, sub in value.items()}
            elif isinstance(value, (dict, list)):
                out[key] = _lower_schema(value)
            else:
                out[key] = value
        # google-genai-only keys that Groq's schema validator may reject.
        out.pop("propertyOrdering", None)
        out.pop("nullable", None)
        return out
    if isinstance(schema, list):
        return [_lower_schema(item) for item in schema]
    if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
        return _lower_schema(schema.model_json_schema())
    if hasattr(schema, "model_dump"):
        return _lower_schema(schema.model_dump(exclude_none=True, by_alias=True))
    if hasattr(schema, "model_json_schema"):
        return _lower_schema(schema.model_json_schema())
    return schema


def _response_schema(config):
    schema = getattr(config, "response_schema", None)
    if schema is None:
        return None
    return _lower_schema(schema)


def _to_messages(contents, config) -> list[dict]:
    messages: list[dict] = []
    system = _instruction_text(getattr(config, "system_instruction", None))
    if system:
        messages.append({"role": "system", "content": system})

    # (tool name, call id) for assistant tool calls whose results have not been sent yet.
    pending: list[tuple[str, str]] = []
    call_seq = 0

    for role, parts in _turns(contents):
        if role in ("model", "assistant"):
            texts: list[str] = []
            tool_calls: list[dict] = []
            for part in parts:
                fc = getattr(part, "function_call", None)
                if fc is not None and getattr(fc, "name", None):
                    call_seq += 1
                    call_id = f"call_{call_seq}"
                    args = getattr(fc, "args", None) or {}
                    tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": fc.name,
                                "arguments": json.dumps(args, ensure_ascii=False, default=str),
                            },
                        }
                    )
                    pending.append((fc.name, call_id))
                elif getattr(part, "text", None):
                    texts.append(part.text)
            if not texts and not tool_calls:
                continue
            msg: dict = {"role": "assistant", "content": "\n\n".join(texts) if texts else None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            messages.append(msg)
            continue

        # user / function-response turn
        content_parts: list[dict] = []
        tool_messages: list[dict] = []
        for part in parts:
            fr = getattr(part, "function_response", None)
            if fr is not None:
                name = getattr(fr, "name", "") or ""
                call_id = None
                for idx, (pending_name, pending_id) in enumerate(pending):
                    if pending_name == name:
                        call_id = pending_id
                        del pending[idx]
                        break
                if call_id is None:
                    call_seq += 1
                    call_id = f"call_{name or 'tool'}_{call_seq}"
                payload = getattr(fr, "response", None)
                if not isinstance(payload, str):
                    payload = json.dumps(
                        payload if payload is not None else {}, ensure_ascii=False, default=str
                    )
                tool_messages.append(
                    {"role": "tool", "tool_call_id": call_id, "name": name, "content": payload}
                )
                continue

            blob = getattr(part, "inline_data", None)
            if blob is not None:
                url = _blob_to_image_url(blob)
                if url:
                    content_parts.append({"type": "image_url", "image_url": {"url": url}})
                continue

            text = getattr(part, "text", None)
            if text:
                content_parts.append({"type": "text", "text": text})

        messages.extend(tool_messages)
        if content_parts:
            if all(p.get("type") == "text" for p in content_parts):
                content = "\n\n".join(p["text"] for p in content_parts)
            else:
                content = content_parts
            messages.append({"role": "user", "content": content})

    return messages


def _to_tools(config) -> list[dict]:
    tools: list[dict] = []
    for tool in getattr(config, "tools", None) or []:
        declarations = getattr(tool, "function_declarations", None)
        if declarations is None:
            if isinstance(tool, dict) and tool.get("type") == "function":
                tools.append(tool)
            continue
        for decl in declarations or []:
            name = getattr(decl, "name", None)
            if not name:
                continue
            params = getattr(decl, "parameters_json_schema", None)
            if params is None:
                params = getattr(decl, "parameters", None)
            params = _lower_schema(params) if params is not None else None
            if not isinstance(params, dict) or not params.get("type"):
                params = {"type": "object", "properties": {}}
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": getattr(decl, "description", "") or "",
                        "parameters": params,
                    },
                }
            )
    return tools


# ---------------------------------------------------------------------------
# Request building / HTTP
# ---------------------------------------------------------------------------


def _effective_mode(model: str, wants_json: bool, schema) -> str:
    if not wants_json:
        return "none"
    desire = "schema" if schema else "object"
    downgrade = _JSON_MODE.get(model)
    if downgrade == "none":
        return "none"
    if downgrade == "object" and desire == "schema":
        return "object"
    return desire


def _build_body(model: str, messages: list[dict], config, tools: list[dict], mode: str, schema) -> dict:
    body: dict = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens(),
    }
    temperature = getattr(config, "temperature", None)
    if temperature is not None and model not in _NO_TEMPERATURE:
        body["temperature"] = float(temperature)
    effort = _env("GROQ_REASONING_EFFORT")
    if effort:
        body["reasoning_effort"] = effort
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if mode == "schema" and schema:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "response", "strict": False, "schema": schema},
        }
    elif mode == "object":
        body["response_format"] = {"type": "json_object"}
    return body


def _error_parts(raw: str) -> tuple[str, str]:
    try:
        data = json.loads(raw)
    except Exception:
        return raw.strip()[:200], ""
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or raw)[:200], str(err.get("code") or err.get("type") or "")
    if err:
        return str(err)[:200], ""
    return raw.strip()[:200], ""


def _format_problem(detail: str) -> bool:
    d = (detail or "").lower()
    keys = (
        "response_format",
        "json_schema",
        "json schema",
        "response format",
        "structured output",
        "json mode",
        "json_object",
        "generated json",
        "failed to validate json",
        "does not match the expected schema",
        "must be a valid json",
    )
    return any(k in d for k in keys)


def _tools_unsupported(detail: str) -> bool:
    d = (detail or "").lower()
    if "tool" not in d:
        return False
    return any(k in d for k in ("not supported", "unsupported", "does not support", "not available"))


def _temperature_problem(detail: str) -> bool:
    return "temperature" in (detail or "").lower()


async def _post(body: dict, key: str) -> dict:
    """One Groq HTTP call; maps transport/HTTP failures to AIError (never leaks the key)."""
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.post(
                API_URL,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
    except (httpx.HTTPError, TimeoutError, OSError) as exc:
        logger.warning("Groq unreachable (%s)", type(exc).__name__)
        raise AIError("offline", f"Groq unreachable: {type(exc).__name__}") from None

    if response.status_code < 400:
        try:
            data = response.json()
        except ValueError:
            raise AIError("error", "Groq returned invalid JSON") from None
        if not isinstance(data, dict):
            raise AIError("error", "Groq returned an unexpected response")
        return data

    message, code = _error_parts(response.text)
    detail = f"{response.status_code} {code} {message}".replace("  ", " ").strip()[:160]
    low = f"{code} {message}".lower()

    if response.status_code in (401, 403):
        logger.warning("Groq rejected the API key (%s)", response.status_code)
        raise AIError("key", detail)
    if (
        response.status_code == 404
        or "model_decommissioned" in low
        or "decommissioned" in low
        or "does not exist" in low
        or "model_not_found" in low
    ):
        logger.warning("Groq model unavailable: %s", detail)
        raise AIError("missing", detail)
    if response.status_code in (429, 413) or "rate_limit" in low or "quota" in low:
        logger.warning("Groq rate limit / capacity: %s", detail)
        raise AIError("busy", detail)
    if response.status_code >= 500:
        logger.warning("Groq server error: %s", detail)
        raise AIError("busy", detail)
    if response.status_code == 400:
        unsupported = "not support" in low or "unsupported" in low
        if not unsupported and ("image" in low or "mime" in low or "base64" in low):
            raise AIError("invalid", detail)
        logger.warning("Groq rejected the request: %s", detail)
        raise AIError("error", detail)
    logger.warning("Groq error %s: %s", response.status_code, detail)
    raise AIError("error", detail)


# ---------------------------------------------------------------------------
# Response mapping  ->  Gemini-shaped response
# ---------------------------------------------------------------------------


class _Candidate:
    def __init__(self, content: types.Content):
        self.content = content


class _Response:
    """Minimal stand-in for google-genai's GenerateContentResponse."""

    def __init__(self, text: str, parts: list, function_calls: list):
        self.text = text
        self.function_calls = function_calls
        self.candidates = [_Candidate(types.Content(role="model", parts=parts))]


def _to_response(data: dict) -> _Response:
    choices = data.get("choices") or []
    if not choices:
        raise AIError("error", "Groq returned no choices")
    message = (choices[0] or {}).get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    text = content if isinstance(content, str) else ""

    parts: list = []
    calls: list = []
    if text:
        parts.append(types.Part.from_text(text=text))
    for raw_call in message.get("tool_calls") or []:
        fn = (raw_call or {}).get("function") or {}
        name = fn.get("name") or ""
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if not name:
            continue
        call = types.FunctionCall(name=name, args=args)
        calls.append(call)
        parts.append(types.Part(function_call=call))
    if not parts:
        parts.append(types.Part.from_text(text=""))
    return _Response(text, parts, calls)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def generate(contents, config, record=None, force: bool = False) -> _Response:
    """Groq chat completion with model fallback, retries and request self-healing.

    Every model is tried with the caller's config. Request-shape rejections (JSON
    schema unsupported, tools unsupported, temperature rejected) downgrade that
    parameter for the same model and retry immediately. Rate limits / capacity
    errors (429/5xx/timeouts) are retried once, then the model is parked on a short
    cooldown so later requests skip it instead of probing it again.
    """
    if not is_configured():
        raise AIError("key", "GROQ_API_KEY is empty")
    key = _env("GROQ_API_KEY")
    emit = record or (lambda _entry: None)

    messages = _to_messages(contents, config)
    schema = _response_schema(config)
    wants_json = bool(schema) or getattr(config, "response_mime_type", None) == "application/json"
    tools = _to_tools(config)
    has_image = _has_image(contents)

    models = _candidates(has_image, force=force)
    if not force and models and all(_on_cooldown(m) for m in models):
        raise AIError("busy", "all Groq models are cooling down after rate-limit/capacity errors")

    last_exc: AIError | None = None
    saw_busy = False

    for model in models:
        failures = 0
        while True:
            mode = _effective_mode(model, wants_json, schema)
            use_tools = bool(tools) and model not in _NO_TOOLS
            body = _build_body(model, messages, config, tools if use_tools else [], mode, schema)
            use_temperature = "temperature" in body
            try:
                data = await _post(body, key)
                reply = _to_response(data)
                if not (reply.text or "").strip() and not reply.function_calls:
                    raise AIError("error", "Groq returned an empty response")
                emit({"provider": "groq", "model": model, "ok": True})
                return reply
            except AIError as exc:
                is_capacity = exc.kind in ("busy", "offline")
                if is_capacity:
                    failures += 1
                emit(
                    {
                        "provider": "groq",
                        "model": model,
                        "attempt": max(failures, 1),
                        "kind": exc.kind,
                        "detail": exc.detail[:140],
                    }
                )
                logger.info("Groq model %s failed (%s)", model, exc.kind)
                last_exc = exc

                if exc.kind in ("key", "invalid"):
                    raise  # not a per-model problem — fall back to the other provider

                if exc.kind == "busy":
                    saw_busy = True

                # Self-heal a request shape this model rejects, without burning a retry.
                if exc.kind == "error":
                    if _format_problem(exc.detail) and mode in ("schema", "object"):
                        _JSON_MODE[model] = "object" if mode == "schema" else "none"
                        logger.info("Groq model %s rejected %s response_format; retrying downgraded", model, mode)
                        continue
                    if use_tools and _tools_unsupported(exc.detail):
                        _NO_TOOLS.add(model)
                        logger.info("Groq model %s does not support tools; retrying without them", model)
                        continue
                    if use_temperature and _temperature_problem(exc.detail):
                        _NO_TEMPERATURE.add(model)
                        logger.info("Groq model %s rejected temperature; retrying without it", model)
                        continue

                if is_capacity and failures < 2:
                    await asyncio.sleep(0.6)
                    continue
                if exc.kind == "busy":
                    _cooldown(model)
                break

    if saw_busy:
        raise AIError("busy", last_exc.detail if last_exc else "") from None
    if last_exc is not None:
        raise AIError(last_exc.kind, last_exc.detail) from None
    raise AIError("error", "no usable Groq model")
