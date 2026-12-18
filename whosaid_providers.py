# -*- coding: utf-8 -*-
"""API-адаптеры WhoSaid для разных провайдеров текстовых моделей.

Поддерживаются OpenAI-совместимые chat/completions, OpenAI Responses API
(OpenAI/xAI/Meta), Anthropic Messages (только API-ключ), Google Gemini и
локальная Ollama. Сетевые функции не знают, где лежит ключ: готовые
параметры им передаёт ``whosaid_models.ModelStore.resolve_runtime``.
"""
from __future__ import annotations

import email.utils
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Iterable


class ProviderError(RuntimeError):
    """Понятная ошибка конкретного API модели."""

    def __init__(self, message: str, *, status: int | None = None,
                 retry_after: float | None = None,
                 retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.retryable = retryable


class ProviderCancelled(RuntimeError):
    """Пользователь остановил обработку во время повтора запроса."""


DEFAULT_MAX_TOKENS = 8192
DEFAULT_TIMEOUT = 1800
RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 2.0
RETRY_MAX_DELAY = 60.0
_RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 529}
_NON_RETRYABLE_429_MARKERS = (
    "insufficient_quota",
    "insufficient quota",
    "insufficient balance",
    "insufficient funds",
    "no resource package",
    "resource package",
    "please recharge",
    "out of budget",
    "quota exceeded",
    "billing",
    "usage limit",
    "gousagelimiterror",
    "freeusagelimiterror",
    "subscription_sharing_usage_limit_exceeded",
    "monthly usage limit",
    "available balance",
    "allowance reached",
    "is not available on the",
)


def _error_text(data: Any) -> str:
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            for key in ("message", "detail", "code", "type"):
                if error.get(key):
                    return str(error.get(key))[:800]
            return json.dumps(error, ensure_ascii=False)[:800]
        if isinstance(error, str):
            return error[:800]
        for key in ("message", "detail", "error_description"):
            if data.get(key):
                return str(data.get(key))[:800]
        return json.dumps(data, ensure_ascii=False)[:800]
    return str(data)[:800]


def _retry_after(headers: Any) -> float | None:
    raw = ""
    try:
        raw = str(headers.get("Retry-After") or "").strip()
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except Exception:  # noqa: BLE001
        return None


def _http_error(exc: urllib.error.HTTPError) -> ProviderError:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        raw = ""
    try:
        data = json.loads(raw)
        detail = _error_text(data)
    except Exception:  # noqa: BLE001
        detail = (raw or str(exc)).strip()[:800]
    retryable = exc.code in _RETRY_STATUSES
    if exc.code == 429:
        lower = raw.lower()
        if any(marker in lower for marker in _NON_RETRYABLE_429_MARKERS):
            retryable = False
        if re.search(r'"code"\s*:\s*"?1308(?![0-9])', raw):
            retryable = False
    return ProviderError(
        f"API ответил ошибкой {exc.code}: {detail}",
        status=exc.code,
        retry_after=_retry_after(exc.headers),
        retryable=retryable,
    )


def _open(request: urllib.request.Request, timeout: float):
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    except Exception as exc:  # noqa: BLE001
        raise ProviderError(f"Нет связи с API: {exc}", retryable=True) from exc


def _post_json(url: str, body: dict[str, Any],
               headers: dict[str, str], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Accept": "application/json", **headers},
    )
    with _open(request, timeout) as response:
        raw = response.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ProviderError("API вернул непонятный ответ.",
                            retryable=True) from exc
    if not isinstance(data, dict):
        raise ProviderError("API вернул непонятный ответ.", retryable=True)
    return data


def _messages(messages: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text") or part)
                if isinstance(part, dict) else str(part)
                for part in content
            )
        result.append({"role": role, "content": str(content or "")})
    return result


def _system_and_messages(messages: Iterable[dict[str, Any]]
                         ) -> tuple[str, list[dict[str, str]]]:
    system_parts: list[str] = []
    rest: list[dict[str, str]] = []
    for message in _messages(messages):
        if message["role"] in ("system", "developer"):
            if message["content"]:
                system_parts.append(message["content"])
        else:
            rest.append(message)
    return "\n\n".join(system_parts), rest


def _text_from_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") in ("text", "output_text", "input_text"):
                    text = part.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                elif isinstance(part.get("text"), str):
                    parts.append(part["text"])
        return "\n".join(parts)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if "content" in value:
            return _text_from_content(value["content"])
    return ""


def _responses_text(data: Any) -> str:
    if isinstance(data, dict):
        if isinstance(data.get("output_text"), str):
            return data["output_text"]
        if "response" in data and isinstance(data["response"], dict):
            text = _responses_text(data["response"])
            if text:
                return text
        output = data.get("output")
        if isinstance(output, list):
            chunks: list[str] = []
            for item in output:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                # Только ответ модели: «reasoning» и прочие служебные элементы
                # с полем content — не текст статьи.
                if item_type in ("message", "assistant_message") or (
                        not item_type and "content" in item):
                    chunks.append(_text_from_content(item.get("content")))
            return "\n".join(chunk for chunk in chunks if chunk)
    return ""


def _stream_events(response) -> Iterable[dict[str, Any]]:
    for raw in response:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except Exception:  # noqa: BLE001
            # Испорченная строка события: сообщаем о ней, а не теряем молча —
            # в ней мог быть кусок текста.
            yield {"type": _MALFORMED_EVENT}
            continue
        if isinstance(event, dict):
            yield event


_MALFORMED_EVENT = "whosaid.malformed_event"
_UNFINISHED = ("incomplete", "failed", "cancelled", "in_progress", "queued")


def _unfinished_status(data: Any) -> str:
    """Статус «ответ не закончен» у ответа Responses или вложенного response."""
    for obj in (data, data.get("response") if isinstance(data, dict) else None):
        if isinstance(obj, dict) and obj.get("status") in _UNFINISHED:
            details = obj.get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else ""
            return str(reason or obj.get("status"))
    return ""


def _unfinished_error(status: str) -> ProviderError:
    return ProviderError(
        f"Модель не закончила ответ ({status}). Попробуйте ещё раз или "
        "выберите другую модель.")


def _responses_stream(url: str, body: dict[str, Any],
                      headers: dict[str, str],
                      timeout: float) -> str:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Accept": "text/event-stream", **headers},
    )
    with _open(request, timeout) as response:
        content_type = str(response.headers.get("Content-Type") or "").lower()
        if "text/event-stream" not in content_type:
            raw = response.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise ProviderError("API вернул непонятный ответ Responses.") from exc
            if isinstance(data, dict) and data.get("error"):
                raise ProviderError(_error_text(data))
            if _unfinished_status(data):
                # Ответ JSON без потока тоже бывает обрезан (лимит длины):
                # это не готовая часть. Статус смотрим и у вложенного response.
                raise _unfinished_error(_unfinished_status(data))
            answer = _responses_text(data).strip()
            if not answer:
                raise ProviderError("API вернул пустой ответ.")
            return answer
        chunks: list[str] = []
        final: dict[str, Any] | None = None
        completed = False
        malformed = False
        for event in _stream_events(response):
            event_type = str(event.get("type") or "")
            if event_type == _MALFORMED_EVENT:
                malformed = True
            elif event_type == "response.output_text.delta":
                delta = event.get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
            elif event_type == "response.completed":
                completed = True
                response_data = event.get("response")
                if isinstance(response_data, dict):
                    final = response_data
            elif event_type == "response.incomplete":
                # Ответ обрезан (лимит длины и т. п.): это не готовая часть.
                details = (event.get("response") or {}).get("incomplete_details")
                reason = details.get("reason") if isinstance(details, dict) else ""
                raise ProviderError(
                    "Модель не закончила ответ"
                    + (f" ({reason})" if reason else "")
                    + ". Попробуйте ещё раз или выберите другую модель.")
            elif event_type in ("response.failed", "error"):
                detail = (event.get("response") or {}).get("error") if event_type == "response.failed" else event
                raise ProviderError(_error_text(detail))
        if not completed:
            # Поток кончился без «response.completed» — связь оборвалась.
            raise ProviderError(
                "Ответ модели оборвался до конца. Попробуйте ещё раз.")
        if _unfinished_status(final):
            raise _unfinished_error(_unfinished_status(final))
        streamed = "".join(chunks).strip()
        final_text = _responses_text(final).strip() if final is not None else ""
        if malformed:
            # Часть потока испорчена: склейка кусков неполна. Верим только
            # полному тексту из «response.completed».
            if not final_text:
                raise ProviderError(
                    "Ответ модели пришёл с повреждёнными данными. "
                    "Попробуйте ещё раз.")
            return final_text
        if streamed and final_text and (
                re.sub(r"\s+", "", streamed) != re.sub(r"\s+", "", final_text)):
            # Куски и итог расходятся по тексту — какой полный, не понять.
            raise ProviderError(
                "Ответ модели пришёл в двух несовпадающих вариантах. "
                "Попробуйте ещё раз.")
        answer = streamed or final_text
        if not answer:
            raise ProviderError("API вернул пустой ответ.")
        return answer


def _openai_responses(model: str, messages: list[dict[str, Any]],
                      settings: dict[str, Any], timeout: float) -> str:
    system, rest = _system_and_messages(messages)
    input_items: list[dict[str, Any]] = []
    if system:
        input_items.append({
            "role": "developer",
            "content": [{"type": "input_text", "text": system}],
        })
    for message in rest:
        role = message["role"]
        if role not in ("user", "assistant"):
            role = "user"
        content_type = "output_text" if role == "assistant" else "input_text"
        input_items.append({
            "role": role,
            "content": [{"type": content_type, "text": message["content"]}],
        })
    body: dict[str, Any] = {
        "model": model,
        "input": input_items,
        "store": False,
        "stream": True,
        "max_output_tokens": int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS),
    }
    headers = {"Content-Type": "application/json"}
    api_key = str(settings.get("api_key") or "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    base = str(settings.get("base_url") or "").rstrip("/")
    return _responses_stream(base + "/responses", body, headers, timeout)


def _chat_completions(model: str, messages: list[dict[str, Any]],
                      settings: dict[str, Any], timeout: float) -> str:
    body: dict[str, Any] = {
        "model": model,
        "messages": _messages(messages),
        "stream": False,
        "temperature": 0.3,
        "max_tokens": int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS),
    }
    name = model.lower()
    if settings.get("provider_id") == "zai" and name.startswith(
            ("glm-4.5", "glm-4.6", "glm-4.7")):
        body["thinking"] = {"type": "disabled"}
    headers = {"Content-Type": "application/json"}
    api_key = str(settings.get("api_key") or "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    base = str(settings.get("base_url") or "").rstrip("/")
    data = _post_json(base + "/chat/completions", body, headers, timeout)
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict):
            answer = _text_from_content(message.get("content"))
            if answer:
                return answer.strip()
    raise ProviderError("API вернул пустой ответ.")


def _anthropic_messages(model: str, messages: list[dict[str, Any]],
                        settings: dict[str, Any], timeout: float) -> str:
    system, rest = _system_and_messages(messages)
    # Только API-ключ (x-api-key). Вход подпиской Claude и заголовки
    # Claude Code убраны: Anthropic запрещает сторонним программам
    # вход через Claude.ai (code.claude.com/docs/en/legal-and-compliance).
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        "x-api-key": str(settings.get("api_key") or ""),
    }
    system_blocks: list[dict[str, str]] = []
    if system:
        system_blocks.append({"type": "text", "text": system})
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS),
        "messages": rest,
    }
    if system_blocks:
        body["system"] = system_blocks
    base = str(settings.get("base_url") or "").rstrip("/")
    url = base + ("/messages" if base.endswith("/v1") else "/v1/messages")
    data = _post_json(url, body, headers, timeout)
    content = data.get("content")
    answer = _text_from_content(content)
    if not answer:
        raise ProviderError("Anthropic вернул пустой ответ.")
    return answer.strip()


def _google_gemini(model: str, messages: list[dict[str, Any]],
                   settings: dict[str, Any], timeout: float) -> str:
    system, rest = _system_and_messages(messages)
    base = str(settings.get("base_url") or "").rstrip("/")
    url = f"{base}/models/{urllib.parse.quote(model, safe='')}:generateContent"
    # Ключ — заголовком x-goog-api-key, а не параметром ?key= в адресе:
    # адрес с ключом попадает в журналы прокси и в текст ошибок.
    api_key = str(settings.get("api_key") or "")
    contents = []
    for message in rest:
        role = "model" if message["role"] == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": message["content"]}]})
    body: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS),
        },
    }
    if system:
        body["system_instruction"] = {"parts": [{"text": system}]}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-goog-api-key"] = api_key
    data = _post_json(url, body, headers, timeout)
    candidates = data.get("candidates")
    if isinstance(candidates, list) and candidates:
        content = (candidates[0] or {}).get("content") if isinstance(candidates[0], dict) else None
        if isinstance(content, dict):
            parts = content.get("parts") or []
            chunks: list[str] = []
            for part in parts:
                if isinstance(part, dict) and part.get("thought") is not True:
                    text = part.get("text")
                    if isinstance(text, str):
                        chunks.append(text)
            if chunks:
                return "".join(chunks).strip()
    raise ProviderError("Google Gemini вернул пустой ответ.")


def _ollama_chat(model: str, messages: list[dict[str, Any]],
                 settings: dict[str, Any], timeout: float) -> str:
    base = str(settings.get("base_url") or "").rstrip("/")
    body = {
        "model": model,
        "messages": _messages(messages),
        "stream": False,
        "think": False,
        "options": {
            "temperature": 0.3,
            "top_p": 0.9,
            "num_ctx": 16384,
            "num_predict": int(settings.get("max_tokens") or DEFAULT_MAX_TOKENS),
        },
    }
    data = _post_json(base + "/api/chat", body, {}, timeout)
    message = data.get("message") or {}
    answer = _text_from_content(message.get("content")) if isinstance(message, dict) else ""
    if not answer:
        raise ProviderError("Ollama вернула пустой ответ.")
    return answer.strip()


def _is_cancelled(cancelled: Any) -> bool:
    return bool(cancelled is not None
                and getattr(cancelled, "is_set", lambda: False)())


def _wait_retry(cancelled: Any, seconds: float) -> bool:
    if seconds > 0:
        if cancelled is not None and hasattr(cancelled, "wait"):
            if cancelled.wait(seconds):
                return True
        else:
            time.sleep(seconds)
    return _is_cancelled(cancelled)


def _retry_delay(exc: ProviderError, attempt: int) -> float:
    if exc.retry_after is not None:
        return max(0.0, min(float(exc.retry_after), RETRY_MAX_DELAY))
    return min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), RETRY_MAX_DELAY)


def _retry_message(exc: ProviderError, seconds: float) -> str:
    when = "сразу" if seconds < 1.0 else f"через {int(round(seconds))} с"
    if exc.status == 429:
        return (f"Провайдер ограничил частоту запросов (429). "
                f"Повторяю {when}…")
    if exc.status is not None and 500 <= exc.status < 600:
        return (f"Провайдер временно недоступен ({exc.status}). "
                f"Повторяю {when}…")
    if exc.status is None:
        return f"Нет ответа от провайдера. Повторяю {when}…"
    return f"Повторяю запрос {when}…"


def _friendly_error(exc: ProviderError) -> ProviderError:
    if exc.status == 429:
        if exc.retryable:
            prefix = ("Провайдер ограничил частоту запросов (429). "
                      "Автоматические повторы не помогли — подождите и "
                      "повторите или выберите другую модель.")
        else:
            prefix = ("Провайдер сообщил, что лимит, квота или пакет "
                      "исчерпаны (429). Проверьте баланс/пакет и тариф или "
                      "выберите другую модель.")
    elif exc.status in (401, 403):
        prefix = (f"Провайдер не принял ключ или доступ ({exc.status}). "
                  "Проверьте API-ключ, подписку и регион.")
    elif exc.status == 404:
        prefix = ("Модель не найдена у провайдера (404). Возможно, она "
                  "удалена или недоступна в тарифе. Выберите другую модель.")
    elif exc.status is not None and 500 <= exc.status < 600:
        prefix = (f"Провайдер временно недоступен ({exc.status}). "
                  "Автоматические повторы не помогли — повторите позже или "
                  "выберите другую модель.")
    elif exc.status == 400:
        prefix = ("Провайдер отклонил запрос (400). Проверьте выбранную "
                  "модель и параметры.")
    elif exc.status is None and exc.retryable:
        prefix = ("Не удалось получить ответ от провайдера. Проверьте "
                  "интернет (для Ollama — запущена ли она) и повторите.")
    else:
        return exc
    return ProviderError(
        prefix + "\n\n" + str(exc),
        status=exc.status,
        retry_after=exc.retry_after,
        retryable=False,
    )


def _chat_once(api: str, model: str, messages: list[dict[str, Any]],
               settings: dict[str, Any], timeout: float) -> str:
    if api == "ollama":
        return _ollama_chat(model, messages, settings, timeout)
    if api == "openai-completions":
        return _chat_completions(model, messages, settings, timeout)
    if api == "openai-responses":
        return _openai_responses(model, messages, settings, timeout)
    if api == "anthropic-messages":
        return _anthropic_messages(model, messages, settings, timeout)
    if api == "google-generative-ai":
        return _google_gemini(model, messages, settings, timeout)
    raise ProviderError(f"Протокол «{api or 'не задан'}» пока не поддержан.")


def chat(model: str, messages: Iterable[dict[str, Any]],
         settings: dict[str, Any], *,
         timeout: float = DEFAULT_TIMEOUT,
         cancelled: Any = None,
         on_retry: Callable[[str], None] | None = None) -> str:
    """Один запрос к провайдеру; вернуть готовый текст.

    Ошибки 429/5xx и проблемы связи повторяются до трёх раз с паузой
    (Retry-After, если сервер его прислал). Пользователь может отменить
    ожидание через ``cancelled``.
    """
    api = str(settings.get("api") or "")
    messages = list(messages)
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        if _is_cancelled(cancelled):
            raise ProviderCancelled("Обработка остановлена.")
        try:
            return _chat_once(api, model, messages, settings, timeout)
        except ProviderError as exc:
            if not exc.retryable or attempt >= RETRY_ATTEMPTS:
                raise _friendly_error(exc) from exc
            if _is_cancelled(cancelled):
                raise ProviderCancelled("Обработка остановлена.") from exc
            delay = _retry_delay(exc, attempt)
            if on_retry is not None:
                try:
                    on_retry(_retry_message(exc, delay))
                except Exception:  # noqa: BLE001
                    pass
            if _wait_retry(cancelled, delay):
                raise ProviderCancelled("Обработка остановлена.") from exc
    raise ProviderError("Не удалось выполнить запрос.")
