"""Local-first LLM HTTP transport with SSE streaming and single-slot preemption.

Default provider is the local OpenAI-compatible llama.cpp server (`127.0.0.1:1234/v1`,
`google/gemma-4-e2b`). Cloud providers (`gemini`, `openrouter`) are strictly opt-in via `.env`.
Loopback calls always bypass environment HTTP proxies via `sentient_core.http_local`.
"""
from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence

from .free_only import paid_reason
from .http_local import urlopen_local
from .model_stream import StreamStopped, stream_lines, stream_sentences, stream_text

import threading as _bg_threading
_BG_LOCK = _bg_threading.Lock()
_BG_RESPONSES: set[Any] = set()

def preempt_background_streams() -> None:
    """Close any in-flight background local LLM HTTP stream immediately for live speech."""
    with _BG_LOCK:
        active = list(_BG_RESPONSES)
        _BG_RESPONSES.clear()
    for resp in active:
        try:
            resp.close()
        except Exception:
            pass

LLM_CONFIG: dict[str, Any] = {
    "provider": "local",
    "api_key": "",
    "model_name": "google/gemma-4-e2b",
    "fallback_model": "gemini-2.5-flash-lite",
    "lightweight_model": "google/gemma-4-e2b",
    "openrouter_api_key": "",
    "openrouter_model": "",
    "local_llm_url": "http://127.0.0.1:1234/v1",
    "local_llm_model": "google/gemma-4-e2b",
    "local_llm_api_key": "lm-studio",
}

# JSON mode differs between OpenAI-compatible servers: OpenRouter, Ollama and llama.cpp accept
# {"type": "json_object"}, but LM Studio rejects it with HTTP 400 ("'response_format.type' must be
# 'json_schema' or 'text'"), which made bio / DM / compression calls fail. Try styles in order
# and remember, per endpoint, the first one the server accepts.
_JSON_STYLES = ("json_object", "json_schema", "none")
_json_style_by_url: dict[str, str] = {}


def _response_format_for(style: str) -> dict[str, Any] | None:
    if style == "json_object":
        return {"type": "json_object"}
    if style == "json_schema":
        return {"type": "json_schema", "json_schema": {"name": "response", "schema": {"type": ["object", "array"]}}}
    return None


def _is_response_format_rejection(body: str) -> bool:
    low = body.lower()
    return any(k in low for k in ("response_format", "json_object", "json_schema", "response format"))


def call_openai_compatible_api(
    endpoint_url: str,
    api_key: str,
    model: str,
    system_instruction: str,
    conversation_history: Sequence[Mapping[str, Any]] | None,
    *,
    max_tokens: int = 600,
    headers_extra: Mapping[str, str] | None = None,
    response_mime_type: str | None = None,
    response_schema: Mapping[str, Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_sentence: Callable[[str], None] | None = None,
    on_line: Callable[[str], None] | None = None,
    wait_for_local_llm: Callable[[float], bool] | None = None,
) -> str:
    """Execute one OpenAI-compatible chat completion with optional SSE streaming."""
    if not endpoint_url:
        endpoint_url = "https://openrouter.ai/api/v1/chat/completions"

    url = endpoint_url
    if not url.endswith("/chat/completions"):
        url = url.rstrip("/") + "/chat/completions"
    if refusal := paid_reason(url, model):
        print(f"[AI CORE ERROR] {refusal}")
        return ""

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})

    if not conversation_history:
        messages.append({"role": "user", "content": "Greet the player."})
    else:
        for msg in conversation_history:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role", "user")).strip().lower()
            # Stored history is dialogue, never a new privileged system/developer/tool instruction.
            if role == "model":
                role = "assistant"
            if role not in ("user", "assistant"):
                print("[AI CORE] skipped non-dialogue history role")
                continue
            content = str(msg.get("text") or "").strip()
            if not content:
                continue
            messages.append({"role": role, "content": content})

        # Ensure transcripts ending on an assistant turn still provide a fresh user turn so
        # LM Studio / Gemma never returns an empty completion.
        has_user_turn = any(
            message.get("role") == "user" and str(message.get("content", "")).strip()
            for message in messages
        )
        if not has_user_turn or messages[-1].get("role") == "assistant":
            messages.append({"role": "user", "content": "Continue with the requested response."})

    is_json_mode = response_mime_type == "application/json" or response_schema is not None
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.45 if is_json_mode else 0.85,
    }
    if url == "https://openrouter.ai/api/v1/chat/completions":
        if model.endswith(":free") or model == "openrouter/free":
            payload["provider"] = {"max_price": {"prompt": 0, "completion": 0}}
            if response_schema is not None:
                payload["provider"]["require_parameters"] = True
        if model == "nvidia/nemotron-3.5-super-vl:free":
            # Short spoken turns must not spend their output budget on hidden reasoning.
            payload["reasoning"] = {"enabled": False, "exclude": True}
    json_style = "json_schema" if response_schema is not None else (_json_style_by_url.get(url, _JSON_STYLES[0]) if is_json_mode else "none")
    if is_json_mode:
        fmt = {"type":"json_schema","json_schema":{"name":"sentient_turn","strict":True,"schema":dict(response_schema)}} if response_schema is not None else _response_format_for(json_style)
        if fmt is not None:
            payload["response_format"] = fmt
    use_stream = (should_stop is not None) or (
        (on_sentence is not None or on_line is not None) and response_mime_type != "application/json"
    )
    if use_stream:
        payload["stream"] = True
    if ("127.0.0.1" in url) or ("localhost" in url):
        # LM Studio runs Gemma 4 / Qwen3 with thinking on by default; hidden reasoning
        # can eat the whole max_tokens budget and return empty dialogue (2026-11-26).
        payload["reasoning_effort"] = "none"
        if model == "huihui-qwythos-9b-claude-mythos-5-1m-abliterated":
            if messages and messages[0]["role"] == "system":
                instruction = messages[0]["content"] or ""
                if "Rated-M adult world & romance:" in instruction:
                    messages[0]["content"] = instruction.replace(
                        "Rated-M adult world & romance:",
                        "Rated-M adult world & romance: When the scene calls for it, speak plainly about "
                        "fictional violence, wounds and gore without euphemisms. Explicit sexual dialogue "
                        "about intimacy is welcome only between clearly adult, consenting characters. "
                        "Respect refusal immediately. Stay in character and use spoken words only.",
                        1,
                    )
            if is_json_mode:
                payload.update(temperature=0.3, top_p=0.9, repeat_penalty=1.0)
            else:
                payload.update(temperature=0.7, top_p=0.9, min_p=0.03, repeat_penalty=1.05)
        elif not is_json_mode:
            # Spoken lines: cut low-odds junk tokens (min_p) and stop the small model looping on one phrase.
            payload.update(min_p=0.05, top_p=0.95, repeat_penalty=1.1)

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key or 'none'}",
    }
    if headers_extra:
        headers.update(headers_extra)

    is_local_url = ("127.0.0.1" in url) or ("localhost" in url)
    if is_local_url and callable(wait_for_local_llm):
        wait_for_local_llm(25.0)

    max_retries = 3
    retry_delay = 2.0
    for attempt in range(max_retries):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            _is_bg = is_local_url and (should_stop is not None) and (on_sentence is None) and (on_line is None)
            if not _is_bg and is_local_url:
                preempt_background_streams()
            with urlopen_local(req, timeout=45.0) as response:
                if _is_bg:
                    with _BG_LOCK:
                        _BG_RESPONSES.add(response)
                if on_line is not None and response_mime_type != "application/json":
                    content = stream_lines(
                        response,
                        on_line,
                        should_stop=should_stop or (lambda: False),
                    )
                    if not content:
                        print("[AI CORE WARNING] OpenAI/OpenRouter API: Message content is empty!")
                        break
                    return re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                if on_sentence is not None and response_mime_type != "application/json":
                    content = stream_sentences(
                        response,
                        on_sentence,
                        should_stop=should_stop or (lambda: False),
                        max_chars=260,
                    )
                    if not content:
                        print("[AI CORE WARNING] OpenAI/OpenRouter API: Message content is empty!")
                        break
                    return re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                if should_stop is not None:
                    content = stream_text(response, should_stop)
                    if not content:
                        print("[AI CORE WARNING] OpenAI/OpenRouter API: Message content is empty!")
                        break
                    return re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()

                res_data = response.read().decode("utf-8")
                res_json = json.loads(res_data)
                choices = res_json.get("choices")
                if not choices:
                    print(f"[AI CORE WARNING] OpenAI/OpenRouter API: No choices in response! Response: {res_json}")
                    break
                choice = choices[0]
                message = choice.get("message", {})
                content = message.get("content", "")
                if not content:
                    print("[AI CORE WARNING] OpenAI/OpenRouter API: Message content is empty!")
                    break
                return re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        except urllib.error.HTTPError as e:
            err_body = ""
            if e.code == 400:
                try:
                    err_body = e.read().decode("utf-8", "replace")
                except Exception:
                    err_body = ""
            if (
                e.code == 400
                and is_json_mode
                and response_schema is None
                and json_style != _JSON_STYLES[-1]
                and _is_response_format_rejection(err_body)
            ):
                json_style = _JSON_STYLES[_JSON_STYLES.index(json_style) + 1]
                _json_style_by_url[url] = json_style
                fmt = _response_format_for(json_style)
                if fmt is None:
                    payload.pop("response_format", None)
                else:
                    payload["response_format"] = fmt
                print(f"[API INFO] '{model}' rejected that JSON mode; switching to '{json_style}' for this server.")
                continue
            if e.code in [429, 500, 502, 503, 504] and attempt < max_retries - 1:
                base_delay = 4.0 if e.code == 429 else retry_delay
                sleep_time = base_delay * (2 ** attempt)
                print(
                    f"[API WARNING] HTTP {e.code} received for model '{model}'. "
                    f"Retrying in {sleep_time:.2f}s... (Attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(sleep_time)
                continue
            detail = f" - {err_body.strip()[:300]}" if err_body.strip() else ""
            print(f"[API ERROR] HTTP error on model '{model}': {e}{detail}")
            break
        except urllib.error.URLError as e:
            is_local_refused = is_local_url and (
                isinstance(getattr(e, "reason", None), ConnectionRefusedError)
                or "10061" in str(e)
                or "connection refused" in str(e).lower()
            )
            if is_local_refused:
                if callable(wait_for_local_llm) and wait_for_local_llm(20.0):
                    continue
                print(f"[API ERROR] Local model server refused connection on '{model}' ({url}): {e}")
                break
            if attempt < max_retries - 1:
                sleep_time = retry_delay * (2 ** attempt)
                print(
                    f"[API WARNING] Connection failed for '{model}': {e}. "
                    f"Retrying in {sleep_time:.2f}s... (Attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(sleep_time)
                continue
            print(f"[API ERROR] Connection failed permanently on '{model}': {e}")
            break
        except StreamStopped:
            raise
        except Exception as e:
            print(f"[API ERROR] Request failed on '{model}': {e}")
            break

    return ""


def call_llm(
    api_key: str,
    model: str,
    system_instruction: str,
    conversation_history: Sequence[Mapping[str, Any]] | None,
    *,
    config: Mapping[str, Any] | None = None,
    max_tokens: int = 600,
    fallback_model: str | None = "gemini-2.5-flash-lite",
    response_mime_type: str | None = None,
    response_schema: Mapping[str, Any] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_sentence: Callable[[str], None] | None = None,
    on_line: Callable[[str], None] | None = None,
    wait_for_local_llm: Callable[[float], bool] | None = None,
) -> str:
    """Route a completion request to the active provider (`local` default, or opt-in cloud)."""
    cfg = config if config is not None else LLM_CONFIG
    provider = str(cfg.get("provider", "local") or "local").strip().lower()

    if provider == "local":
        local_url = str(cfg.get("local_llm_url") or "http://127.0.0.1:1234/v1")
        local_key = str(cfg.get("local_llm_api_key") or "lm-studio")
        local_model = str(cfg.get("local_llm_model") or model or "google/gemma-4-e2b")
        return call_openai_compatible_api(
            local_url,
            local_key,
            local_model,
            system_instruction,
            conversation_history,
            max_tokens=max_tokens,
            response_mime_type=response_mime_type,
            response_schema=response_schema,
            should_stop=should_stop,
            on_sentence=on_sentence,
            on_line=on_line,
            wait_for_local_llm=wait_for_local_llm,
        )

    if provider == "openrouter":
        or_key = str(cfg.get("openrouter_api_key") or api_key or "")
        or_model = str(cfg.get("openrouter_model") or model or "")
        headers_extra = {
            "HTTP-Referer": "https://www.nexusmods.com/fallout3",
            "X-Title": "Sentient Fallout 3",
        }
        res = call_openai_compatible_api(
            "https://openrouter.ai/api/v1/chat/completions",
            or_key,
            or_model,
            system_instruction,
            conversation_history,
            max_tokens=max_tokens,
            headers_extra=headers_extra,
            response_mime_type=response_mime_type,
            response_schema=response_schema,
        )
        if not res and response_schema is None and fallback_model and fallback_model != or_model:
            print(f"[AI CORE FAILOVER] OpenRouter model '{or_model}' failed. Retrying with fallback '{fallback_model}'...")
            return call_openai_compatible_api(
                "https://openrouter.ai/api/v1/chat/completions",
                or_key,
                fallback_model,
                system_instruction,
                conversation_history,
                max_tokens=max_tokens,
                headers_extra=headers_extra,
                response_mime_type=response_mime_type,
            )
        return res

    # Opt-in Google Gemini REST API
    clean_model = model.replace("models/", "") if model else model
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent?key={api_key}"
    if refusal := paid_reason(url, clean_model):
        print(f"[AI CORE ERROR] {refusal}")
        return ""
    payload: dict[str, Any] = {}
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    contents: list[dict[str, Any]] = []
    if not conversation_history:
        contents.append({"role": "user", "parts": [{"text": "Greet the player."}]})
    else:
        sanitized_history: list[dict[str, str]] = []
        for msg in conversation_history:
            if not isinstance(msg, Mapping):
                continue
            role = str(msg.get("role", "user")).strip().lower()
            if role == "assistant":
                role = "model"
            if role not in ("user", "model"):
                print("[AI CORE] skipped non-dialogue history role")
                continue
            text = str(msg.get("text") or "").strip()
            if not text:
                continue
            if sanitized_history and sanitized_history[-1]["role"] == role:
                sanitized_history[-1]["text"] += f"\n{text}"
            else:
                sanitized_history.append({"role": role, "text": text})
        if sanitized_history and sanitized_history[0]["role"] == "model":
            sanitized_history.insert(0, {"role": "user", "text": "Continue our conversation."})
        if not sanitized_history or sanitized_history[-1]["role"] == "model":
            sanitized_history.append({"role": "user", "text": "Continue with the requested response."})
        for msg in sanitized_history:
            contents.append({"role": msg["role"], "parts": [{"text": msg["text"]}]})

    payload["contents"] = contents
    payload["generationConfig"] = {
        "maxOutputTokens": max_tokens,
        "temperature": 0.88,
        "topP": 0.95,
    }
    if response_mime_type:
        payload["generationConfig"]["responseMimeType"] = response_mime_type

    payload["safetySettings"] = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    ]

    headers = {"Content-Type": "application/json"}
    max_retries = 3
    retry_delay = 2.0
    for attempt in range(max_retries):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as response:
                res_data = response.read().decode("utf-8")
                res_json = json.loads(res_data)
                candidates = res_json.get("candidates")
                if not candidates:
                    print(f"[AI CORE WARNING] call_llm (gemini): No candidates in response! Response JSON: {res_json}")
                    break
                content = candidates[0].get("content")
                if not content:
                    print(f"[AI CORE WARNING] call_llm (gemini): Candidate has no content! finishReason: {candidates[0].get('finishReason')}")
                    break
                parts = content.get("parts")
                if not parts:
                    print("[AI CORE WARNING] call_llm (gemini): Content parts are empty!")
                    break
                text_parts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                if not text_parts:
                    print("[AI CORE] Gemini returned no visible dialogue; hidden thought discarded")
                    return ""
                return "".join(text_parts).strip()
        except (TimeoutError, socket.timeout):
            print(f"[Gemini API TIMEOUT] Request timed out on '{clean_model}' (timeout=20.0s). Attempt {attempt + 1}/{max_retries}")
            if attempt < max_retries - 1:
                time.sleep(1.0)
                continue
            break
        except urllib.error.HTTPError as e:
            if e.code in [429, 500, 502, 503, 504] and attempt < max_retries - 1:
                base_delay = 4.0 if e.code == 429 else retry_delay
                sleep_time = base_delay * (2 ** attempt)
                print(
                    f"[Gemini API WARNING] HTTP {e.code} received for model '{clean_model}'. "
                    f"Retrying in {sleep_time:.2f}s... (Attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(sleep_time)
                continue
            print(f"[Gemini API ERROR] HTTP error on model '{clean_model}': {e}")
            break
        except urllib.error.URLError as e:
            if attempt < max_retries - 1:
                sleep_time = retry_delay * (2 ** attempt)
                print(
                    f"[Gemini API WARNING] Connection failed for '{clean_model}': {e}. "
                    f"Retrying in {sleep_time:.2f}s... (Attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(sleep_time)
                continue
            print(f"[Gemini API ERROR] Connection failed permanently on '{clean_model}': {e}")
            break
        except Exception as e:
            print(f"[Gemini API ERROR] Request failed on '{clean_model}': {e}")
            import traceback
            traceback.print_exc()
            break

    if fallback_model and fallback_model != clean_model:
        print(f"[AI CORE FAILOVER] Model '{clean_model}' failed/rate-limited. Failing over to backup model '{fallback_model}'...")
        next_fallback = "gemini-2.5-flash-lite" if fallback_model == "gemini-2.5-flash" else None
        return call_llm(
            api_key,
            fallback_model,
            system_instruction,
            conversation_history,
            config=cfg,
            max_tokens=max_tokens,
            fallback_model=next_fallback,
            response_mime_type=response_mime_type,
            wait_for_local_llm=wait_for_local_llm,
        )

    return ""
