# -*- coding: utf-8 -*-
"""Окно «Настройка модели»: провайдеры, ключи, вход OpenRouter и модели.

Ключи, вход OpenRouter, адреса API и список моделей перенесены сюда. На панели
Текстового редактора остаются только три выпадающих списка: провайдер,
модель и режим обработки.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

import whosaid_models as models
from whosaid_login_dialog import OAuthDialog
from ui_theme import *
from ui_widgets import wrap_message


class _BaseDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, title: str, geometry: str) -> None:
        super().__init__(parent)
        self.title(title)
        self.configure(bg=BG_TOP)
        self.geometry(geometry)
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)

    def close(self) -> None:
        try:
            self.destroy()
        except tk.TclError:
            pass

    def button(self, parent: tk.Misc, text: str, command,
               *, accent: bool = False) -> tk.Button:
        return tk.Button(
            parent, text=text, command=command, relief="flat", bd=0,
            bg=ACCENT if accent else PANEL2, fg="#16181c" if accent else TEXT,
            activebackground=ACCENT_HOVER if accent else BORDER,
            activeforeground="#16181c" if accent else TEXT,
            font=("Segoe UI", 9, "bold" if accent else "normal"),
            padx=14, pady=6, cursor="hand2", highlightthickness=0,
        )

    def entry(self, parent: tk.Misc, variable: tk.StringVar,
              *, show: str | None = None) -> tk.Entry:
        return tk.Entry(
            parent, textvariable=variable, show=show or "", bg=PANEL2,
            fg=TEXT, insertbackground=TEXT, relief="flat", bd=0,
            font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT,
        )


class _AddProviderDialog(_BaseDialog):
    def __init__(self, parent: tk.Misc, store: models.ModelStore,
                 on_added) -> None:
        super().__init__(parent, "Добавить провайдера — WhoSaid", "760x540")
        self.store = store
        self.on_added = on_added
        self.mode = tk.StringVar(value="catalog")
        self.var_catalog = tk.StringVar()
        self.var_id = tk.StringVar()
        self.var_name = tk.StringVar()
        self.var_base = tk.StringVar()
        self.var_protocol = tk.StringVar(
            value=models.PROTOCOL_LABELS["openai-completions"])
        self.var_api_key = tk.BooleanVar(value=True)
        self._catalog_ids: dict[str, str] = {}
        self._protocols: dict[str, str] = {}
        self._build()

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG_TOP)
        header.pack(fill="x", padx=18, pady=(16, 8))
        tk.Label(header, text="Добавить провайдера", bg=BG_TOP, fg=TEXT,
                 font=("Segoe UI", 15, "bold")).pack(anchor="w")
        tk.Label(header, text="Из каталога или свой адрес API.",
                 bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(
                     anchor="w", pady=(2, 0))

        body = tk.Frame(self, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 16))

        mode_row = tk.Frame(body, bg=PANEL)
        mode_row.pack(fill="x", padx=14, pady=(12, 8))
        for value, label in (
            ("catalog", "Из каталога"),
            ("custom", "Свой провайдер"),
        ):
            tk.Radiobutton(
                mode_row, text=label, value=value, variable=self.mode,
                command=self._toggle_mode, bg=PANEL, fg=TEXT,
                selectcolor=PANEL2, activebackground=PANEL,
                activeforeground=TEXT, highlightthickness=0, bd=0,
                font=("Segoe UI", 9)).pack(side="left", padx=(0, 18))

        self.catalog_frame = tk.Frame(body, bg=PANEL)
        tk.Label(self.catalog_frame, text="Провайдер из каталога",
                 bg=PANEL, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(
                     anchor="w", pady=(0, 8))
        catalog = self.store.catalog.get("providers", {})
        existing = set(self.store.provider_ids())
        labels: list[str] = []
        for ident, entry in catalog.items():
            if (ident in existing or not isinstance(entry, dict)
                    or models.retired_reason(ident)):
                # Провайдеров, чьи условия запрещают такое использование,
                # в списке нет (models.RETIRED_PROVIDERS).
                continue
            label = f"{entry.get('name') or ident} ({ident})"
            if ident == "xai":
                label = "xAI — Grok (xai)"
            self._catalog_ids[label] = ident
            labels.append(label)
        labels.sort(key=lambda text: text.lower())
        self.combo_catalog = ttk.Combobox(
            self.catalog_frame, textvariable=self.var_catalog, values=labels,
            state="readonly", font=("Segoe UI", 9),
            style="WhoSaid.TCombobox")
        self.combo_catalog.pack(fill="x", pady=(0, 8))
        if labels:
            self.var_catalog.set(labels[0])
        tk.Label(
            self.catalog_frame,
            text="Base URL, протокол и стартовый список моделей берутся из "
                 "каталога. API-ключ (или вход OpenRouter) задаётся после "
                 "добавления.",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8), justify="left",
            wraplength=660).pack(anchor="w", pady=(0, 10))
        self._catalog_add = self.button(
            self.catalog_frame, "Добавить", self._add_catalog, accent=True)
        self._catalog_add.pack(anchor="w")
        self.catalog_frame.pack(fill="x", padx=14)

        self.custom_frame = tk.Frame(body, bg=PANEL)
        tk.Label(self.custom_frame, text="Свой провайдер",
                 bg=PANEL, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(
                     anchor="w", pady=(0, 8))
        fields = (
            ("ID (латиницей, без пробелов)", self.var_id),
            ("Название", self.var_name),
            ("Адрес API (base URL)", self.var_base),
        )
        for label, variable in fields:
            tk.Label(self.custom_frame, text=label, bg=PANEL, fg=MUTED,
                     font=("Segoe UI", 8)).pack(anchor="w")
            self.entry(self.custom_frame, variable).pack(
                fill="x", pady=(2, 8))

        tk.Label(self.custom_frame, text="Протокол", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w")
        custom_protocols = (
            "openai-completions", "openai-responses", "anthropic-messages",
            "google-generative-ai", "ollama",
        )
        for protocol in custom_protocols:
            self._protocols[models.PROTOCOL_LABELS[protocol]] = protocol
        self.combo_protocol = ttk.Combobox(
            self.custom_frame, textvariable=self.var_protocol,
            values=list(self._protocols), state="readonly",
            font=("Segoe UI", 9), style="WhoSaid.TCombobox")
        self.combo_protocol.pack(fill="x", pady=(2, 8))
        self.combo_protocol.bind("<<ComboboxSelected>>",
                                 lambda _e: self._toggle_api_key())
        self.chk_api = tk.Checkbutton(
            self.custom_frame, text="Нужен API-ключ",
            variable=self.var_api_key, bg=PANEL, fg=TEXT,
            selectcolor=PANEL2, activebackground=PANEL,
            activeforeground=TEXT, highlightthickness=0, bd=0,
            font=("Segoe UI", 9))
        self.chk_api.pack(anchor="w", pady=(0, 10))
        self._custom_add = self.button(
            self.custom_frame, "Добавить", self._add_custom, accent=True)
        self._custom_add.pack(anchor="w")

        bottom = tk.Frame(body, bg=PANEL)
        bottom.pack(fill="x", side="bottom", padx=14, pady=(6, 12))
        self.button(bottom, "Отмена", self.close).pack(side="right")
        self._toggle_mode()

    def _toggle_mode(self) -> None:
        if self.mode.get() == "catalog":
            self.custom_frame.pack_forget()
            self.catalog_frame.pack(fill="x", padx=14)
        else:
            self.catalog_frame.pack_forget()
            self.custom_frame.pack(fill="x", padx=14)

    def _toggle_api_key(self) -> None:
        protocol = self._protocols.get(self.var_protocol.get(), "")
        if protocol == "ollama":
            self.var_api_key.set(False)
            self.chk_api.configure(state="disabled")
        else:
            self.chk_api.configure(state="normal")

    def _add_catalog(self) -> None:
        ident = self._catalog_ids.get(self.var_catalog.get(), "")
        if not ident:
            messagebox.showinfo("WhoSaid", "Выберите провайдера.", parent=self)
            return
        try:
            provider = self.store.add_catalog_provider(ident)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self.on_added(str(provider["id"]))
        self.close()

    def _add_custom(self) -> None:
        try:
            provider = self.store.add_custom_provider(
                self.var_id.get(), self.var_name.get(), self.var_base.get(),
                self._protocols.get(self.var_protocol.get(),
                                    "openai-completions"),
                api_key=bool(self.var_api_key.get()))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self.on_added(str(provider["id"]))
        self.close()


class _AddModelDialog(_BaseDialog):
    def __init__(self, parent: tk.Misc, store: models.ModelStore,
                 provider_id: str, on_added) -> None:
        provider = store.get_provider(provider_id) or {}
        name = str(provider.get("name") or provider_id)
        super().__init__(parent, f"Добавить модель — {name}", "560x360")
        self.store = store
        self.provider_id = provider_id
        self.on_added = on_added
        self.mode_all = bool(
            provider.get("catalog") and provider.get("models_mode") == "all")
        self.var_id = tk.StringVar()
        self.var_name = tk.StringVar()
        self.var_keep_all = tk.BooleanVar(value=False)
        self._build(name)

    def _build(self, provider_name: str) -> None:
        header = tk.Frame(self, bg=BG_TOP)
        header.pack(fill="x", padx=18, pady=(16, 8))
        tk.Label(header, text=f"Добавить модель — {provider_name}",
                 bg=BG_TOP, fg=TEXT, font=("Segoe UI", 15, "bold")).pack(anchor="w")
        tk.Label(header, text="ID можно взять из списка моделей провайдера или "
                              "ввести вручную.",
                 bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(
                     anchor="w", pady=(2, 0))
        body = tk.Frame(self, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 16))
        for label, variable in (("ID модели", self.var_id),
                                ("Название (необязательно)", self.var_name)):
            tk.Label(body, text=label, bg=PANEL, fg=MUTED,
                     font=("Segoe UI", 8)).pack(anchor="w", padx=14, pady=(10, 2))
            self.entry(body, variable).pack(fill="x", padx=14)
        if self.mode_all:
            tk.Label(
                body,
                text="Сейчас используются все модели каталога. Если оставить "
                     "галочку, новая модель добавится к ним; иначе останется "
                     "только она.",
                bg=PANEL, fg=MUTED, font=("Segoe UI", 8), justify="left",
                wraplength=450).pack(anchor="w", padx=14, pady=(12, 2))
            tk.Checkbutton(
                body, text="Оставить все модели каталога",
                variable=self.var_keep_all, bg=PANEL, fg=TEXT,
                selectcolor=PANEL2, activebackground=PANEL,
                activeforeground=TEXT, highlightthickness=0, bd=0,
                font=("Segoe UI", 9)).pack(anchor="w", padx=14)
        bottom = tk.Frame(body, bg=PANEL)
        bottom.pack(fill="x", side="bottom", padx=14, pady=12)
        self.button(bottom, "Добавить", self._add, accent=True).pack(side="right")
        self.button(bottom, "Отмена", self.close).pack(
            side="right", padx=(0, 8))
        self.bind("<Return>", lambda _e: self._add())

    def _add(self) -> None:
        ident = self.var_id.get().strip()
        if not ident:
            messagebox.showinfo("WhoSaid", "Введите ID модели.", parent=self)
            return
        try:
            self.store.add_model(
                self.provider_id,
                {"id": ident, "name": self.var_name.get().strip()},
                keep_all=bool(self.var_keep_all.get()))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self.on_added()
        self.close()


class ModelSettingsWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, store: models.ModelStore,
                 *, on_change=None, on_close=None) -> None:
        super().__init__(parent)
        self.store = store
        self.on_change = on_change
        self.on_close = on_close
        self._closed = False
        self._selected_id = ""
        self._provider_ids: list[str] = []
        self._model_rows: list[dict] = []
        self.title("Настройка модели — WhoSaid")
        self.configure(bg=BG_TOP)
        self.geometry("1120x820")
        self.minsize(980, 700)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.refresh_providers()

    def _button(self, parent: tk.Misc, text: str, command,
                *, accent: bool = False) -> tk.Button:
        return tk.Button(
            parent, text=text, command=command, relief="flat", bd=0,
            bg=ACCENT if accent else PANEL2, fg="#16181c" if accent else TEXT,
            activebackground=ACCENT_HOVER if accent else BORDER,
            activeforeground="#16181c" if accent else TEXT,
            font=("Segoe UI", 9, "bold" if accent else "normal"),
            padx=12, pady=6, cursor="hand2", highlightthickness=0)

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG_TOP)
        header.pack(fill="x", padx=18, pady=(16, 8))
        tk.Label(header, text="Настройка модели", bg=BG_TOP, fg=TEXT,
                 font=("Segoe UI", 18, "bold")).pack(anchor="w")
        tk.Label(header, text="Провайдеры, API-ключи и модели. "
                              "На панели Текстового редактора ничего из этого "
                              "не показывается.",
                 bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(
                     anchor="w", pady=(2, 0))
        self._button(header, "Закрыть", self.close).pack(
            side="right", anchor="n", pady=(8, 0))

        body = tk.Frame(self, bg=BG_BOTTOM)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 16))
        body.columnconfigure(0, weight=0, minsize=300)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        tk.Label(left, text="Провайдеры", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(
                     anchor="w", padx=12, pady=(12, 8))
        list_frame = tk.Frame(left, bg=PANEL)
        list_frame.pack(fill="both", expand=True, padx=12)
        self.provider_list = tk.Listbox(
            list_frame, bg=PANEL2, fg=TEXT, selectbackground=ACCENT,
            selectforeground="#ffffff", activestyle="none", bd=0,
            highlightthickness=0, font=("Segoe UI", 9),
            exportselection=False)
        scroll = ttk.Scrollbar(list_frame, orient="vertical",
                               command=self.provider_list.yview)
        self.provider_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.provider_list.pack(side="left", fill="both", expand=True)
        self.provider_list.bind("<<ListboxSelect>>", self._on_provider_select)
        self._button(left, "+ Добавить провайдера",
                     self._add_provider).pack(
                         fill="x", padx=12, pady=(8, 12))

        right = tk.Frame(body, bg=PANEL, highlightbackground=BORDER,
                         highlightthickness=1)
        right.grid(row=0, column=1, sticky="nsew")
        self.editor = tk.Frame(right, bg=PANEL)
        self.editor.pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # провайдеры
    # ------------------------------------------------------------------
    def refresh_providers(self, select_id: str | None = None) -> None:
        rows = self.store.providers()
        self._provider_ids = [str(row.get("id") or "") for row in rows]
        self.provider_list.delete(0, "end")
        for row in rows:
            label = str(row.get("name") or row.get("id") or "")
            self.provider_list.insert("end", label)
        if select_id in self._provider_ids:
            target = select_id
        elif self._selected_id in self._provider_ids:
            target = self._selected_id
        else:
            target = self._provider_ids[0] if self._provider_ids else ""
        if target:
            index = self._provider_ids.index(target)
            self.provider_list.selection_set(index)
            self.provider_list.see(index)
            self._open_provider(target)
        else:
            self._selected_id = ""
            self._clear_editor()

    def _on_provider_select(self, _event=None) -> None:
        selected = self.provider_list.curselection()
        if not selected:
            return
        index = int(selected[0])
        if 0 <= index < len(self._provider_ids):
            self._open_provider(self._provider_ids[index])

    def _clear_editor(self) -> None:
        for child in self.editor.winfo_children():
            child.destroy()

    def _open_provider(self, provider_id: str) -> None:
        self._selected_id = provider_id
        self._clear_editor()
        provider = self.store.get_provider(provider_id)
        if provider is None:
            return
        self._editor_provider(provider)

    def _editor_provider(self, provider: dict) -> None:
        provider_id = str(provider.get("id") or "")
        name = str(provider.get("name") or provider_id)
        header = tk.Frame(self.editor, bg=PANEL)
        header.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(header, text=name, bg=PANEL, fg=TEXT,
                 font=("Segoe UI", 15, "bold")).pack(side="left")
        tk.Label(header, text=f"  {provider_id}", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="left", pady=(6, 0))
        ready = self.store.provider_ready(provider_id)
        tk.Label(header, text="готов" if ready else "нужен ключ/вход",
                 bg=PANEL, fg=GREEN if ready else ORANGE,
                 font=("Segoe UI", 8)).pack(side="right")

        base_row = tk.Frame(self.editor, bg=PANEL)
        base_row.pack(fill="x", padx=14, pady=(2, 8))
        tk.Label(base_row, text="Адрес API (base URL)", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w")
        row = tk.Frame(base_row, bg=PANEL)
        row.pack(fill="x", pady=(2, 0))
        self.var_base = tk.StringVar(value=str(provider.get("base_url") or ""))
        self.entry_base = tk.Entry(
            row, textvariable=self.var_base, bg=PANEL2, fg=TEXT,
            insertbackground=TEXT, relief="flat", bd=0,
            font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT)
        self.entry_base.pack(side="left", fill="x", expand=True)
        self.entry_base.bind("<Return>", lambda _e: self._save_base())
        self._button(row, "Сохранить", self._save_base).pack(
            side="left", padx=(8, 0))

        auth = tk.Frame(self.editor, bg=PANEL)
        auth.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(auth, text="Доступ", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 4))
        status = self.store.credential_status(provider_id)
        retired = models.retired_reason(provider_id)
        if retired:
            tk.Label(
                auth, text="Этот провайдер больше не работает в WhoSaid. "
                           + retired + " Запись можно удалить.",
                bg=PANEL, fg="#ff8a80", font=("Segoe UI", 8), justify="left",
                wraplength=700).pack(anchor="w", pady=(0, 4))
        elif provider.get("api_key"):
            self._api_key_ui(auth, provider, status)
        if provider.get("oauth") in models.ALLOWED_OAUTH_FLOWS and not retired:
            self._oauth_ui(auth, provider, status)
        if provider_id == "openai":
            tk.Label(
                auth,
                text="Подписка ChatGPT Plus/Pro здесь не подходит: OpenAI "
                     "разрешает сторонним программам только API-ключ "
                     "(platform.openai.com), оплата — отдельно от подписки.",
                bg=PANEL, fg=MUTED, font=("Segoe UI", 8), justify="left",
                wraplength=700).pack(anchor="w", pady=(4, 0))
        if (not retired and not provider.get("api_key")
                and provider.get("oauth") not in models.ALLOWED_OAUTH_FLOWS):
            tk.Label(auth, text="Ключ не нужен — локальный сервер.",
                     bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")

        self._models_ui(provider)

        bottom = tk.Frame(self.editor, bg=PANEL)
        bottom.pack(fill="x", side="bottom", padx=14, pady=(6, 12))
        self._delete_button = self._button(
            bottom, "Удалить провайдера", self._delete_provider)
        if provider_id == models.OLLAMA_PROVIDER:
            self._delete_button.configure(state="disabled")
        self._delete_button.pack(side="right")

    def _api_key_ui(self, parent: tk.Frame, provider: dict,
                    status: dict) -> None:
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=(0, 4))
        if status.get("api_key"):
            if status.get("api_key_source") == "stored":
                text = "API-ключ сохранён в профиле пользователя."
            else:
                text = f"API-ключ берётся из переменной {status.get('api_key_source')}."
        else:
            text = "API-ключ не задан."
        tk.Label(row, text=text, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w")
        entry_row = tk.Frame(parent, bg=PANEL)
        entry_row.pack(fill="x", pady=(2, 4))
        self.var_api_key = tk.StringVar()
        entry = tk.Entry(
            entry_row, textvariable=self.var_api_key, show="•", bg=PANEL2,
            fg=TEXT, insertbackground=TEXT, relief="flat", bd=0,
            font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda _e: self._save_api_key())
        self._button(entry_row, "Сохранить ключ", self._save_api_key).pack(
            side="left", padx=(8, 0))
        self._button(entry_row, "Забыть ключ", self._forget_api_key).pack(
            side="left", padx=(6, 0))

    def _oauth_ui(self, parent: tk.Frame, provider: dict,
                  status: dict) -> None:
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=(4, 4))
        label = str(provider.get("oauth_label") or "вход OpenRouter")
        if status.get("oauth"):
            text = "Вход выполнен, ключ OpenRouter получен."
            if status.get("oauth_expired"):
                text = "Срок входа истёк — будет обновлён при первом запросе."
        else:
            text = "Вход не выполнен."
        tk.Label(row, text=text, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="left")
        if status.get("oauth"):
            self._button(row, "Выйти", self._logout_oauth).pack(side="right")
        else:
            self._button(row, f"Войти: {label}",
                         self._login).pack(side="right")

    def _models_ui(self, provider: dict) -> None:
        provider_id = str(provider.get("id") or "")
        section = tk.Frame(self.editor, bg=PANEL)
        section.pack(fill="both", expand=True, padx=14, pady=(0, 6))
        tk.Label(section, text="Модели", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 2))
        all_catalog = bool(provider.get("catalog") and
                           provider.get("models_mode") == "all")
        self._model_rows = self.store.effective_models(provider_id)
        if all_catalog:
            hint = (f"Используются все модели каталога: "
                    f"{len(self._model_rows)}.")
        else:
            hint = f"Используются выбранные модели: {len(self._model_rows)}."
        tk.Label(section, text=hint, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w")
        list_frame = tk.Frame(section, bg=PANEL)
        list_frame.pack(fill="both", expand=True, pady=(4, 4))
        self.model_list = tk.Listbox(
            list_frame, bg=PANEL2, fg=TEXT, selectbackground=ACCENT,
            selectforeground="#ffffff", activestyle="none", bd=0,
            highlightthickness=0, font=("Segoe UI", 9),
            exportselection=False, height=10)
        scroll = ttk.Scrollbar(list_frame, orient="vertical",
                               command=self.model_list.yview)
        self.model_list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.model_list.pack(side="left", fill="both", expand=True)
        for model in self._model_rows:
            ident = str(model.get("id") or "")
            label = str(model.get("name") or ident)
            self.model_list.insert("end", ident if label == ident
                                   else f"{label} — {ident}")
        buttons = tk.Frame(section, bg=PANEL)
        buttons.pack(fill="x", pady=(0, 2))
        self._button(buttons, "Добавить модель",
                     self._add_model).pack(side="left")
        self._button(buttons, "Удалить модель",
                     self._remove_model).pack(side="left", padx=(6, 0))
        if provider.get("catalog"):
            self._button(buttons, "Сбросить к каталогу",
                         self._reset_models).pack(side="left", padx=(6, 0))
        if provider.get("protocol") == "ollama":
            self._button(buttons, "Обновить список",
                         self._refresh_ollama).pack(side="left", padx=(6, 0))

    # ------------------------------------------------------------------
    # действия с полями
    # ------------------------------------------------------------------
    def _save_base(self) -> None:
        provider = self.store.get_provider(self._selected_id)
        if not provider:
            return
        value = self.var_base.get().strip()
        if not value:
            messagebox.showinfo("WhoSaid", "Адрес API не может быть пустым.",
                                parent=self)
            return
        if value == str(provider.get("base_url") or ""):
            return
        try:
            self.store.update_provider(self._selected_id, base_url=value)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)), parent=self)
            return
        self._open_provider(self._selected_id)
        self._notify_change()

    def _save_api_key(self) -> None:
        try:
            self.store.set_api_key(self._selected_id, self.var_api_key.get())
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _forget_api_key(self) -> None:
        try:
            self.store.forget_api_key(self._selected_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)), parent=self)
            return
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _login(self) -> None:
        provider = self.store.get_provider(self._selected_id)
        if not provider:
            return
        flow = str(provider.get("oauth") or "")
        if flow not in models.ALLOWED_OAUTH_FLOWS:
            messagebox.showinfo("WhoSaid", "Для этого провайдера нужен "
                                            "API-ключ.",
                                parent=self)
            return

        def done() -> None:
            self._open_provider(self._selected_id)
            self.refresh_providers(select_id=self._selected_id)
            self._notify_change()

        OAuthDialog(
            self, provider_id=self._selected_id,
            provider_name=str(provider.get("name") or self._selected_id),
            flow=flow, oauth_label=str(provider.get("oauth_label") or ""),
            store=self.store, on_success=done,
        )

    def _logout_oauth(self) -> None:
        if not messagebox.askyesno("WhoSaid", "Выйти и забыть полученный ключ?",
                                   parent=self):
            return
        try:
            self.store.logout_oauth(self._selected_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)), parent=self)
            return
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _add_provider(self) -> None:
        def added(ident: str) -> None:
            self.refresh_providers(select_id=ident)
            self._notify_change()

        _AddProviderDialog(self, self.store, added)

    def _delete_provider(self) -> None:
        if not self._selected_id:
            return
        provider = self.store.get_provider(self._selected_id)
        name = str(provider.get("name") if provider else self._selected_id)
        if not messagebox.askyesno(
                "WhoSaid", f"Удалить провайдера «{name}» и его ключи?",
                parent=self):
            return
        try:
            self.store.remove_provider(self._selected_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self._selected_id = ""
        self.refresh_providers()
        self._notify_change()

    def _add_model(self) -> None:
        provider_id = self._selected_id
        if not provider_id:
            return

        def added() -> None:
            self._open_provider(provider_id)
            self.refresh_providers(select_id=provider_id)
            self._notify_change()

        _AddModelDialog(self, self.store, provider_id, added)

    def _remove_model(self) -> None:
        selected = self.model_list.curselection()
        if not selected:
            messagebox.showinfo("WhoSaid", "Выберите модель в списке.",
                                parent=self)
            return
        index = int(selected[0])
        if not (0 <= index < len(self._model_rows)):
            return
        model = self._model_rows[index]
        ident = str(model.get("id") or "")
        label = str(model.get("name") or ident)
        if not messagebox.askyesno(
                "WhoSaid", f"Удалить модель «{label}» из списка?",
                parent=self):
            return
        try:
            self.store.remove_model(self._selected_id, ident)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _reset_models(self) -> None:
        if not messagebox.askyesno(
                "WhoSaid", "Вернуть полный список моделей каталога?",
                parent=self):
            return
        try:
            self.store.reset_models_to_catalog(self._selected_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _refresh_ollama(self) -> None:
        try:
            names = self.store.refresh_ollama(self._selected_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("WhoSaid", wrap_message(str(exc)),
                                 parent=self)
            return
        if not names:
            messagebox.showinfo(
                "WhoSaid",
                "Ollama не ответила или в ней нет моделей. Проверьте, что "
                "Ollama запущена.",
                parent=self)
        self._open_provider(self._selected_id)
        self.refresh_providers(select_id=self._selected_id)
        self._notify_change()

    def _notify_change(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.destroy()
        except tk.TclError:
            pass
        if self.on_close is not None:
            try:
                self.on_close()
            except Exception:  # noqa: BLE001
                pass
