# -*- coding: utf-8 -*-
"""OAuth-вход WhoSaid: только OpenRouter (обмен на API-ключ).

Входы по подпискам ChatGPT/Codex и Claude Pro/Max убраны в 0.8.7: их
условия не разрешают сторонним программам пользоваться чужим клиентом
входа и токенами подписки. Вход Grok убран, пока не найдено разрешения
для сторонних программ (проверено 18.12.2026).

Здесь собраны только сетевые шаги OAuth: получить код/ссылку, обменять
код на токены и обновить токен. Окно входа и хранение токенов находятся в
``whosaid_model_window`` и ``whosaid_models``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class OAuthError(RuntimeError):
    """Понятная ошибка OAuth-входа."""


OPENROUTER_AUTHORIZE_URL = "https://openrouter.ai/auth"
OPENROUTER_TOKEN_URL = "https://openrouter.ai/api/v1/auth/keys"

REQUEST_TIMEOUT = 30
POLL_TIMEOUT = 15 * 60


def _urlopen(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)


def _post_form(url: str, fields: dict[str, Any],
               timeout: float = REQUEST_TIMEOUT) -> dict[str, Any]:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "WhoSaid/0.8",
        },
    )
    try:
        with _urlopen(request, timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        body = _read_error(exc)
        raise OAuthError(f"Сервер входа ответил ошибкой {exc.code}: {body}") from exc
    except Exception as exc:  # noqa: BLE001
        raise OAuthError(f"Нет связи с сервером входа: {exc}") from exc
    try:
        answer = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise OAuthError("Сервер входа вернул непонятный ответ.") from exc
    if not isinstance(answer, dict):
        raise OAuthError("Сервер входа вернул непонятный ответ.")
    return answer


def _post_json(url: str, fields: dict[str, Any],
               timeout: float = REQUEST_TIMEOUT) -> dict[str, Any]:
    data = json.dumps(fields).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "WhoSaid/0.8",
        },
    )
    try:
        with _urlopen(request, timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        body = _read_error(exc)
        raise OAuthError(f"Сервер входа ответил ошибкой {exc.code}: {body}") from exc
    except Exception as exc:  # noqa: BLE001
        raise OAuthError(f"Нет связи с сервером входа: {exc}") from exc
    try:
        answer = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise OAuthError("Сервер входа вернул непонятный ответ.") from exc
    if not isinstance(answer, dict):
        raise OAuthError("Сервер входа вернул непонятный ответ.")
    return answer


def _read_error(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        raw = ""
    if raw.lstrip().startswith("<"):
        return "сервер недоступен из вашего региона или отклонил запрос"
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return (raw or str(exc)).strip()[:600]
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or error
        message = (data.get("error_description") or data.get("message")
                   or error or raw)
        return str(message)[:600]
    return str(data)[:600]


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    return verifier, challenge


def parse_code_input(value: str) -> tuple[str, str]:
    """Вытащить code и state из строки, URL или пары code#state."""
    text = (value or "").strip()
    if not text:
        return "", ""
    try:
        parsed = urllib.parse.urlparse(text)
        query = urllib.parse.parse_qs(parsed.query)
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
        if code:
            return code, state
    except Exception:  # noqa: BLE001
        pass
    if "#" in text:
        code, state = text.split("#", 1)
        return code.strip(), state.strip()
    if "code=" in text:
        query = urllib.parse.parse_qs(text.split("?", 1)[-1])
        return (query.get("code") or [""])[0], (query.get("state") or [""])[0]
    return text, ""


# ---------------------------------------------------------------------------
# OpenRouter (OAuth в обмен на постоянный API-ключ)
# ---------------------------------------------------------------------------

def openrouter_start(callback_url: str) -> dict[str, Any]:
    verifier, challenge = _pkce_pair()
    params = urllib.parse.urlencode({
        "callback_url": callback_url,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return {
        "authorize_url": f"{OPENROUTER_AUTHORIZE_URL}?{params}",
        "verifier": verifier,
        "callback_url": callback_url,
    }


def openrouter_exchange(code: str, verifier: str) -> dict[str, Any]:
    answer = _post_json(OPENROUTER_TOKEN_URL, {
        "code": code,
        "code_verifier": verifier,
        "code_challenge_method": "S256",
    })
    key = answer.get("key")
    if not key:
        raise OAuthError("OpenRouter не вернул ключ доступа.")
    return {
        "type": "oauth",
        "access": str(key),
        "refresh": "",
        "expires": 0.0,
    }


def refresh_credential(flow: str, credential: dict[str, Any]) -> dict[str, Any]:
    flow = (flow or "").strip()
    if flow == "openrouter":
        # OpenRouter выдаёт постоянный API-ключ — обновлять нечего.
        return dict(credential)
    raise OAuthError(
        "Вход по подписке для этого провайдера в WhoSaid не поддерживается: "
        "используйте API-ключ.")
