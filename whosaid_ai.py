# -*- coding: utf-8 -*-
"""ИИ-вычитка расшифровки через выбранного провайдера.

По умолчанию запросы идут на http://127.0.0.1:11434 (Ollama). Облачные
провайдеры (Z.AI, OpenAI, Anthropic, Google, xAI, OpenRouter и др.)
включаются в «Настройке модели»; готовые параметры запроса передаются через
``provider_settings``. Если провайдер недоступен, модуль сообщает об этом
понятной ошибкой.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Iterable

from whosaid_subtitles import Cue
import whosaid_providers as providers
from whosaid_article import classify_lines, strip_markup_fences

OLLAMA_URL = os.environ.get("WHOSAID_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
ZAI_BASE_URL = os.environ.get(
    "WHOSAID_ZAI_URL", "https://api.z.ai/api/paas/v4").rstrip("/")
ZAI_DEFAULT_MODEL = "glm-4.7-flash"
ZAI_MODELS = ("glm-4.7-flash", "glm-4.5-flash")
PROVIDER_OLLAMA = "ollama"
PROVIDER_ZAI = "zai"

MODES = {
    "verbatim": "Дословная вычитка",
    "literary": "Литературная редакция",
}

MODE_HINTS = {
    "verbatim": (
        "Сохрани ВСЕ реплики, вопросы и ответы, разговорную манеру и порядок. "
        "Ничего не сокращай и не пересказывай. Можно убрать только явные "
        "артефакты распознавания (повтор слова, обрывок), не меняя смысл."
    ),
    "literary": (
        "Приведи текст к связному виду: убери оговорки, повторы, слова-паразиты "
        "и реплики технического характера; исправь имена, термины и числа; "
        "перестрой предложения для ясности, сохраняя смысл, оценки и "
        "предположения говорящего. Не добавляй новых фактов."
    ),
}

# Модели, которые стоит предложить первыми, если они установлены.
MODEL_PREFERENCE = (
    "gemma4:12b", "gemma3:12b", "qwen3:8b", "deepseek-r1:8b",
    "mimo-v2.6:latest",
)

# Текст до 12 000 знаков обрабатывается за один запрос. Более длинный
# режется на части, чтобы не переполнить контекст и не потерять качество.
SINGLE_LIMIT = 12000
CHUNK_CHARS = 7000
REQUEST_TIMEOUT = 1800
PROBE_TIMEOUT = 45
CHAPTER_CHUNK_CHARS = 10000

Progress = Callable[[str, float], None]

SYSTEM_PROMPT = (
    "Ты — литературный редактор расшифровок научно-популярных интервью на "
    "русском языке. Ты не выдумываешь факты, имена, даты и должности. "
    "Ты отвечаешь только готовым текстом в Markdown, без пояснений вокруг."
)

CHAPTER_SYSTEM_PROMPT = (
    "Ты готовишь краткое оглавление (тайм-коды) для видео по расшифровке. "
    "Ты не выдумываешь время и не пишешь пояснений. Ты отвечаешь только "
    "строками вида «H:MM:SS Название»."
)

INTRO_TEMPLATES = {
    "verbatim": (
        "Выправленная дословная версия расшифровки. Сохранены разговорная "
        "манера и все реплики; исправлены ошибки распознавания — имена, "
        "термины, числа; расставлены пунктуация и абзацы. В квадратных "
        "скобках — редакторские пояснения и реконструкции неразборчивых мест."
    ),
    "literary": (
        "Литературная редакция расшифровки. Текст приведён к связному виду: "
        "убраны оговорки и реплики технического характера, выправлены имена, "
        "термины и числа; оценки и предположения собеседника оставлены как "
        "его позиция."
    ),
}


class OllamaError(RuntimeError):
    """Ollama недоступна или ответила ошибкой."""


class ZaiError(RuntimeError):
    """Z.AI недоступен или ответил ошибкой."""


class PartialResult(providers.ProviderError):
    """Длинный текст обработан не целиком: часть частей готова."""

    def __init__(self, message: str, markdown: str, done: int, total: int,
                 **kwargs) -> None:
        super().__init__(message, **kwargs)
        self.markdown = markdown
        self.done = done
        self.total = total


class Cancelled(RuntimeError):
    """Пользователь остановил обработку."""


def _request(path: str, payload: dict | None = None,
             timeout: float = 30.0) -> dict:
    # Адрес из WHOSAID_OLLAMA_URL проверяется тем же правилом, что адреса
    # провайдеров: снятые способы подключения не опрашиваются и здесь.
    from whosaid_models import url_problem
    if url_problem(OLLAMA_URL):
        raise OllamaError(url_problem(OLLAMA_URL))
    url = OLLAMA_URL + path
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:                                  # noqa: BLE001
            pass
        raise OllamaError(
            f"Ollama ответила ошибкой {exc.code}: {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise OllamaError(
            f"Ollama не отвечает ({OLLAMA_URL}). Запустите Ollama и повторите."
        ) from exc
    except Exception as exc:                               # noqa: BLE001
        raise OllamaError(f"Не удалось обратиться к Ollama: {exc}") from exc


def _zai_request(path: str, payload: dict, api_key: str,
                 timeout: float = 30.0) -> dict:
    """Запрос к OpenAI-совместимому API Z.AI."""
    key = (api_key or "").strip()
    if not key:
        raise ZaiError("Не указан ключ Z.AI.")
    url = ZAI_BASE_URL + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:                                  # noqa: BLE001
            pass
        if exc.code in (401, 403):
            raise ZaiError(
                f"Z.AI не принял ключ (ошибка {exc.code}). Проверьте ключ "
                "и доступ к модели."
            ) from exc
        raise ZaiError(
            f"Z.AI ответил ошибкой {exc.code}: {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ZaiError(
            f"Z.AI не отвечает ({ZAI_BASE_URL}). Проверьте интернет и "
            "повторите."
        ) from exc
    except Exception as exc:                               # noqa: BLE001
        raise ZaiError(f"Не удалось обратиться к Z.AI: {exc}") from exc


def _zai_content(data: dict) -> str:
    """Достать текст ответа из OpenAI-совместимого JSON."""
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text")
                                 or part.get("content") or ""))
            else:
                parts.append(str(part))
        content = "".join(parts)
    return str(content or "").strip()


def _zai_chat(model: str, messages: list[dict], api_key: str,
              timeout: float = REQUEST_TIMEOUT, *,
              temperature: float = 0.3, max_tokens: int = 8192) -> str:
    name = (model or "").strip().lower()
    thinking = ({"type": "disabled"}
                if name.startswith(("glm-4.5", "glm-4.6", "glm-4.7"))
                else None)
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if thinking:
        payload["thinking"] = thinking
    data = _zai_request("/chat/completions", payload, api_key, timeout)
    answer = _zai_content(data)
    if not answer:
        raise ZaiError("Z.AI вернул пустой ответ.")
    return answer


def zai_models() -> list[str]:
    """Известные модели Z.AI; другую можно вписать в поле вручную."""
    return list(ZAI_MODELS)


def probe_zai_model(model: str, api_key: str,
                    timeout: float = PROBE_TIMEOUT) -> None:
    """Проверить ключ и модель Z.AI коротким запросом."""
    name = (model or "").strip()
    if not name:
        raise ZaiError("Не выбрана модель Z.AI.")
    _zai_chat(
        name,
        [{"role": "user", "content": "Ответь одним словом: ок"}],
        api_key,
        timeout,
        temperature=0,
        max_tokens=256,
    )


def list_models() -> list[str]:
    """Список установленных моделей Ollama (имена тегов)."""
    data = _request("/api/tags", timeout=10)
    names = []
    for item in data.get("models", []) or []:
        name = str(item.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def choose_model(models: Iterable[str]) -> str:
    """Выбрать модель по умолчанию из установленных."""
    available = list(models)
    for preferred in MODEL_PREFERENCE:
        if preferred in available:
            return preferred
    return available[0] if available else ""


def _clean_answer(answer: str) -> str:
    answer = (answer or "").replace("\r\n", "\n").replace("\r", "\n")
    # Рассуждения модели <think>…</think> — только в начале ответа: такой же
    # текст внутри блока кода статьи — часть статьи.
    answer = re.sub(r"^\s*<think>.*?</think>", "", answer, flags=re.S)
    # Ограды-обёртки (```md …```, ``` без метки) снимаются по тому же
    # правилу, что в экспорте (whosaid_article.classify_lines); блоки кода
    # (```python …) и «```текст```» остаются. Пустая обёртка даёт пустой
    # ответ — это ошибка, а не статья.
    return strip_markup_fences(answer).strip()


def chat(model: str, user_prompt: str, timeout: float = REQUEST_TIMEOUT,
         system: str | None = None, *, provider: str = PROVIDER_OLLAMA,
         api_key: str = "",
         provider_settings: dict | None = None,
         cancelled=None,
         on_retry=None) -> str:
    """Один запрос к выбранному провайдеру (без потоковой передачи)."""
    if cancelled is not None and cancelled.is_set():
        raise Cancelled("Обработка остановлена.")
    messages = [
        {"role": "system", "content": system or SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    if provider_settings is not None:
        try:
            answer = providers.chat(
                model, messages, provider_settings, timeout=timeout,
                cancelled=cancelled, on_retry=on_retry)
        except providers.ProviderCancelled as exc:
            raise Cancelled("Обработка остановлена.") from exc
        return _clean_answer(answer)
    if provider == PROVIDER_ZAI:
        answer = _zai_chat(model, messages, api_key, timeout)
        return _clean_answer(answer)
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {
            "temperature": 0.3,
            "top_p": 0.9,
            "num_ctx": 16384,
            "num_predict": 8192,
        },
    }
    data = _request("/api/chat", payload, timeout=timeout)
    message = data.get("message") or {}
    answer = _clean_answer(str(message.get("content") or ""))
    if not answer:
        raise OllamaError("Ollama вернула пустой ответ.")
    return answer


def _probe_one(model: str, timeout: float = PROBE_TIMEOUT) -> None:
    """Короткий запрос, чтобы понять, отвечает ли модель."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Ответь одним словом: ок"}],
        "stream": False,
        "think": False,
        "options": {
            "temperature": 0,
            "num_ctx": 1024,
            "num_predict": 8,
        },
    }
    data = _request("/api/chat", payload, timeout=timeout)
    answer = str((data.get("message") or {}).get("content") or "").strip()
    if not answer:
        raise OllamaError("модель вернула пустой ответ")


def probe_models(models: Iterable[str] | None = None,
                 timeout: float = PROBE_TIMEOUT
                 ) -> tuple[list[str], list[tuple[str, str]]]:
    """Проверить модели Ollama коротким запросом.

    Возвращает (рабочие, [(нерабочая, причина), ...]). Проверяются все
    модели из списка Ollama, включая облачные (``:cloud``), если они есть.
    """
    names = list(models) if models is not None else list_models()
    if not names:
        return [], []
    order = {name: index for index, name in enumerate(names)}
    working: list[str] = []
    failed: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=min(3, len(names))) as pool:
        futures = {pool.submit(_probe_one, name, timeout): name for name in names}
        for future in as_completed(futures):
            name = futures[future]
            try:
                future.result()
            except Exception as exc:                     # noqa: BLE001
                failed.append((name, str(exc)))
            else:
                working.append(name)
    working.sort(key=lambda name: order.get(name, 10**9))
    failed.sort(key=lambda item: order.get(item[0], 10**9))
    return working, failed


_PROBE_COND = threading.Condition()
_PROBE_RUNNING = False
_PROBE_CACHE: tuple[float, list[str], list[tuple[str, str]]] | None = None


def probe_models_cached(*, force: bool = False,
                        max_age: float = 600.0,
                        timeout: float = PROBE_TIMEOUT
                        ) -> tuple[list[str], list[tuple[str, str]]]:
    """Общий кэш проверки моделей для главного окна и редакторов.

    Пока одна проверка идёт, остальные ждут её результат, а не запускают
    вторую. Принудительная проверка — кнопкой «Проверить».
    """
    global _PROBE_RUNNING, _PROBE_CACHE
    with _PROBE_COND:
        if (not force and _PROBE_CACHE is not None
                and time.monotonic() - _PROBE_CACHE[0] <= max_age):
            return list(_PROBE_CACHE[1]), list(_PROBE_CACHE[2])
        while _PROBE_RUNNING:
            _PROBE_COND.wait()
            if _PROBE_CACHE is not None:
                return list(_PROBE_CACHE[1]), list(_PROBE_CACHE[2])
        _PROBE_RUNNING = True
    try:
        working, failed = probe_models(timeout=timeout)
    except Exception:
        with _PROBE_COND:
            _PROBE_RUNNING = False
            _PROBE_COND.notify_all()
        raise
    with _PROBE_COND:
        _PROBE_CACHE = (time.monotonic(), list(working), list(failed))
        _PROBE_RUNNING = False
        _PROBE_COND.notify_all()
    return working, failed


# ---------------------------------------------------------------------------
# Исходный текст
# ---------------------------------------------------------------------------

_LABEL_LINE = re.compile(
    r"^(?P<label>[^:\[\]\n]{1,60}?)(?:\s*\[[^\]]*\])?\s*:\s*(?P<body>.+)$"
)
_TIMED_LABEL_LINE = re.compile(
    r"^(?P<label>[^:\[\]\n]{1,60}?)\s*\[(?P<stamp>[^\]]+)\]\s*:\s*"
    r"(?P<body>.+)$"
)


def parse_clock(text: str) -> float | None:
    """Превратить «00:11», «1:02:03» или «01:02.500» в секунды."""
    value = (text or "").strip().replace(",", ".")
    parts = value.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        if len(parts) == 2:
            hours, minutes, seconds = 0, int(parts[0]), float(parts[1])
        else:
            hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def chapter_clock(seconds: float) -> str:
    """Время для тайм-кодов: «0:02:48», «1:00:14»."""
    total = max(0, int(round(float(seconds))))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def parse_labeled(text: str) -> list[tuple[str, str]]:
    """Разобрать текст WhoSaid «Имя [00:11]: реплика» в пары (имя, текст)."""
    result: list[tuple[str, str]] = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        match = _LABEL_LINE.match(line)
        if match:
            result.append((match.group("label").strip(), match.group("body").strip()))
        elif result:
            label, body = result[-1]
            result[-1] = (label, (body + " " + line).strip())
        else:
            result.append(("", line))
    return result


def parse_timed_cues(text: str) -> list[Cue]:
    """Разобрать текст «Имя [00:11]: ...» в реплики с временем.

    Возвращает [] для текста без временных меток: такой текст обрабатывается
    как обычный, без тайм-кодов.
    """
    turns: list[list] = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        match = _TIMED_LABEL_LINE.match(line)
        if match:
            start = parse_clock(match.group("stamp"))
            if start is None:
                if turns:
                    turns[-1][2] = (turns[-1][2] + " " + line).strip()
                else:
                    return []
                continue
            turns.append([match.group("label").strip(), start,
                          match.group("body").strip()])
        elif not turns:
            # Строка без метки до первой реплики: не рискуем потерять её.
            return []
        else:
            turns[-1][2] = (turns[-1][2] + " " + line).strip()
    if not turns:
        return []
    cues: list[Cue] = []
    for index, (label, start, body) in enumerate(turns):
        end = turns[index + 1][1] if index + 1 < len(turns) else start
        cues.append(Cue(float(start), float(max(start, end)), body, label))
    return cues


def transcript_labels(text: str) -> list[str]:
    """Имена говорящих в порядке первого появления."""
    labels: list[str] = []
    for label, _body in parse_labeled(text):
        if label and label not in labels:
            labels.append(label)
    return labels


def apply_names(text: str, names: dict[str, str]) -> str:
    """Заменить подписи «Участник N» на заданные имена."""
    turns = parse_labeled(text)
    if not any(label for label, _body in turns):
        return text
    lines = []
    for label, body in turns:
        shown = names.get(label, label)
        lines.append(f"{shown}: {body}" if shown else body)
    return "\n".join(lines)


def cues_to_text(cues: Iterable[Cue], *, names: dict[str, str] | None = None,
                 with_time: bool = False) -> str:
    """Текст реплик: каждая с новой строки, с именем и временем по желанию."""
    names = names or {}
    lines = []
    for cue in cues:
        text = " ".join((cue.text or "").split())
        if text:
            label = names.get(cue.speaker, cue.speaker) if cue.speaker else ""
            line = f"{label}: {text}" if label else text
            if with_time:
                line = f"[{chapter_clock(cue.start)}] {line}"
            lines.append(line)
    return "\n".join(lines)


def align_cues(cues: Iterable[Cue], diarization: list[dict]) -> list[tuple[str, str]]:
    """Разложить субтитры по участникам диаризации и склеить подряд идущие."""
    cues = list(cues)
    if not cues or not diarization:
        return []
    raw: list[tuple[object, str]] = []
    for cue in cues:
        text = " ".join((cue.text or "").split())
        if not text:
            continue
        best = None
        best_overlap = 0.0
        for item in diarization:
            overlap = (min(cue.end, float(item["end"]))
                       - max(cue.start, float(item["start"])))
            if overlap > best_overlap:
                best_overlap = overlap
                best = item
        if best is None:
            middle = (cue.start + cue.end) / 2.0
            best = min(
                diarization,
                key=lambda item: abs((float(item["start"]) + float(item["end"])) / 2.0
                                     - middle),
            )
        raw.append((best.get("speaker"), text))

    labels: dict[object, str] = {}
    merged: list[list] = []
    for speaker, text in raw:
        if speaker not in labels:
            labels[speaker] = f"Участник {len(labels) + 1}"
        shown = labels[speaker]
        if merged and merged[-1][0] == shown:
            merged[-1][1] = (merged[-1][1] + " " + text).strip()
        else:
            merged.append([shown, text])
    return [(label, text) for label, text in merged]


def assign_speakers(cues: Iterable[Cue], diarization: list[dict]) -> list[Cue]:
    """Назначить подписи участников репликам, сохранив их время."""
    cues = list(cues)
    if not cues or not diarization:
        return cues
    labels: dict[object, str] = {}
    result: list[Cue] = []
    for cue in cues:
        best = None
        best_overlap = 0.0
        for item in diarization:
            overlap = (min(cue.end, float(item["end"]))
                       - max(cue.start, float(item["start"])))
            if overlap > best_overlap:
                best_overlap = overlap
                best = item
        if best is None:
            middle = (cue.start + cue.end) / 2.0
            best = min(
                diarization,
                key=lambda item: abs((float(item["start"]) + float(item["end"])) / 2.0
                                     - middle),
            )
        speaker = best.get("speaker")
        if speaker not in labels:
            labels[speaker] = f"Участник {len(labels) + 1}"
        result.append(Cue(cue.start, cue.end, cue.text, labels[speaker]))
    return result


def turns_to_text(turns: Iterable[tuple[str, str]]) -> str:
    lines = []
    for label, text in turns:
        text = " ".join((text or "").split())
        if text:
            lines.append(f"{label}: {text}" if label else text)
    return "\n".join(lines)


def split_chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Разрезать текст по строкам/репликам, не превышая limit знаков."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    chunks: list[str] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if current:
            chunks.append("\n".join(current))
            current = []
            size = 0

    def add_piece(piece: str) -> None:
        nonlocal size
        if current and size + len(piece) + 1 > limit:
            flush()
        current.append(piece)
        size += len(piece) + 1

    for line in lines:
        if len(line) <= limit:
            add_piece(line)
            continue
        # Очень длинная реплика: режем по предложениям.
        sentences = re.split(r"(?<=[.!?…])\s+", line)
        buffer = ""
        for sentence in sentences:
            while len(sentence) > limit:
                if buffer:
                    add_piece(buffer)
                    buffer = ""
                cut = sentence.rfind(" ", 0, limit)
                if cut < limit // 2:
                    cut = limit
                add_piece(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if len(buffer) + len(sentence) + 1 > limit and buffer:
                add_piece(buffer)
                buffer = ""
            buffer = (buffer + " " + sentence).strip()
        if buffer:
            add_piece(buffer)
    flush()
    return chunks


# ---------------------------------------------------------------------------
# Запросы
# ---------------------------------------------------------------------------

def build_prompt(text: str, mode: str, *, notes: bool = False,
                 first: bool = True, part: int = 1, total: int = 1,
                 context: str = "", with_time: bool = False) -> str:
    """Собрать запрос к модели. Текст уже размечен «Имя: реплика»."""
    if mode not in MODES:
        raise ValueError(f"Неизвестный режим: {mode}")
    rules = [
        f"Подготовь текст в режиме «{MODES[mode]}».",
        "",
        "Правила:",
        "- Исправляй ошибки распознавания (имена, термины, числа), ставь "
        "пунктуацию и прописные буквы; не меняй смысл.",
        "- Абзацы связные, по 3–8 предложений; не дроби текст на короткие "
        "строки субтитров.",
        "- В начале каждой реплики говорящего ставь его подпись жирным: "
        "**И. Фамилия.** — с точкой после имени, без двоеточия. Если в "
        "исходнике реплики уже помечены «Имя: текст», "
        "сохраняй именно этих говорящих и их подписи; не придумывай новые "
        "имена. Если подписей нет и имя в тексте не названо — не подписывай "
        "реплику выдуманным именем.",
        "- Если в сведениях от пользователя ниже указаны имена говорящих, "
        "используй их в подписях там, где по смыслу ясно, кто говорит; "
        "не приписывай реплики наугад.",
        ("- Сохраняй время начала реплик из исходника: каждый абзац начинай "
         "со времени в квадратных скобках [H:MM:SS], например "
         "«[0:02:48] **И. Фамилия.** Текст…». Время бери только из "
         "источника, не придумывай; внутри абзаца время не ставь."
         if with_time else
         "- Не добавляй метки времени, списки, таблицы и иностранные слова "
         "без нужды."),
        "- " + MODE_HINTS[mode],
    ]
    if notes:
        rules.append(
            "- Если для понимания нужны пояснения терминов, имён или чисел, "
            "поставь в тексте номер в квадратных скобках, например [1], а в "
            "конце добавь раздел «### Примечания» со строками «1. ...». "
            "Не выдумывай факты; если не уверен — не добавляй."
        )
    else:
        rules.append("- Примечания, сноски и пояснения не добавляй.")
    if context.strip():
        rules += [
            "",
            "Сведения от пользователя (учитывай, но не выдумывай сверх них):",
            context.strip(),
        ]

    if first:
        rules += [
            "",
            "Формат ответа (Markdown):",
            "Строка 1: # Заголовок (короткое название по содержанию, до 12 слов)",
            "Строка 2: ## Подзаголовок. Для дословной вычитки — вроде "
            "«Комментарий …», для литературной — «Литературная редакция "
            "комментария …».",
            "Абзац вступления в курсиве: начни с «Выправленная дословная "
            "версия расшифровки.» или «Литературная редакция расшифровки.» "
            "(2–4 предложения, без выдуманных фактов). Если ниже даны "
            "сведения от пользователя, включи во вступление, кто "
            "комментирует, кто задаёт вопросы, где и когда опубликовано — "
            "только то, что дано.",
            "Далее 2–8 смысловых разделов: ### Название раздела",
            "Под разделом — абзацы.",
        ]
    else:
        rules += [
            "",
            f"Это продолжение того же текста (часть {part} из {total}). "
            "Верни только продолжение: новые разделы «### …» и абзацы. "
            "Не повторяй заголовок «#», подзаголовок «##» и вступление.",
        ]
    rules += [
        "",
        "ИСХОДНИК:",
        text,
    ]
    return "\n".join(rules)


def _header_key(line: str) -> str:
    """Строка шапки без разметки и регистра — для сравнения с первой частью."""
    # Знаки препинания и цифры сохраняются: «Цена: 1,5» и «Цена: 1–5»,
    # «Да!» и «Да?» — разные строки.
    text = re.sub(r"^\s*#{1,6}\s*", "", line or "").strip()
    # Снимаются только парные знаки выделения (_…_, *…*, **…**): одиночная
    # «*» в конце («## Условия*») — сноска, часть заголовка.
    while len(text) >= 2 and text[0] in "_*" and text[-1] == text[0]:
        text = text[1:-1].strip()
    return re.sub(r"\s+", " ", text).lower()


def _is_intro_line(line: str) -> bool:
    # «* **План**» и «_ текст_» — пункт списка и обычный текст, не курсив
    # (то же правило, что в whosaid_article).
    return len(line) > 2 and (
        (line.startswith("_") and line.endswith("_")
         and not line.startswith("_ "))
        or (line.startswith("*") and line.endswith("*")
            and not line.startswith(("**", "* "))))


# Служебная фраза модели перед текстом: «Вот статья:», «Конечно, вот
# продолжение:», «Конечно! Ниже — текст:», «Here is the article:». Только
# целая строка такого вида; «Четвёртый сказал:» или «Конечно, операция
# длилась два часа.» — текст статьи.
_SERVICE_LINE = re.compile(
    r"^(?:(?:конечно|хорошо|готово|отлично|sure|certainly|of course|okay|ok)"
    r"[!,.]?\s*)?"
    r"(?:"
    # «Вот статья:», «Ниже — продолжение текста:», «Вот исправленный текст:»
    # «Ниже представлен отредактированный вариант текста:», «Вот продолжение
    # вычитанного текста:», «Вот текст в формате Markdown:»
    r"(?:вот|ниже)\s*(?:[—–-]\s*)?"
    r"(?:(?:представлен\w*|приведен\w*|приведён\w*)\s+)?"
    r"(?:(?:обработанн\w*|исправленн\w*|отредактированн\w*|готов\w*|"
    r"литературн\w*|дословн\w*|ваш\w*|запрошенн\w*|следующ\w*|"
    r"вычитанн\w*|выправленн\w*|переработанн\w*|итогов\w*|полн\w*|"
    r"окончательн\w*|финальн\w*)\s+)?"
    r"(?:статья|статьи|текст|текста|продолжение|продолжения|вычитка|"
    r"редакция|редакции|расшифровка|результат|версия|часть|вариант)"
    r"(?:\s+(?:\w+\s+)?(?:статьи|текста|расшифровки))?"
    r"(?:\s+в\s+формате\s+markdown)?"
    # «Продолжение вычитки:», «Продолжение текста:»
    r"|(?:продолжение|окончание)\s+(?:вычитки|текста|статьи|расшифровки|"
    r"редакции)"
    r"|(?:here is|here's|below is)\s+(?:the\s+)?(?:\w+\s+)?"
    r"(?:article|text|continuation|transcript|result|version)"
    r"(?:\s+of\s+the\s+(?:\w+\s+)?(?:article|text|transcript))?"
    r"(?:\s+in\s+markdown(?:\s+format)?)?"
    r")\s*:$",
    re.IGNORECASE)


def _is_service_line(line: str) -> bool:
    return bool(_SERVICE_LINE.match((line or "").strip()))


def _has_content(answer: str) -> bool:
    """Есть ли в ответе текст статьи (не только служебные фразы и ограды).

    Строки оград блока кода — не текст: ответ из пустого «```python ```»
    так же пуст, как пустая обёртка.
    """
    for line, kind in classify_lines(answer or ""):
        if not line.strip():
            continue
        if kind in ("code", "inline"):
            return True
        if kind == "text" and not _is_service_line(line):
            return True
    return False


def _header_role(line: str) -> str:
    """Роль строки шапки статьи: title («#»), subtitle («##»), intro (курсив)."""
    if re.match(r"^#\s+\S", line):
        return "title"
    if re.match(r"^##\s+\S", line):
        return "subtitle"
    if _is_intro_line(line):
        return "intro"
    return ""


def _leading_header(text: str) -> set[tuple[str, str]]:
    """Шапка в начале ответа: пары (роль, текст) до первой строки текста."""
    header: set[tuple[str, str]] = set()
    roles_seen: set[str] = set()
    for raw in (text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if not header and _is_service_line(line):
            continue
        role = _header_role(line)
        # Шапка — каждая роль не больше одного раза; дальше начинается текст.
        if not role or role in roles_seen:
            break
        roles_seen.add(role)
        key = _header_key(line)
        if key:
            header.add((role, key))
    return header


def _strip_repeated_header(answer: str, first_answer: str = "") -> str:
    """Убрать из ответа-продолжения шапку, повторённую из первой части.

    Сравнивается только шапка в начале первой части («#», «##», курсивное
    вступление) и с учётом роли строки: «## Заголовок» в продолжении — новый
    раздел, даже если «# Заголовок» был названием статьи. Служебная фраза
    («Конечно, вот продолжение:») снимается, только если за ней идёт
    повторённая шапка. Всё прочее — текст статьи, он остаётся.
    """
    known = _leading_header(first_answer)
    lines = answer.split("\n")

    def next_text(start: int) -> int:
        while start < len(lines) and not lines[start].strip():
            start += 1
        return start

    index = next_text(0)
    # Перед повторённой шапкой снимаются служебные фразы из списка (их может
    # быть несколько: «Вот продолжение:», «Ниже — текст:»). Только из списка:
    # строка «Он записал буквально:» — речь из записи, даже если за ней
    # повторён заголовок.
    after = index
    while after < len(lines) and _is_service_line(lines[after]):
        after = next_text(after + 1)
    if after != index and after < len(lines):
        line = lines[after].strip()
        if (_header_role(line), _header_key(line)) in known:
            index = after
    consumed: set[str] = set()
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        role = _header_role(line)
        # Каждая роль шапки снимается не больше одного раза: второй такой же
        # «##» — уже раздел статьи.
        if role not in consumed and (role, _header_key(line)) in known:
            consumed.add(role)
            index += 1
            continue
        break
    return "\n".join(lines[index:]).strip()


def _normalize_subtitle(mode: str, subtitle: str) -> str:
    text = subtitle.strip()
    if mode == "verbatim":
        text = re.sub(r"Литературная редакция", "Дословная вычитка", text,
                      flags=re.IGNORECASE)
        if not text.lower().startswith(("комментарий", "дословная")):
            text = "Комментарий " + text if text else "Комментарий"
    else:
        text = re.sub(r"Дословная вычитка", "Литературная редакция", text,
                      flags=re.IGNORECASE)
        if "литературная редакция" not in text.lower():
            if text.lower().startswith("комментарий"):
                text = "Литературная редакция " + text[0].lower() + text[1:]
            elif text:
                text = "Литературная редакция комментария " + text
            else:
                text = "Литературная редакция"
    text = text.strip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].rstrip()
    return text


def finalize(markdown: str, mode: str, fallback_title: str,
             notes: bool = False) -> str:
    """Привести ответ модели к виду «заголовок → подзаголовок → разделы»."""
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    # Модели иногда ставят двоеточие после подписи говорящего. Блоки кода
    # и «```текст```» — буквальный текст, их не трогаем (правило оград —
    # whosaid_article.classify_lines).
    # Пробелы в конце снимаются только у текста; у строк кода они — часть кода.
    lines = [
        re.sub(r"\*\*([^*\n]{1,60}?):\s*\*\*", r"**\1.**", line).rstrip()
        if kind == "text" else line
        for line, kind in classify_lines(text)]
    # Отбрасываем только однозначную служебную фразу перед заголовком статьи
    # («Вот статья:», «Конечно! Ниже — текст:»). Всё прочее до первого
    # заголовка — текст статьи (модель могла начать с абзацев, а первым
    # заголовком дать «###»); его сохраняем.
    first_heading = next(
        (i for i, line in enumerate(lines)
         if re.match(r"^\s*#{1,4}\s+\S", line)), None)
    if first_heading is not None and re.match(r"^\s*#\s+\S",
                                              lines[first_heading]):
        preamble = [line.strip() for line in lines[:first_heading]
                    if line.strip()]
        if (preamble and len(preamble) <= 2
                and all(_is_service_line(line) for line in preamble)):
            lines = lines[first_heading:]
    # Убираем пустые строки в начале.
    while lines and not lines[0].strip():
        lines.pop(0)

    title = ""
    subtitle = ""
    if lines and re.match(r"^\s*#\s+\S", lines[0]):
        title = re.sub(r"^\s*#\s+", "", lines[0]).strip()
        lines = lines[1:]
        # Пустая строка между «#» и «##» — обычная разметка.
        while lines and not lines[0].strip():
            lines.pop(0)
    if lines and re.match(r"^\s*##\s+\S", lines[0]):
        subtitle = re.sub(r"^\s*##\s+", "", lines[0]).strip()
        lines = lines[1:]
    if not title:
        title = fallback_title or "Расшифровка"
    title = title.strip()
    if title.endswith(".") and not title.endswith("..."):
        title = title[:-1].rstrip()
    if not subtitle:
        subtitle = _normalize_subtitle(
            mode, "Дословная вычитка" if mode == "verbatim"
            else "Литературная редакция")
    else:
        subtitle = _normalize_subtitle(mode, subtitle)

    # Если вступление не выделено курсивом/отсутствует — добавим своё.
    while lines and not lines[0].strip():
        lines.pop(0)
    has_intro = False
    if lines:
        candidate = lines[0].strip()
        if _is_intro_line(candidate):
            has_intro = True

    result = [f"# {title}", f"## {subtitle}"]
    if has_intro:
        result.append(lines[0].strip())
        lines = lines[1:]
    else:
        result.append(f"_{INTRO_TEMPLATES[mode]}_")
    while lines and not lines[0].strip():
        lines.pop(0)
    result.append("")
    result.extend(lines)
    return "\n".join(result).rstrip() + "\n"


def process_text(text: str, mode: str, model: str, *, notes: bool = False,
                 title: str = "", context: str = "",
                 progress: Progress | None = None, cancelled=None,
                 with_time: bool = False,
                 provider: str = PROVIDER_OLLAMA,
                 api_key: str = "",
                 provider_settings: dict | None = None) -> str:
    """Обработать текст через Ollama или Z.AI. Вернуть Markdown."""
    if not (text or "").strip():
        raise ValueError("Нет текста для обработки.")
    if not (model or "").strip():
        raise ValueError("Не выбрана модель ИИ.")

    def report(message: str, fraction: float) -> None:
        if progress:
            progress(message, max(0.0, min(1.0, float(fraction))))

    def check_cancel() -> None:
        if cancelled is not None and cancelled.is_set():
            raise Cancelled("Обработка остановлена.")

    report("Готовлю текст…", 0.02)
    chunks = split_chunks(text, SINGLE_LIMIT) if len(text) <= SINGLE_LIMIT \
        else split_chunks(text, CHUNK_CHARS)
    # Если одна строка не влезла в SINGLE_LIMIT, split_chunks всё равно
    # разрежет её на части.
    total = len(chunks)
    if total > 1 and notes:
        notes = False  # примечания пока делаются только для цельного текста

    parts: list[str] = []
    for index, chunk in enumerate(chunks, 1):
        check_cancel()
        report(f"ИИ обрабатывает часть {index} из {total}…",
               (index - 1 + 0.2) / max(1, total))
        prompt = build_prompt(chunk, mode, notes=notes, first=(index == 1),
                              part=index, total=total, context=context,
                              with_time=with_time)
        def on_retry(message: str) -> None:
            report(message, (index - 1 + 0.2) / max(1, total))

        try:
            try:
                answer = chat(model, prompt, provider=provider, api_key=api_key,
                              provider_settings=provider_settings,
                              cancelled=cancelled, on_retry=on_retry)
            except (OSError, http.client.HTTPException) as exc:
                # Обрыв или таймаут при чтении тела ответа: готовые части
                # должны сохраниться так же, как при ошибке провайдера.
                raise providers.ProviderError(
                    f"Связь прервалась во время ответа модели: {exc}") from exc
            if index > 1:
                answer = _strip_repeated_header(answer, parts[0] if parts else "")
            if not _has_content(answer):
                # Пустой ответ (одни «размышления», только повтор шапки или
                # одна служебная фраза «Вот продолжение:») не превращаем в
                # статью из заготовок и не считаем частью.
                raise providers.ProviderError(
                    "Модель вернула пустой ответ. Попробуйте ещё раз или "
                    "выберите другую модель.")
        except providers.ProviderError as exc:
            if total > 1:
                message = (f"Не удалось обработать часть {index} из {total}.\n"
                           + str(exc))
                done = [part.strip() for part in parts if part.strip()]
                if done:
                    # Готовые части не выбрасываем: за них уже заплачено
                    # временем и токенами.
                    raise PartialResult(
                        message,
                        finalize("\n\n".join(done), mode, title, notes),
                        index - 1, total,
                        status=exc.status, retry_after=exc.retry_after,
                    ) from exc
                raise providers.ProviderError(
                    message, status=exc.status, retry_after=exc.retry_after,
                ) from exc
            raise
        parts.append(answer)
        report(f"Часть {index} из {total} готова.", index / max(1, total))

    markdown = "\n\n".join(part.strip() for part in parts if part.strip())
    markdown = finalize(markdown, mode, title, notes)
    report("Готово.", 1.0)
    return markdown


# ---------------------------------------------------------------------------
# Тайм-коды глав
# ---------------------------------------------------------------------------

_CHAPTER_LINE = re.compile(
    # (?!\d|:\d) — время берётся целиком: «0:01:00» без названия не должно
    # разбираться как «0:01» с названием «:00»; «0:01:00: Глава» — глава.
    r"^\s*(?:[-*•]\s*)?(?:\[)?(?P<time>\d{1,3}:\d{2}(?::\d{2})?)(?!\d|:\d)(?:\])?"
    r"\s*(?:[—–:-]\s*)?(?P<title>.+?)\s*$"
)
_BRACKET_TIME = re.compile(r"^\s*\[([^\]]+)\]")


def parse_chapter_lines(text: str) -> list[tuple[float, str]]:
    """Разобрать ответ модели «0:02:48 Название» в (секунды, название)."""
    chapters: list[tuple[float, str]] = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        line = line.replace("**", "").replace("`", "").strip()
        match = _CHAPTER_LINE.match(line)
        if not match:
            continue
        seconds = parse_clock(match.group("time"))
        if seconds is None:
            continue
        title = match.group("title").strip()
        title = re.sub(r"^[#*\-\s]+", "", title)
        title = title.replace("**", "").strip().strip("\"'«»")
        title = re.sub(r"\s+", " ", title)
        if title.endswith(".") and not title.endswith("..."):
            title = title[:-1].rstrip()
        # Название — хотя бы одна буква: «0:01:00 :00» и «0:01 —» не главы.
        if len(title) < 2 or not re.search(r"[^\W\d_]", title):
            continue
        chapters.append((float(seconds), title))
    return chapters


def _snap_to_source(seconds: float, starts: list[float],
                    max_diff: float = 15.0) -> float:
    """Подтянуть время главы к ближайшему началу реплики."""
    if not starts or seconds <= 0.5:
        return max(0.0, seconds)
    from bisect import bisect_left
    index = bisect_left(starts, seconds)
    candidates = []
    if index < len(starts):
        candidates.append(starts[index])
    if index > 0:
        candidates.append(starts[index - 1])
    nearest = min(candidates, key=lambda value: abs(value - seconds))
    if abs(nearest - seconds) <= max_diff:
        return nearest
    return seconds


def _chapter_prompt(text: str, *, target: int, first: bool,
                    part: int, total: int, context: str = "") -> str:
    rules = [
        "Ты делаешь тайм-коды (главы) для видео по расшифровке.",
        "Верни только строки формата `H:MM:SS Название`, без Markdown, "
        "нумерации, пояснений и пустых строк.",
        f"Для этого фрагмента выдели ровно {target} смысловых глав: это "
        "оглавление, а не пересказ. Объединяй близкие вопросы в одну главу, "
        "не делай отдельную главу для приветствия, погоды и технических "
        "реплик, если это не главная тема.",
        "Время бери только из меток `[H:MM:SS]` в исходнике; не придумывай "
        "время. Название — 2–7 слов, по-русски, без точки в конце.",
        "Не пиши общих фраз вроде «Обсуждение темы»; называй конкретную тему.",
    ]
    if first:
        rules.append(
            "Это начало списка. Если по смыслу подходит, начни со строки "
            "`0:00:00 Вступление`; иначе — с первой подходящей темы."
        )
    else:
        rules.append(
            f"Это продолжение списка (часть {part} из {total}); не повторяй "
            "главы из предыдущих частей."
        )
    if context.strip():
        rules += ["", "Сведения от пользователя:", context.strip()]
    rules += ["", "ИСХОДНИК:", text]
    return "\n".join(rules)


def generate_chapters(cues: Iterable[Cue], model: str, *,
                      context: str = "", progress: Progress | None = None,
                      cancelled=None, provider: str = PROVIDER_OLLAMA,
                      api_key: str = "",
                      provider_settings: dict | None = None) -> str:
    """Сделать список глав в формате образца: «0:02:48 Название»."""
    cues = list(cues)
    if not (model or "").strip():
        raise ValueError("Не выбрана модель ИИ.")
    timed = cues_to_text(cues, with_time=True)
    if not timed.strip():
        raise ValueError("В источнике нет размеченных по времени реплик.")

    def report(message: str, fraction: float) -> None:
        if progress:
            progress(message, max(0.0, min(1.0, float(fraction))))

    def check_cancel() -> None:
        if cancelled is not None and cancelled.is_set():
            raise Cancelled("Обработка остановлена.")

    chunks = split_chunks(timed, CHAPTER_CHUNK_CHARS)
    total = len(chunks)
    source_end = max(max(float(cue.end), float(cue.start)) for cue in cues)

    def chunk_times(chunk: str) -> list[float]:
        values: list[float] = []
        for line in chunk.splitlines():
            match = _BRACKET_TIME.match(line)
            if match:
                value = parse_clock(match.group(1))
                if value is not None:
                    values.append(value)
        return values

    all_times = [chunk_times(chunk) for chunk in chunks]
    # Отрезок времени каждой части: от её первой отметки (у первой — от
    # нуля) до первой отметки следующей части (у последней — до конца
    # записи). Глава части должна лежать в её отрезке.
    extents: list[tuple[float, float]] = []
    for position, times in enumerate(all_times):
        if not times and total > 1:
            # Часть без отметок времени (кусок одной очень длинной реплики):
            # проверить её главы не по чему — прежние тайм-коды не трогаем.
            raise OllamaError(
                f"В части {position + 1} из {total} нет отметок времени — "
                "тайм-коды для неё не проверить. Разбейте длинную реплику.")
        low = 0.0 if position == 0 else min(times)
        later = [min(t) for t in all_times[position + 1:] if t]
        high = later[0] if later else source_end
        extents.append((low, high))
    raw_chapters: list[tuple[float, str, int]] = []
    for index, chunk in enumerate(chunks, 1):
        check_cancel()
        report(f"Делаю тайм-коды: часть {index} из {total}…",
               (index - 1) / max(1, total))
        times = all_times[index - 1]
        duration = (max(times) - min(times)) if len(times) >= 2 else 0.0
        minutes = duration / 60.0
        target = max(2, min(12, int(round(minutes / 2.0)) or 2))
        prompt = _chapter_prompt(
            chunk, target=target, first=(index == 1), part=index,
            total=total, context=context)
        def on_retry(message: str) -> None:
            report(message, (index - 1) / max(1, total))

        try:
            answer = chat(model, prompt, system=CHAPTER_SYSTEM_PROMPT,
                          provider=provider, api_key=api_key,
                          provider_settings=provider_settings,
                          cancelled=cancelled, on_retry=on_retry)
        except providers.ProviderError as exc:
            if total > 1:
                raise providers.ProviderError(
                    f"Не удалось сделать тайм-коды: часть {index} из {total}.\n"
                    + str(exc),
                    status=exc.status, retry_after=exc.retry_after,
                ) from exc
            raise
        found = parse_chapter_lines(answer)
        # Главы этой части — в её отрезке времени (±1 с): «0:59:59» в ролике
        # на полторы минуты, повтор глав прошлой части или глава из
        # следующей части — не главы этой части.
        low, high = extents[index - 1]
        found = [item for item in found
                 if low - 1.0 <= item[0] <= min(high, source_end) + 1.0]
        if not found:
            # Часть без глав — неполный список: старые тайм-коды в окне
            # заменять им нельзя.
            raise OllamaError(
                f"Модель не вернула тайм-коды в нужном формате "
                f"(часть {index} из {total}).")
        raw_chapters.extend((seconds, title, index) for seconds, title in found)
        report(f"Тайм-коды: часть {index} из {total} готова.",
               index / max(1, total))

    if not raw_chapters:
        raise OllamaError("Модель не вернула тайм-коды в нужном формате.")
    starts = sorted(float(cue.start) for cue in cues)
    snapped = [(round(_snap_to_source(seconds, starts), 2), title, part)
               for seconds, title, part in raw_chapters]
    # При совпадении времени остаётся глава более ранней части.
    snapped.sort(key=lambda item: (item[0], item[2], item[1]))
    unique: list[tuple[float, str]] = []
    contributed: set[int] = set()
    for seconds, title, part in snapped:
        # Повтор — то, что в списке покажется тем же временем «0:01:01».
        if unique and (abs(unique[-1][0] - seconds) < 0.5
                       or chapter_clock(unique[-1][0]) == chapter_clock(seconds)):
            continue
        unique.append((seconds, title))
        contributed.add(part)
    missing = [part for part in range(1, total + 1) if part not in contributed]
    if missing:
        # Все главы части совпали с главами прошлой (после привязки к
        # репликам) — список неполный, прежние тайм-коды остаются.
        raise OllamaError(
            "Модель повторила главы предыдущей части вместо новых "
            f"(часть {missing[0]} из {total}). Попробуйте ещё раз.")
    if not unique:
        unique.append((0.0, "Вступление"))
    elif unique[0][0] > 0.5:
        title_lower = unique[0][1].lower()
        if any(word in title_lower for word in
               ("вступ", "начал", "интро", "застав")):
            unique[0] = (0.0, unique[0][1])
        else:
            unique.insert(0, (0.0, "Вступление"))
    lines = [f"{chapter_clock(seconds)} {title}" for seconds, title in unique]
    report("Тайм-коды готовы.", 1.0)
    return "\n".join(lines) + "\n"
