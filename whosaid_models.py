# -*- coding: utf-8 -*-
"""Настройки моделей WhoSaid: провайдеры, модели, ключи и OAuth-токены.

Встроенный каталог провайдеров лежит рядом в
``whosaid_provider_catalog.json``. Пользовательские настройки и секреты
хранятся отдельно, в профиле пользователя:

    %APPDATA%\\WhoSaid\\models.json      — провайдеры и выбранные модели
    %APPDATA%\\WhoSaid\\credentials.json — API-ключи и OAuth-токены

Поля провайдера и ключей не показываются на панели Текстового редактора:
там остаются только выпадающие списки провайдера, модели и режима.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from whosaid_oauth import OAuthError, refresh_credential


class ModelError(RuntimeError):
    """Ошибка настройки или использования модели."""


PROTOCOLS = (
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
    "ollama",
)

PROTOCOL_LABELS = {
    "openai-completions": "OpenAI-совместимый (chat/completions)",
    "openai-responses": "OpenAI Responses API",
    "anthropic-messages": "Anthropic Messages API",
    "google-generative-ai": "Google Gemini API",
    "ollama": "Ollama (локально)",
}

# Вход по OAuth: только документированный для сторонних программ вход
# OpenRouter (PKCE, выдаёт пользователю его API-ключ). Входы подписками
# ChatGPT/Codex, Claude и Grok убраны в 0.8.7 — см. RETIRED_PROVIDERS.
ALLOWED_OAUTH_FLOWS = frozenset({"openrouter"})

# Провайдеры, которые WhoSaid больше не предлагает: их условия запрещают
# такое использование в сторонней программе (условия прочитаны 18.12.2026).
# Записи, добавленные в старых версиях, остаются в списке, но не работают и
# объясняют причину — пользователь сам удалит их или выберет замену.
_PLAN_ONLY = ("Подписка «{plan}» по правилам провайдера — только для "
              "инструментов программиста. Для WhoSaid нужен обычный API: "
              "{instead}.")
_QWEN_INSTEAD = ("обычный (pay-as-you-go) API Alibaba Model Studio — добавьте "
                 "своего провайдера с его адресом и ключом")
RETIRED_PROVIDERS: dict[str, str] = {
    "openai-codex": (
        "OpenAI не разрешает сторонним программам работать через ChatGPT "
        "(backend-api) по входу подпиской. Используйте провайдера «OpenAI» "
        "с API-ключом."),
    "github-copilot": (
        "GitHub Copilot доступен сторонним программам только через "
        "Copilot SDK со своим OAuth-приложением; прямые запросы с токеном "
        "GitHub WhoSaid не поддерживает."),
    "kimi-coding": _PLAN_ONLY.format(
        plan="Kimi For Coding", instead="провайдер «Moonshot AI» с API-ключом"),
    "zai-coding-cn": _PLAN_ONLY.format(
        plan="GLM Coding Plan", instead="провайдер «Z.AI» с API-ключом"),
    "qwen-token-plan": _PLAN_ONLY.format(
        plan="Qwen Token Plan", instead=_QWEN_INSTEAD),
    "qwen-token-plan-cn": _PLAN_ONLY.format(
        plan="Qwen Token Plan", instead=_QWEN_INSTEAD),
    "qwen-token-plan-individual": _PLAN_ONLY.format(
        plan="Qwen Token Plan", instead=_QWEN_INSTEAD),
    "qwen-token-plan-individual-cn": _PLAN_ONLY.format(
        plan="Qwen Token Plan", instead=_QWEN_INSTEAD),
    "xiaomi-token-plan-ams": _PLAN_ONLY.format(
        plan="Xiaomi Token Plan", instead="провайдер «Xiaomi» с API-ключом"),
    "xiaomi-token-plan-cn": _PLAN_ONLY.format(
        plan="Xiaomi Token Plan", instead="провайдер «Xiaomi» с API-ключом"),
    "xiaomi-token-plan-sgp": _PLAN_ONLY.format(
        plan="Xiaomi Token Plan", instead="провайдер «Xiaomi» с API-ключом"),
}


def retired_reason(provider_id: str) -> str:
    """Почему провайдер больше не работает в WhoSaid (пусто — работает)."""
    return RETIRED_PROVIDERS.get(str(provider_id or "").strip().lower(), "")


# Адреса снятых способов подключения: подписки и тарифы «для инструментов
# программиста». Запросы на них не отправляются, как бы провайдер ни назывался
# (свой провайдер, сменённый адрес). Пара «хост, начало пути».
_PROHIBITED_ENDPOINTS: tuple[tuple[str, str], ...] = (
    # Адреса — из каталога 0.8.6 (снятые провайдеры).
    ("chatgpt.com", "/backend-api"),
    ("api.kimi.com", "/coding"),
    ("open.bigmodel.cn", "/api/coding"),
    ("api.individual.githubcopilot.com", ""),
    ("token-plan.maas.qwencloudapi.com", ""),
    ("token-plan.maas.qianwenaiapi.com", ""),
    ("token-plan-ams.xiaomimimo.com", ""),
    ("token-plan-cn.xiaomimimo.com", ""),
    ("token-plan-sgp.xiaomimimo.com", ""),
)


def url_problem(base_url: str) -> str:
    """Почему адрес API не подходит (пусто — подходит).

    Принимается только обычный адрес http(s)://хост/путь: urllib понимает и
    другие записи («URL: https://…»), и проверка снятых адресов по ним
    обходилась бы.
    """
    text = str(base_url or "").strip()
    bad = ("Адрес API должен начинаться с http:// или https:// и "
           f"содержать имя сервера: «{text}».")
    try:
        parsed = urllib.parse.urlsplit(text)
        parsed.port             # ValueError: порт не число или вне 0–65535
    except ValueError:
        # «http://[::1», «http://localhost:port» — адрес не разбирается.
        return bad
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return bad
    if "%" in parsed.netloc:
        # «api.kimi.com%3A443», «api%2Ekimi.com»: urllib.request раскроет
        # %XX уже после проверки, и сервер окажется другим. В обычном
        # адресе API знака % в имени сервера не бывает.
        return ("В имени сервера адреса API не должно быть знака «%»: "
                f"«{text}».")
    return prohibited_endpoint_reason(text)


def _request_host(parsed: urllib.parse.SplitResult) -> str:
    """Имя сервера так, как его поймёт urllib.request (он раскрывает %XX)."""
    host = urllib.parse.unquote(parsed.hostname or "")
    return host.lower().rstrip(".")


def prohibited_endpoint_reason(base_url: str) -> str:
    """Причина отказа, если адрес — снятый способ подключения (иначе пусто)."""
    try:
        parsed = urllib.parse.urlsplit(str(base_url or "").strip())
    except ValueError:
        return ""               # неразборчивый адрес отклоняет url_problem()
    host = _request_host(parsed)
    path = urllib.parse.unquote(parsed.path or "").lower()
    while "//" in path:
        path = path.replace("//", "/")
    for bad_host, bad_path in _PROHIBITED_ENDPOINTS:
        if (host == bad_host or host.endswith("." + bad_host)) and path.startswith(bad_path):
            return (f"Адрес {host}{bad_path} — подключение по подписке или "
                    "тарифу для инструментов программиста; условия провайдера "
                    "не разрешают использовать его в WhoSaid. Нужен обычный "
                    "API-ключ провайдера.")
    return ""


OLLAMA_PROVIDER = "ollama"
ZAI_PROVIDER = "zai"

PROFILE_UNREADABLE = (
    "Файл настроек моделей или ключей WhoSaid не удалось прочитать при "
    "запуске (занят другой программой или повреждён). Чтобы не затереть "
    "сохранённые ключи, изменения сейчас не сохраняются. Закройте WhoSaid и "
    "запустите снова.")
OLLAMA_DEFAULT_URL = os.environ.get(
    "WHOSAID_OLLAMA_URL", "http://127.0.0.1:11434"
).rstrip("/")


def _appdata_dir() -> Path:
    raw = os.environ.get("APPDATA")
    if raw:
        return Path(raw) / "WhoSaid"
    return Path.home() / ".config" / "WhoSaid"


def default_settings_path() -> Path:
    raw = os.environ.get("WHOSAID_MODEL_SETTINGS_FILE", "").strip()
    return Path(raw) if raw else _appdata_dir() / "models.json"


def default_credentials_path() -> Path:
    raw = os.environ.get("WHOSAID_CREDENTIALS_FILE", "").strip()
    return Path(raw) if raw else _appdata_dir() / "credentials.json"


def legacy_zai_key_path() -> Path:
    raw = os.environ.get("WHOSAID_ZAI_KEY_FILE", "").strip()
    return Path(raw) if raw else _appdata_dir() / "zai_key.txt"


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    return _read_json_status(path, default)[0]


def _read_json_status(path: Path,
                      default: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Прочитать JSON; второй элемент — False, если файл есть, но не прочитан."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return copy.deepcopy(default), True
    except (OSError, ValueError):
        return copy.deepcopy(default), False
    if not isinstance(data, dict):
        return copy.deepcopy(default), False
    return data, True


# Переменные окружения, которые не являются API-ключом: токены входа по
# подписке, идентификаторы организаций, пути к файлам. Брать их как ключ
# нельзя — см. правила Anthropic о сторонних программах.
_NOT_API_KEY_ENV = re.compile(r"OAUTH|AUTH_TOKEN|IDENTITY_TOKEN|_ID$|_FILE$")


def _api_key_env_names(names: Iterable[Any]) -> list[str]:
    return [str(name).strip() for name in names or []
            if str(name).strip() and not _NOT_API_KEY_ENV.search(str(name).strip())]


def _write_json(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    try:
        if private:
            os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, path)


def _base_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def load_catalog() -> dict[str, Any]:
    """Прочитать встроенный каталог провайдеров."""
    return load_catalog_status()[0]


def load_catalog_status() -> tuple[dict[str, Any], bool]:
    """Каталог провайдеров и признак «прочитался» (False — сбой чтения)."""
    path = _base_dir() / "whosaid_provider_catalog.json"
    data, ok = _read_json_status(path, {"providers": {}})
    providers = data.get("providers", {})
    if not isinstance(providers, dict) or not providers:
        return {"providers": {}}, False
    return data, ok


CATALOG_UNREADABLE = (
    "Встроенный каталог провайдеров WhoSaid не прочитался при запуске. "
    "Без него не понять, куда отправлять запросы моделей каталога. "
    "Закройте WhoSaid и запустите снова.")


def _default_protocol(models: Iterable[dict[str, Any]]) -> str:
    apis = [(model.get("api") or "").strip() for model in models]
    for candidate in (
        "openai-completions", "openai-responses", "anthropic-messages",
        "google-generative-ai",
    ):
        if candidate in apis:
            return candidate
    return "openai-completions"


_OLLAMA_CLOUD_MARK = " — облако, текст уходит в интернет"


def ollama_is_cloud(model_id: str) -> bool:
    """Облачная модель Ollama (тег «cloud» или «…-cloud»)."""
    model_id = str(model_id or "")
    tag = model_id.rsplit(":", 1)[-1].lower() if ":" in model_id else ""
    return tag == "cloud" or tag.endswith("-cloud")


def _ollama_label(model_id: str, name: str = "") -> str:
    """Имя модели Ollama для списка; облачные помечаются явно.

    Облачные модели Ollama вызываются через тот же локальный адрес, но
    считаются на серверах Ollama — текст уходит в интернет. Пометка зависит
    от ID модели, а не от имени, которое ей дал пользователь.
    """
    label = str(name or "").strip() or str(model_id or "")
    if ollama_is_cloud(model_id) and _OLLAMA_CLOUD_MARK not in label:
        return label + _OLLAMA_CLOUD_MARK
    return label


def _ollama_models(base_url: str, timeout: float = 3.0) -> list[str]:
    url = (base_url or OLLAMA_DEFAULT_URL).rstrip("/") + "/api/tags"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return []
    names: list[str] = []
    for item in data.get("models", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("model") or ""
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


class ModelStore:
    """Провайдеры, модели, ключи и OAuth-сессии WhoSaid."""

    def __init__(self, *, settings_path: Path | str | None = None,
                 credentials_path: Path | str | None = None,
                 catalog: dict[str, Any] | None = None,
                 migrate_profile: bool = True) -> None:
        # migrate_profile=False — временное хранилище (самопроверка): оно не
        # трогает файлы профиля пользователя, в том числе старый zai_key.txt.
        self.migrate_profile = migrate_profile
        self.settings_path = Path(settings_path) if settings_path else default_settings_path()
        self.credentials_path = (Path(credentials_path)
                                 if credentials_path else default_credentials_path())
        if catalog is not None:
            self.catalog, self.catalog_ok = catalog, True
        else:
            self.catalog, self.catalog_ok = load_catalog_status()
        # Изменение адреса провайдера и снимок настроек для запроса не
        # пересекаются: запрос не увидит адрес, который ещё не сохранён.
        self._lock = threading.RLock()
        self._settings, settings_ok = _read_json_status(self.settings_path, {
            "version": 1, "providers": {}, "selected_models": {},
        })
        self._credentials, credentials_ok = _read_json_status(self.credentials_path, {
            "version": 1, "providers": {},
        })
        # Файл есть, но не прочитан (занят, повреждён): автоматический перенос
        # при запуске не должен записать пустое хранилище поверх ключей.
        self._profile_unreadable = not (settings_ok and credentials_ok)
        self._dirty_settings = False
        self._dirty_credentials = False
        self._ollama_cache: tuple[float, list[str]] | None = None
        self._seed_defaults()

    # ------------------------------------------------------------------
    # загрузка и сохранение
    # ------------------------------------------------------------------
    def _provider_map(self) -> dict[str, Any]:
        providers = self._settings.get("providers")
        if not isinstance(providers, dict):
            providers = {}
            self._settings["providers"] = providers
            self._dirty_settings = True
        return providers

    def _credential_map(self) -> dict[str, Any]:
        providers = self._credentials.get("providers")
        if not isinstance(providers, dict):
            providers = {}
            self._credentials["providers"] = providers
            self._dirty_credentials = True
        return providers

    def _seed_defaults(self) -> None:
        providers = self._provider_map()
        try:
            first_run = not self.settings_path.exists()
        except OSError:
            # Папка профиля недоступна (права, сбой диска): запуск не роняем,
            # профиль считаем непрочитанным — писать в него нельзя.
            first_run = False
            self._profile_unreadable = True
        if OLLAMA_PROVIDER not in providers:
            providers[OLLAMA_PROVIDER] = {
                "id": OLLAMA_PROVIDER,
                "catalog": False,
                "name": "Ollama (локально)",
                "base_url": OLLAMA_DEFAULT_URL,
                "protocol": "ollama",
                "api_key": False,
                "oauth": None,
                "oauth_label": "",
                "api_key_env": [],
                "models_mode": "list",
                "models": [],
            }
            self._dirty_settings = True
        if first_run and ZAI_PROVIDER not in providers and ZAI_PROVIDER in self._catalog_providers():
            self.add_catalog_provider(ZAI_PROVIDER, _save=False)
        # Старый файл ключа Z.AI переезжает в новое хранилище — один раз.
        # Отметка о переносе пишется в настройки вместе с ключом; без неё
        # «Забыть ключ» отменялся бы при каждом запуске повторным импортом.
        drop_legacy = False
        if (self.migrate_profile and not self._profile_unreadable
                and ZAI_PROVIDER in providers
                and not self._settings.get("legacy_zai_key_imported")):
            cred = self._credential_map().get(ZAI_PROVIDER)
            has_record = isinstance(cred, dict)
            has_key = has_record and bool(cred.get("api_key"))
            if has_record and not has_key:
                # Запись Z.AI есть, а ключа нет — ключ забыли ещё в 0.8.6.
                # Это решение пользователя: старый файл больше не читаем.
                self._settings["legacy_zai_key_imported"] = True
                self._dirty_settings = True
            else:
                try:
                    legacy = legacy_zai_key_path().read_text(encoding="utf-8").strip()
                except (OSError, UnicodeError):
                    legacy = ""
                if legacy:
                    if not has_key:
                        self.set_api_key(ZAI_PROVIDER, legacy, save=False)
                        # Удаляем только штатный файл профиля WhoSaid и только
                        # перенесённый ключ: путь из WHOSAID_ZAI_KEY_FILE —
                        # файл пользователя, его не трогаем.
                        drop_legacy = not os.environ.get(
                            "WHOSAID_ZAI_KEY_FILE", "").strip()
                    self._settings["legacy_zai_key_imported"] = True
                    self._dirty_settings = True
        self._retire_disallowed_logins()
        if self._profile_unreadable or not self.migrate_profile:
            # Профиль не прочитан — не пишем поверх него при запуске; во
            # временное хранилище самопроверки писать незачем.
            return
        if self._dirty_settings or self._dirty_credentials:
            self.save()     # при ошибке записи исключение — и файл не удаляется
        if drop_legacy:
            try:
                legacy_zai_key_path().unlink()
            except OSError:
                pass

    def _retire_disallowed_logins(self) -> None:
        """Убрать входы по подпискам, оставшиеся от версий до 0.8.7.

        Сам провайдер остаётся (у Anthropic и xAI работает API-ключ), а
        сохранённые токены подписки удаляются: пользоваться ими WhoSaid
        больше не будет.
        """
        credentials = self._credential_map()
        providers = self._provider_map()
        for provider_id, record in providers.items():
            if not isinstance(record, dict):
                continue
            flow = record.get("oauth")
            if flow and flow not in ALLOWED_OAUTH_FLOWS:
                record["oauth"] = None
                record["oauth_label"] = ""
                self._dirty_settings = True
            env_names = record.get("api_key_env")
            if isinstance(env_names, list):
                allowed = _api_key_env_names(env_names)
                if allowed != env_names:
                    record["api_key_env"] = allowed
                    self._dirty_settings = True
        # Токены смотрим по самим ключам, а не по провайдерам из настроек:
        # от удалённого провайдера в 0.8.6 могли остаться одни ключи.
        for provider_id, stored in credentials.items():
            if not isinstance(stored, dict) or "oauth" not in stored:
                continue
            record = providers.get(provider_id)
            flow = record.get("oauth") if isinstance(record, dict) else None
            if flow not in ALLOWED_OAUTH_FLOWS or retired_reason(provider_id):
                stored.pop("oauth", None)
                self._dirty_credentials = True

    def save(self) -> None:
        if self._profile_unreadable:
            # Файл настроек или ключей при запуске не прочитался (занят,
            # повреждён): в памяти — неполные данные, и любая запись затёрла
            # бы на диске сохранённые ключи. До перезапуска ничего не пишем.
            raise ModelError(PROFILE_UNREADABLE)
        # Ключи — первыми: отметка о переносе старого ключа в настройках не
        # должна попасть на диск раньше самого ключа.
        _write_json(self.credentials_path, self._credentials, private=True)
        _write_json(self.settings_path, self._settings, private=False)
        self._dirty_settings = False
        self._dirty_credentials = False

    @property
    def profile_unreadable(self) -> bool:
        """Файл настроек или ключей не прочитался при запуске."""
        return self._profile_unreadable

    def _require_writable(self) -> None:
        """Отказ ДО изменения данных в памяти, пока профиль не прочитан.

        Иначе неудавшееся изменение (например, повторное добавление
        провайдера, пропавшего из-за непрочитанного файла) оставалось бы
        действующим в памяти, и сохранённый ключ ушёл бы на другой адрес.
        """
        if self._profile_unreadable:
            raise ModelError(PROFILE_UNREADABLE)

    def _catalog_providers(self) -> dict[str, Any]:
        providers = self.catalog.get("providers", {})
        return providers if isinstance(providers, dict) else {}

    def catalog_entry(self, provider_id: str) -> dict[str, Any] | None:
        entry = self._catalog_providers().get(provider_id)
        return entry if isinstance(entry, dict) else None

    # ------------------------------------------------------------------
    # провайдеры
    # ------------------------------------------------------------------
    def providers(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for provider in self._provider_map().values():
            if isinstance(provider, dict):
                result.append(copy.deepcopy(provider))
        return result

    def provider_ids(self) -> list[str]:
        return list(self._provider_map().keys())

    def get_provider(self, provider_id: str) -> dict[str, Any] | None:
        provider = self._provider_map().get(provider_id)
        return copy.deepcopy(provider) if isinstance(provider, dict) else None

    def _provider_ref(self, provider_id: str) -> dict[str, Any]:
        provider = self._provider_map().get(provider_id)
        if not isinstance(provider, dict):
            raise ModelError(f"Провайдер «{provider_id}» не добавлен.")
        return provider

    def add_catalog_provider(self, provider_id: str, *, _save: bool = True) -> dict[str, Any]:
        if _save:
            self._require_writable()
        providers = self._provider_map()
        if provider_id in providers:
            return copy.deepcopy(providers[provider_id])
        if retired_reason(provider_id):
            raise ModelError(retired_reason(provider_id))
        entry = self.catalog_entry(provider_id)
        if entry is None:
            raise ModelError(f"Провайдер «{provider_id}» не найден в каталоге.")
        models = entry.get("models") or []
        record = {
            "id": provider_id,
            "catalog": True,
            "name": str(entry.get("name") or provider_id),
            "base_url": str(entry.get("base_url") or ""),
            "protocol": _default_protocol(models),
            "api_key": bool(entry.get("api_key", True)),
            "oauth": (entry.get("oauth")
                      if entry.get("oauth") in ALLOWED_OAUTH_FLOWS else None),
            "oauth_label": (str(entry.get("oauth_label") or "")
                            if entry.get("oauth") in ALLOWED_OAUTH_FLOWS
                            else ""),
            "api_key_env": list(entry.get("api_key_env") or []),
            "models_mode": "all",
            "models": [],
        }
        providers[provider_id] = record
        self._dirty_settings = True
        if _save:
            self.save()
        return copy.deepcopy(record)

    def add_custom_provider(self, provider_id: str, name: str, base_url: str,
                            protocol: str = "openai-completions",
                            *, api_key: bool = True,
                            save: bool = True) -> dict[str, Any]:
        if save:
            self._require_writable()
        ident = (provider_id or "").strip().lower()
        if not ident or not ident[0].isalpha() or any(
                not (ch.isalnum() or ch in "-_") for ch in ident):
            raise ModelError("ID провайдера: буквы, цифры, дефис; начинается с буквы.")
        if not base_url.strip():
            raise ModelError("Укажите адрес API (base URL).")
        if retired_reason(ident):
            raise ModelError(retired_reason(ident))
        if url_problem(base_url):
            raise ModelError(url_problem(base_url))
        if protocol not in PROTOCOLS:
            raise ModelError("Неизвестный протокол провайдера.")
        providers = self._provider_map()
        if ident in providers:
            raise ModelError(f"Провайдер «{ident}» уже есть.")
        record = {
            "id": ident,
            "catalog": False,
            "name": (name or ident).strip(),
            "base_url": base_url.strip().rstrip("/"),
            "protocol": protocol,
            "api_key": bool(api_key),
            "oauth": None,
            "oauth_label": "",
            "api_key_env": [],
            "models_mode": "list",
            "models": [],
        }
        providers[ident] = record
        self._dirty_settings = True
        if save:
            self.save()
        return copy.deepcopy(record)

    def remove_provider(self, provider_id: str) -> None:
        self._require_writable()
        if provider_id == OLLAMA_PROVIDER:
            raise ModelError("Ollama — встроенный локальный провайдер; его нельзя удалить.")
        providers = self._provider_map()
        if provider_id not in providers:
            return
        providers.pop(provider_id, None)
        self._credential_map().pop(provider_id, None)
        selected = self._settings.get("selected_models")
        if isinstance(selected, dict):
            selected.pop(provider_id, None)
        self._dirty_settings = True
        self._dirty_credentials = True
        self.save()

    def update_provider(self, provider_id: str, **fields: Any) -> None:
        self._require_writable()
        # Под замком: пока новый адрес не сохранён (или не откатан после
        # сбоя записи), resolve_runtime() не снимет его для запроса.
        with self._lock:
            self._update_provider_locked(provider_id, **fields)

    def _update_provider_locked(self, provider_id: str, **fields: Any) -> None:
        provider = self._provider_ref(provider_id)
        allowed = {"name", "base_url", "models_mode", "models", "protocol", "api_key"}
        if "base_url" in fields and url_problem(fields["base_url"]):
            raise ModelError(url_problem(fields["base_url"]))
        before = copy.deepcopy(provider)
        old_url = str(provider.get("base_url") or "").rstrip("/")
        for key, value in fields.items():
            if key in allowed:
                provider[key] = value
        new_url = str(provider.get("base_url") or "").rstrip("/")
        if "base_url" in fields and new_url != old_url:
            # Куда уходит запрос модели, решает _model_base_url() по адресу
            # провайдера; сохранённые у моделей копии здесь не переписываются
            # (иначе модель каталога со своим путём теряла бы его).
            if provider.get("protocol") == "ollama":
                self._ollama_cache = None
        self._dirty_settings = True
        try:
            self.save()
        except Exception:
            # Не сохранилось — новый адрес не должен молча стать рабочим.
            provider.clear()
            provider.update(before)
            self._ollama_cache = None
            raise

    def display_name(self, provider_id: str) -> str:
        provider = self.get_provider(provider_id)
        return str(provider.get("name") or provider_id) if provider else provider_id

    def _catalog_models(self, provider_id: str) -> list[dict[str, Any]]:
        entry = self.catalog_entry(provider_id)
        models = entry.get("models") if entry else None
        return copy.deepcopy(models) if isinstance(models, list) else []

    def effective_models(self, provider_id: str,
                         *, live_ollama: bool = True) -> list[dict[str, Any]]:
        provider = self.get_provider(provider_id)
        if provider is None:
            return []
        if provider.get("protocol") == "ollama":
            models = provider.get("models")
            if isinstance(models, list) and models:
                result = copy.deepcopy(models)
                for item in result:
                    if isinstance(item, dict):
                        item["name"] = _ollama_label(str(item.get("id") or ""),
                                                     str(item.get("name") or ""))
                return result
            if live_ollama:
                now = time.monotonic()
                if self._ollama_cache is not None and now - self._ollama_cache[0] < 10:
                    names = self._ollama_cache[1]
                elif url_problem(str(provider.get("base_url") or "")):
                    names = []      # снятый или негодный адрес не опрашиваем
                else:
                    names = _ollama_models(str(provider.get("base_url") or ""))
                    self._ollama_cache = (now, names)
                return [{
                    "id": name, "name": _ollama_label(name), "api": "ollama",
                    "base_url": str(provider.get("base_url") or ""),
                    "context_window": None, "max_tokens": None,
                } for name in names]
            return []
        if provider.get("catalog") and provider.get("models_mode") == "all":
            return self._catalog_models(provider_id)
        models = provider.get("models")
        if not isinstance(models, list):
            return []
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for model in models:
            if not isinstance(model, dict):
                continue
            ident = str(model.get("id") or "").strip()
            if not ident or ident in seen:
                continue
            seen.add(ident)
            item = copy.deepcopy(model)
            item["id"] = ident
            item.setdefault("name", ident)
            item.setdefault("api", provider.get("protocol") or "openai-completions")
            item.setdefault("base_url", provider.get("base_url") or "")
            result.append(item)
        return result

    def model_by_id(self, provider_id: str, model_id: str) -> dict[str, Any] | None:
        for model in self.effective_models(provider_id):
            if model.get("id") == model_id:
                return model
        return None

    def add_model(self, provider_id: str, model: dict[str, Any],
                  *, keep_all: bool = False) -> None:
        self._require_writable()
        provider = self._provider_ref(provider_id)
        ident = str(model.get("id") or "").strip()
        if not ident:
            raise ModelError("Укажите ID модели.")
        if provider.get("catalog") and not self.catalog_ok:
            # Без каталога не понять, своя это модель или модель каталога, и
            # запись получила бы чужой адрес навсегда.
            raise ModelError(CATALOG_UNREADABLE)
        item = copy.deepcopy(model)
        if provider.get("catalog"):
            for catalog_model in self._catalog_models(provider_id):
                if str(catalog_model.get("id") or "") != ident:
                    continue
                merged = copy.deepcopy(catalog_model)
                for key, value in item.items():
                    if value not in (None, ""):
                        merged[key] = value
                item = merged
                break
        item["id"] = ident
        item.setdefault("name", ident)
        item.setdefault("api", provider.get("protocol") or "openai-completions")
        if not provider.get("catalog"):
            # У провайдера каталога модель без своего адреса идёт за адресом
            # провайдера (_model_base_url); копия адреса не нужна и устарела
            # бы при его смене.
            item.setdefault("base_url", provider.get("base_url") or "")
        if provider.get("catalog") and provider.get("models_mode") == "all":
            if keep_all:
                provider["models"] = self._catalog_models(provider_id)
                provider["models_mode"] = "list"
            else:
                provider["models"] = [item]
                provider["models_mode"] = "list"
                self._dirty_settings = True
                self.save()
                return
        models = provider.get("models")
        if not isinstance(models, list):
            models = []
            provider["models"] = models
        if not any(str(existing.get("id") or "") == ident
                   for existing in models if isinstance(existing, dict)):
            models.append(item)
        self._dirty_settings = True
        self.save()

    def remove_model(self, provider_id: str, model_id: str) -> None:
        self._require_writable()
        provider = self._provider_ref(provider_id)
        if provider.get("catalog") and provider.get("models_mode") == "all":
            models = [model for model in self._catalog_models(provider_id)
                      if model.get("id") != model_id]
            provider["models"] = models
            provider["models_mode"] = "list"
        else:
            models = provider.get("models")
            provider["models"] = [
                model for model in (models if isinstance(models, list) else [])
                if isinstance(model, dict) and model.get("id") != model_id
            ]
        selected = self._settings.get("selected_models")
        if isinstance(selected, dict) and selected.get(provider_id) == model_id:
            selected.pop(provider_id, None)
        self._dirty_settings = True
        self.save()

    def reset_models_to_catalog(self, provider_id: str) -> None:
        self._require_writable()
        provider = self._provider_ref(provider_id)
        if not provider.get("catalog") or self.catalog_entry(provider_id) is None:
            raise ModelError("У этого провайдера нет каталога моделей.")
        provider["models_mode"] = "all"
        provider["models"] = []
        self._dirty_settings = True
        self.save()

    def set_ollama_models(self, provider_id: str, names: Iterable[str]) -> None:
        self._require_writable()
        provider = self._provider_ref(provider_id)
        if provider.get("protocol") != "ollama":
            raise ModelError("Это не локальный провайдер Ollama.")
        models = [{
            "id": name, "name": name, "api": "ollama",
            "base_url": str(provider.get("base_url") or ""),
            "context_window": None, "max_tokens": None,
        } for name in dict.fromkeys(str(n) for n in names if str(n).strip())]
        provider["models"] = models
        provider["models_mode"] = "list"
        self._dirty_settings = True
        self.save()

    def refresh_ollama(self, provider_id: str = OLLAMA_PROVIDER) -> list[str]:
        provider = self._provider_ref(provider_id)
        if provider.get("protocol") != "ollama":
            raise ModelError("Это не локальный провайдер Ollama.")
        if url_problem(str(provider.get("base_url") or "")):
            raise ModelError(url_problem(str(provider.get("base_url") or "")))
        names = _ollama_models(str(provider.get("base_url") or ""))
        self._ollama_cache = (time.monotonic(), names)
        if names:
            self.set_ollama_models(provider_id, names)
        return names

    # ------------------------------------------------------------------
    # выбор модели
    # ------------------------------------------------------------------
    def selected_model(self, provider_id: str) -> str:
        selected = self._settings.get("selected_models")
        if isinstance(selected, dict):
            value = selected.get(provider_id)
            if isinstance(value, str):
                return value
        return ""

    def set_selected_model(self, provider_id: str, model_id: str) -> None:
        selected = self._settings.get("selected_models")
        if not isinstance(selected, dict):
            selected = {}
            self._settings["selected_models"] = selected
        if selected.get(provider_id) != model_id:
            selected[provider_id] = model_id
            self._dirty_settings = True
            try:
                self.save()
            except ModelError:
                # Выбор модели не стоит потери ключей: при нечитаемом профиле
                # он живёт только до закрытия программы.
                if not self._profile_unreadable:
                    raise

    # ------------------------------------------------------------------
    # ключи и OAuth
    # ------------------------------------------------------------------
    def _credential_ref(self, provider_id: str) -> dict[str, Any]:
        credentials = self._credential_map()
        record = credentials.get(provider_id)
        if not isinstance(record, dict):
            record = {}
            credentials[provider_id] = record
        return record

    def set_api_key(self, provider_id: str, key: str, *, save: bool = True) -> None:
        if save:
            self._require_writable()
        text = (key or "").strip()
        if not text:
            raise ModelError("Ключ пустой.")
        record = self._credential_ref(provider_id)
        record["api_key"] = text
        self._dirty_credentials = True
        if save:
            self.save()

    def forget_api_key(self, provider_id: str) -> None:
        self._require_writable()
        record = self._credential_map().get(provider_id)
        if provider_id == ZAI_PROVIDER:
            # «Забыть» — решение пользователя: старый zai_key.txt больше не
            # импортируется, даже если сейчас он недоступен.
            if not self._settings.get("legacy_zai_key_imported"):
                self._settings["legacy_zai_key_imported"] = True
                self._dirty_settings = True
        if isinstance(record, dict) and "api_key" in record:
            record.pop("api_key", None)
            self._dirty_credentials = True
        if self._dirty_settings or self._dirty_credentials:
            self.save()

    def set_oauth(self, provider_id: str, credential: dict[str, Any]) -> None:
        self._require_writable()
        record = self._credential_ref(provider_id)
        record["oauth"] = copy.deepcopy(credential)
        self._dirty_credentials = True
        self.save()

    def logout_oauth(self, provider_id: str) -> None:
        self._require_writable()
        record = self._credential_map().get(provider_id)
        if isinstance(record, dict) and "oauth" in record:
            record.pop("oauth", None)
            self._dirty_credentials = True
            self.save()

    def oauth_credential(self, provider_id: str) -> dict[str, Any] | None:
        record = self._credential_map().get(provider_id)
        oauth = record.get("oauth") if isinstance(record, dict) else None
        return copy.deepcopy(oauth) if isinstance(oauth, dict) else None

    def api_key(self, provider_id: str) -> tuple[str, str]:
        """Вернуть ключ и источник: 'stored', имя переменной или ''."""
        provider = self.get_provider(provider_id) or {}
        record = self._credential_map().get(provider_id)
        if isinstance(record, dict):
            stored = record.get("api_key")
            if isinstance(stored, str) and stored.strip():
                return stored.strip(), "stored"
        env_name, env_value = self._env_api_key(provider)
        if env_value:
            return env_value, env_name
        return "", ""

    def _env_api_key(self, provider: dict[str, Any]) -> tuple[str, str]:
        names = _api_key_env_names(provider.get("api_key_env") or [])
        preferred = [name for name in names if name.endswith("_API_KEY")]
        ordered = preferred + [name for name in names if name not in preferred]
        for name in ordered:
            value = os.environ.get(name, "").strip()
            if value:
                return name, value
        return "", ""

    def _oauth_expired(self, credential: dict[str, Any]) -> bool:
        try:
            expires = float(credential.get("expires") or 0)
        except Exception:  # noqa: BLE001
            expires = 0.0
        return bool(expires) and expires <= time.time()

    def provider_ready(self, provider_id: str) -> bool:
        provider = self.get_provider(provider_id)
        if provider is None or retired_reason(provider_id):
            return False
        if provider.get("protocol") == "ollama":
            return True
        if self.oauth_credential(provider_id):
            return True
        if provider.get("api_key"):
            key, _source = self.api_key(provider_id)
            return bool(key)
        return False

    def available_provider_ids(self) -> list[str]:
        return [provider_id for provider_id in self.provider_ids()
                if self.provider_ready(provider_id)]

    def credential_status(self, provider_id: str) -> dict[str, Any]:
        provider = self.get_provider(provider_id) or {}
        oauth = self.oauth_credential(provider_id) or {}
        api_key, source = self.api_key(provider_id)
        expires = 0.0
        try:
            expires = float(oauth.get("expires") or 0)
        except Exception:  # noqa: BLE001
            pass
        return {
            "api_key": bool(api_key),
            "api_key_source": source,
            "oauth": bool(oauth),
            "oauth_expired": self._oauth_expired(oauth) if oauth else False,
            "oauth_expires": expires,
            "oauth_flow": provider.get("oauth") or "",
        }

    def _model_base_url(self, provider_id: str, provider: dict[str, Any],
                        model: dict[str, Any]) -> str:
        """Куда на самом деле уйдёт запрос модели.

        Адрес в настройке провайдера — главный: иначе текст и ключ уходят на
        прежний сервер, хотя пользователь задал новый.
        - Свой провайдер: в окне нет адреса отдельной модели, у моделей лишь
          копии адреса провайдера (в 0.8.6 они не обновлялись) — берём адрес
          провайдера.
        - Модель, добавленная вручную по ID (её нет в каталоге), — тоже адрес
          провайдера: окно не даёт задать модели свой адрес, сохранённый у неё
          адрес — копия прежнего адреса провайдера.
        - Модель каталога на хосте провайдера по умолчанию (в том числе со
          своим путём для другого протокола, как у OpenRouter «/api» при
          «/api/v1») переезжает на хост из настройки; путь модели сохраняется,
          а приставка пути, которую пользователь добавил перед путём по
          умолчанию («/tenant/api/v1»), переносится и к нему. Модель каталога
          на другом хосте — свой адрес, не трогаем.
        """
        provider_url = str(provider.get("base_url") or "").rstrip("/")
        model_url = str(model.get("base_url") or "").rstrip("/")
        if not provider.get("catalog"):
            return provider_url or model_url
        if not model_url:
            return provider_url
        catalog_ids = {str(item.get("id") or "")
                       for item in self._catalog_models(provider_id)}
        if str(model.get("id") or "") not in catalog_ids:
            return provider_url or model_url
        entry = self.catalog_entry(provider_id) or {}
        default_url = str(entry.get("base_url") or "").rstrip("/")
        if not provider_url or not default_url or provider_url == default_url:
            return model_url
        if model_url == default_url:
            return provider_url
        try:
            default = urllib.parse.urlsplit(default_url)
            current = urllib.parse.urlsplit(provider_url)
            target = urllib.parse.urlsplit(model_url)
        except ValueError:
            # Неразборчивый адрес: дальше его отклонит url_problem().
            return provider_url
        if (target.scheme, target.netloc.lower()) == (
                default.scheme, default.netloc.lower()):
            default_path = default.path.rstrip("/")
            current_path = current.path.rstrip("/")
            if default_path and not current_path.endswith(default_path):
                # Адрес провайдера не продолжает путь по умолчанию
                # («…/tenant/v1» при «/api/v1»): куда в нём отправить модель
                # со своим путём («/api»), однозначно не вывести. Отказ лучше,
                # чем ключ и текст по чужому пути шлюза.
                raise ModelError(
                    f"Модель «{model.get('id')}» работает через свой путь "
                    f"({target.path or '/'}), а адрес провайдера "
                    f"«{provider_url}» не оканчивается путём по умолчанию "
                    f"«{default.path}». Укажите адрес вида "
                    f"«https://сервер/приставка{default.path}» или выберите "
                    "другую модель.")
            prefix = current_path[:len(current_path) - len(default_path)]
            return urllib.parse.urlunsplit(
                (current.scheme, current.netloc, prefix + target.path,
                 target.query, ""))
        return model_url

    def resolve_runtime(self, provider_id: str, model_id: str) -> dict[str, Any]:
        # Снимок сохранённых настроек провайдера в начале: правка адреса в
        # окне настроек во время поиска модели (опрос Ollama может идти
        # секунды) не попадёт в этот запрос, пока не сохранена.
        with self._lock:
            provider = copy.deepcopy(self._provider_ref(provider_id))
        if retired_reason(provider_id):
            raise ModelError(retired_reason(provider_id))
        if provider.get("catalog") and not self.catalog_ok:
            raise ModelError(CATALOG_UNREADABLE)
        model = self.model_by_id(provider_id, model_id)
        if model is None:
            raise ModelError(
                f"Модель «{model_id}» не найдена у провайдера "
                f"«{provider.get('name') or provider_id}».")
        api = str(model.get("api") or provider.get("protocol") or "")
        base_url = self._model_base_url(provider_id, provider, model)
        if url_problem(base_url):
            raise ModelError(url_problem(base_url))
        api_key = ""
        oauth_used = False
        account_id = ""
        if api != "ollama":
            stored_oauth = self.oauth_credential(provider_id)
            if stored_oauth and provider.get("oauth") in ALLOWED_OAUTH_FLOWS:
                try:
                    if self._oauth_expired(stored_oauth):
                        stored_oauth = refresh_credential(
                            str(provider.get("oauth")), stored_oauth)
                        self.set_oauth(provider_id, stored_oauth)
                    api_key = str(stored_oauth.get("access") or "")
                    oauth_used = bool(api_key)
                except OAuthError as exc:
                    # Если есть обычный ключ — дадим ему шанс; иначе ошибка.
                    if not (provider.get("api_key") and self.api_key(provider_id)[0]):
                        raise ModelError(str(exc)) from exc
                    api_key = ""
                except Exception as exc:  # noqa: BLE001
                    raise ModelError(f"Не удалось обновить вход: {exc}") from exc
            if not api_key:
                if provider.get("api_key"):
                    api_key, _source = self.api_key(provider_id)
                    if not api_key:
                        raise ModelError(
                            f"Для «{provider.get('name') or provider_id}» не задан "
                            "API-ключ. Откройте «Добавить модель» вверху.")
                elif not oauth_used:
                    raise ModelError(
                        f"Для «{provider.get('name') or provider_id}» нужен "
                        "API-ключ или вход OpenRouter.")
        return {
            "provider_id": provider_id,
            "provider_name": str(provider.get("name") or provider_id),
            "model_id": str(model.get("id") or model_id),
            "model_name": str(model.get("name") or model.get("id") or model_id),
            "api": api,
            "base_url": base_url,
            "api_key": api_key,
            "oauth": oauth_used,
            "account_id": account_id,
            "max_tokens": model.get("max_tokens"),
            "context_window": model.get("context_window"),
        }
