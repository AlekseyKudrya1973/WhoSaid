# -*- coding: utf-8 -*-
"""Текстовый редактор WhoSaid: ИИ-вычитка, тайм-коды глав, DOCX/TXT/MD."""
from __future__ import annotations

import dataclasses
import queue
import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import whosaid_ai as ai
import whosaid_article as article
import whosaid_models as models
import whosaid_subtitles as subs
from ui_theme import *
from ui_widgets import Card, Toggle, wrap_message

MEDIA_EXTENSIONS = (
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".mts", ".ts",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac",
)
TEXT_EXTENSIONS = (".txt", ".srt", ".vtt", ".sbv")
FORMAT_CHOICES = {
    "Word — .docx": ("docx", ".docx"),
    "Markdown — .md": ("md", ".md"),
    "Текст — .txt": ("txt", ".txt"),
}


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _clean_cues(cues) -> list[subs.Cue]:
    """Копии реплик без меток «[?]»: метки — для человека, в ИИ их не шлём.

    Реплики медиа редактора не меняются (копии), чтобы текст там остался как
    есть.
    """
    return [dataclasses.replace(cue, text=subs.strip_doubt_marks(cue.text),
                                doubts=[])
            for cue in (cues or [])]


def _norm_text(value: str) -> str:
    value = (value or "").lower().replace("ё", "е")
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


class TextWindow:
    """Отдельное окно ИИ-вычитки. Открывается из главного окна и редактора."""

    MODE_FOR_LABEL = {label: key for key, label in ai.MODES.items()}

    def __init__(self, parent: tk.Misc, *,
                 media_path: str | Path | None = None,
                 cues: list[subs.Cue] | None = None,
                 transcript_text: str | None = None,
                 source_name: str | None = None,
                 model_store: models.ModelStore | None = None,
                 embedded: bool = False) -> None:
        self._embedded = embedded
        if embedded:
            self.top = tk.Frame(parent, bg=BG_BOTTOM)
            self.top.pack(fill="both", expand=True)
        else:
            self.top = tk.Toplevel(parent)
            self.top.title("WhoSaid — текстовый редактор")
            self.top.geometry("1360x940")
            self.top.minsize(1080, 860)
            self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.configure(bg=BG_BOTTOM)
        self._closed = False
        self._busy = False
        self._job: str | None = None
        self._cancelled = threading.Event()
        self.model_store = model_store or models.ModelStore()
        self._provider_ids: dict[str, str] = {}
        self._model_ids: dict[str, str] = {}
        self._provider_label = ""
        self.queue: queue.Queue = queue.Queue()
        self._source_name = source_name or (
            Path(media_path).stem if media_path else "Расшифровка")
        self.media_path: Path | None = Path(media_path) if media_path else None
        self.cues: list[subs.Cue] = _clean_cues(cues)
        # Метки «[?]» у сомнительных слов — для человека; в ИИ их не шлём.
        self.transcript_text: str | None = subs.strip_doubt_marks(transcript_text)
        if not self.cues and self.transcript_text:
            parsed = ai.parse_timed_cues(self.transcript_text)
            if parsed:
                self.cues = parsed
        if (not self.cues and self.transcript_text is None
                and self.media_path is not None):
            try:
                subtitle = subs.find_subtitle_for(self.media_path)
                if subtitle is not None:
                    self.cues = _clean_cues(subs.parse_subtitles(subtitle))
            except Exception:                              # noqa: BLE001
                self.cues = []
        self._saved_text = ""
        self._saved_timecodes = ""
        self._chapters_error = ""
        self._notes_skipped = False

        self._build_style()
        self._build()
        self._show_initial_source()
        self._refresh_source_ui()
        self._refresh_buttons()
        self.refresh_models()
        self.top.after(100, self._poll)

    # ------------------------------------------------------------------
    # интерфейс
    # ------------------------------------------------------------------
    def _build_style(self) -> None:
        style = ttk.Style(self.top)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "WhoSaid.TCombobox",
            fieldbackground=PANEL2, background=PANEL2, foreground=TEXT,
            arrowcolor=TEXT, bordercolor=BORDER, lightcolor=PANEL2,
            darkcolor=PANEL2, selectbackground=PANEL2, selectforeground=TEXT,
            padding=3,
        )
        style.map(
            "WhoSaid.TCombobox",
            fieldbackground=[("readonly", PANEL2)],
            foreground=[("readonly", TEXT)],
            selectbackground=[("readonly", PANEL2)],
            selectforeground=[("readonly", TEXT)],
        )
        style.configure(
            "Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL,
            arrowcolor=MUTED, bordercolor=PANEL, lightcolor=PANEL2,
            darkcolor=PANEL2, borderwidth=0,
        )
        style.map("Vertical.TScrollbar", background=[("active", BORDER)],
                  arrowcolor=[("active", TEXT)])

    def _build(self) -> None:
        if not self._embedded:
            header = tk.Frame(self.top, bg=BG_TOP)
            header.pack(fill="x")
            tk.Label(header, text="WhoSaid", bg=BG_TOP, fg=TEXT,
                     font=("Segoe UI", 19, "bold")).pack(anchor="w", padx=20,
                                                         pady=(14, 0))
            tk.Label(header,
                     text="Текстовый редактор: ИИ-вычитка, тайм-коды глав и Word",
                     bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(
                anchor="w", padx=22, pady=(1, 12))
            self._outline_button(header, "Закрыть", self.close).pack(
                side="right", padx=18, pady=16, anchor="n")
            tk.Frame(header, bg=BORDER, height=1).pack(fill="x")

        # исходник и говорящие
        source_card = Card(self.top)
        source_card.pack(fill="x", padx=18, pady=(12, 8))
        source = tk.Frame(source_card, bg=PANEL)
        source.pack(fill="x", padx=12, pady=9)
        source.columnconfigure(1, weight=1)

        tk.Label(source, text="Источник", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=0, column=0, sticky="w")
        self.source_label = tk.Label(source, text="файл не выбран", bg=PANEL,
                                     fg=TEXT, font=("Segoe UI", 9), anchor="w")
        self.source_label.grid(row=0, column=1, sticky="ew", padx=(10, 0))

        tk.Label(source, text="Медиа", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=1, column=0, sticky="w",
                                                    pady=(6, 0))
        self.media_label = tk.Label(source, text="не выбран", bg=PANEL,
                                    fg=MUTED, font=("Segoe UI", 9), anchor="w")
        self.media_label.grid(row=1, column=1, sticky="ew", padx=(10, 0),
                              pady=(6, 0))

        tk.Label(source, text="Говорящие", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=2, column=0, sticky="w",
                                                    pady=(8, 0))
        self.speaker_hint = tk.Label(
            source, text="Подписи появятся после открытия расшифровки.",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w",
            justify="left", wraplength=900,
        )
        self.speaker_hint.grid(row=2, column=1, columnspan=2, sticky="ew",
                               padx=(10, 0), pady=(8, 0))
        self.speaker_frame = tk.Frame(source, bg=PANEL)
        self.speaker_frame.grid(row=2, column=1, columnspan=2, sticky="ew",
                                padx=(10, 0), pady=(8, 0))
        self.speaker_frame.grid_remove()

        # настройки ИИ
        settings_card = Card(self.top)
        settings_card.pack(fill="x", padx=18, pady=(0, 8))
        settings = tk.Frame(settings_card, bg=PANEL)
        settings.pack(fill="x", padx=12, pady=9)

        tk.Label(settings, text="Провайдер", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="left")
        self.var_provider = tk.StringVar(value="")
        self.combo_provider = ttk.Combobox(
            settings, textvariable=self.var_provider,
            values=[], state="readonly", width=18,
            font=("Segoe UI", 9), style="WhoSaid.TCombobox",
        )
        self.combo_provider.pack(side="left", padx=(5, 12))
        self.combo_provider.bind("<<ComboboxSelected>>",
                                 self._on_provider_changed)

        tk.Label(settings, text="Модель", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="left")
        self.var_model = tk.StringVar(value="")
        self.combo_model = ttk.Combobox(
            settings, textvariable=self.var_model, values=[],
            state="readonly", width=26, font=("Segoe UI", 9),
            style="WhoSaid.TCombobox",
        )
        self.combo_model.pack(side="left", padx=(5, 12))
        self.combo_model.bind("<<ComboboxSelected>>",
                              self._on_model_changed)

        tk.Label(settings, text="Режим", bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(side="left")
        self.var_mode = tk.StringVar(value=ai.MODES["verbatim"])
        self.combo_mode = ttk.Combobox(
            settings, textvariable=self.var_mode, values=list(ai.MODES.values()),
            state="readonly", width=21, font=("Segoe UI", 9),
            style="WhoSaid.TCombobox",
        )
        self.combo_mode.pack(side="left", padx=(5, 12))

        self.var_notes = tk.BooleanVar(value=True)
        self.toggle_notes = Toggle(settings, "Примечания", self.var_notes)
        self.toggle_notes.pack(side="left", pady=(10, 0))

        self.btn_process = self._small_button(
            settings, "Обработать", self._on_process, accent=True)
        self.btn_process.pack(side="right")

        self.context_row = tk.Frame(settings_card, bg=PANEL)
        self.context_row.pack(fill="x", padx=12, pady=(0, 6))
        context_row = self.context_row
        tk.Label(context_row, text="Контекст для ИИ (необязательно)",
                 bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
        self.var_context = tk.StringVar()
        self.entry_context = tk.Entry(
            context_row, textvariable=self.var_context, bg=PANEL2, fg=TEXT,
            insertbackground=TEXT, relief="flat", bd=0, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground=BORDER,
            highlightcolor=ACCENT,
        )
        self.entry_context.pack(side="left", fill="x", expand=True,
                                padx=(8, 0))
        self.var_timecodes_text = tk.BooleanVar(value=False)
        self.toggle_timecodes_text = Toggle(
            context_row, "Тайм-коды в тексте", self.var_timecodes_text)
        self.toggle_timecodes_text.pack(side="right", padx=(10, 0))

        self.status = tk.Label(settings_card, text="", bg=PANEL, fg=MUTED,
                               font=("Segoe UI", 8), anchor="w")
        self.status.pack(fill="x", padx=12, pady=(0, 8))

        # результат: статья слева, тайм-коды глав справа
        self.result_card = Card(self.top)
        self.result_card.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        result_inner = tk.Frame(self.result_card, bg=PANEL)
        result_inner.pack(fill="both", expand=True, padx=12, pady=10)
        panes = tk.Frame(result_inner, bg=PANEL)
        panes.pack(fill="both", expand=True)
        panes.columnconfigure(0, weight=1)
        panes.columnconfigure(1, weight=0, minsize=360)
        panes.rowconfigure(0, weight=1)

        text_panel = tk.Frame(panes, bg=PANEL)
        text_panel.grid(row=0, column=0, sticky="nsew")
        head = tk.Frame(text_panel, bg=PANEL)
        head.pack(fill="x")
        tk.Label(head, text="Готовый текст", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.result_info = tk.Label(head, text="", bg=PANEL, fg=MUTED,
                                    font=("Segoe UI", 8))
        self.result_info.pack(side="right")
        tk.Label(
            text_panel,
            text="Сейчас видна разметка Markdown; при сохранении в Word она "
                 "превратится в заголовки, курсив и жирные подписи.",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w",
        ).pack(fill="x", pady=(4, 0))
        text_frame = tk.Frame(text_panel, bg=PANEL)
        text_frame.pack(fill="both", expand=True, pady=(7, 8))
        self.result_text = tk.Text(
            text_frame, bg=PANEL2, fg=TEXT, insertbackground=TEXT, relief="flat",
            bd=0, wrap="word", font=("Segoe UI", 10), padx=10, pady=8,
            height=10,
            highlightthickness=0,
        )
        scroll = ttk.Scrollbar(text_frame, orient="vertical",
                               command=self.result_text.yview)
        self.result_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.result_text.pack(side="left", fill="both", expand=True)
        self.result_text.bind("<KeyRelease>", lambda _e: self._update_result_info())
        self.result_text.tag_configure(
            "chapter_hit", background="#35506b", foreground="#ffffff")

        save_row = tk.Frame(text_panel, bg=PANEL)
        save_row.pack(fill="x")
        tk.Label(save_row, text="Сохранить как", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 10))
        self.var_format = tk.StringVar(value=list(FORMAT_CHOICES)[0])
        self.combo_format = ttk.Combobox(
            save_row, textvariable=self.var_format, values=list(FORMAT_CHOICES),
            state="readonly", width=20, font=("Segoe UI", 9),
            style="WhoSaid.TCombobox",
        )
        self.combo_format.pack(side="left")
        self.btn_save = self._small_button(save_row, "Сохранить…", self.save,
                                           accent=True)
        self.btn_save.pack(side="right")
        self._small_button(save_row, "Копировать", self.copy_text).pack(
            side="right", padx=(0, 8))

        time_panel = tk.Frame(panes, bg=PANEL, width=360)
        time_panel.grid(row=0, column=1, sticky="nsew", padx=(16, 0))
        time_panel.pack_propagate(False)
        time_panel.grid_propagate(False)
        time_head = tk.Frame(time_panel, bg=PANEL)
        time_head.pack(fill="x")
        tk.Label(time_head, text="Тайм-коды глав", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.timecodes_info = tk.Label(time_head, text="", bg=PANEL, fg=MUTED,
                                       font=("Segoe UI", 8))
        self.timecodes_info.pack(side="right")
        tk.Label(
            time_panel,
            text="Формат как в образце: «0:02:48 Название».",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w",
        ).pack(fill="x", pady=(4, 0))
        time_frame = tk.Frame(time_panel, bg=PANEL)
        time_frame.pack(fill="both", expand=True, pady=(7, 8))
        self.timecodes_text = tk.Text(
            time_frame, bg=PANEL2, fg=TEXT, insertbackground=TEXT, relief="flat",
            bd=0, wrap="word", font=("Segoe UI", 10), padx=10, pady=8,
            height=10, highlightthickness=0,
        )
        time_scroll = ttk.Scrollbar(time_frame, orient="vertical",
                                    command=self.timecodes_text.yview)
        self.timecodes_text.configure(yscrollcommand=time_scroll.set)
        time_scroll.pack(side="right", fill="y")
        self.timecodes_text.pack(side="left", fill="both", expand=True)
        self.timecodes_text.bind(
            "<KeyRelease>", lambda _e: self._update_timecodes_info())
        self.timecodes_text.bind(
            "<ButtonRelease-1>", self._on_chapter_click, add="+")
        time_save_row = tk.Frame(time_panel, bg=PANEL)
        time_save_row.pack(fill="x")
        self.btn_save_timecodes = self._small_button(
            time_save_row, "Сохранить тайм-коды…", self.save_timecodes,
            accent=True)
        self.btn_save_timecodes.pack(side="right")
        self._small_button(time_save_row, "Копировать",
                           self.copy_timecodes).pack(side="right", padx=(0, 8))

    def _outline_button(self, parent: tk.Misc, text: str, command) -> tk.Frame:
        holder = tk.Frame(parent, bg=BORDER, padx=1, pady=1)
        button = tk.Button(
            holder, text=text, command=command, relief="flat", bd=0,
            bg=BG_TOP, fg=TEXT, activebackground=PANEL2, activeforeground=TEXT,
            font=("Segoe UI", 9), padx=18, pady=4, cursor="hand2",
            highlightthickness=0,
        )
        button.pack(fill="both", expand=True)
        return holder

    def _small_button(self, parent: tk.Misc, text: str, command,
                      accent: bool = False) -> tk.Button:
        return tk.Button(
            parent, text=text, command=command, relief="flat", bd=0,
            bg=ACCENT if accent else PANEL2, fg="#16181c" if accent else TEXT,
            activebackground=ACCENT_HOVER if accent else BORDER,
            activeforeground="#16181c" if accent else TEXT,
            font=("Segoe UI", 9, "bold" if accent else "normal"),
            padx=12, pady=6, cursor="hand2", highlightthickness=0,
        )

    # ------------------------------------------------------------------
    # провайдеры и модели из «Настройки модели»
    # ------------------------------------------------------------------
    def _set_hint(self, text: str) -> None:
        if self._busy or self._result_text().strip():
            return
        self.status.configure(text=text)

    def _current_provider_id(self) -> str:
        return self._provider_ids.get(self.var_provider.get(), "")

    def refresh_models(self) -> None:
        """Перечитать провайдеров и модели после изменения настроек."""
        provider_labels: dict[str, str] = {}
        for provider_id in self.model_store.available_provider_ids():
            provider = self.model_store.get_provider(provider_id)
            if not provider:
                continue
            label = str(provider.get("name") or provider_id)
            if label in provider_labels:
                label = f"{label} ({provider_id})"
            provider_labels[label] = provider_id
        labels = list(provider_labels)
        self._provider_ids = provider_labels
        self.combo_provider.configure(values=labels)
        current_id = self._current_provider_id()
        if not current_id:
            current_id = next(iter(provider_labels.values()), "")
        label = next((name for name, ident in provider_labels.items()
                      if ident == current_id), "")
        if self.var_provider.get() != label:
            self.var_provider.set(label)
        self._load_models_for(current_id)
        if not labels:
            self._set_hint(
                "Модели не настроены. Нажмите «Добавить модель» вверху.")
        self._refresh_buttons()

    def _load_models_for(self, provider_id: str) -> None:
        self._model_ids = {}
        model_labels: dict[str, str] = {}
        if provider_id:
            for model in self.model_store.effective_models(provider_id):
                ident = str(model.get("id") or "")
                if not ident:
                    continue
                label = str(model.get("name") or ident)
                if label in model_labels:
                    label = f"{label} ({ident})"
                model_labels[label] = ident
        self._model_ids = model_labels
        self.combo_model.configure(values=list(model_labels))
        selected_id = self.model_store.selected_model(provider_id) if provider_id else ""
        if selected_id not in model_labels.values():
            selected_id = next(iter(model_labels.values()), "")
        selected_label = next((name for name, ident in model_labels.items()
                               if ident == selected_id), "")
        self.var_model.set(selected_label)
        if provider_id and selected_id:
            self.model_store.set_selected_model(provider_id, selected_id)
        if provider_id and not model_labels:
            self._set_hint(
                "У провайдера нет моделей. Добавьте модель в «Настройке модели».")

    def _on_provider_changed(self, _event=None) -> None:
        provider_id = self._current_provider_id()
        self._load_models_for(provider_id)
        self._refresh_buttons()

    def _on_model_changed(self, _event=None) -> None:
        provider_id = self._current_provider_id()
        model_id = self._model_ids.get(self.var_model.get(), "")
        if provider_id and model_id:
            self.model_store.set_selected_model(provider_id, model_id)

    # ------------------------------------------------------------------
    # исходник
    # ------------------------------------------------------------------
    def choose_source(self) -> None:
        if self._busy:
            return
        path = filedialog.askopenfilename(
            parent=self.top, title="Выберите расшифровку, субтитры или медиа",
            filetypes=[
                ("Расшифровки и субтитры", "*.txt *.srt *.vtt *.sbv"),
                ("Аудио и видео",
                 "*.mp4 *.mkv *.mov *.avi *.webm *.mts *.ts *.mp3 *.wav "
                 "*.m4a *.flac *.ogg *.opus *.aac"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.load_source(Path(path))

    def choose_media(self) -> None:
        if self._busy:
            return
        path = filedialog.askopenfilename(
            parent=self.top, title="Выберите видео или аудио для голосов",
            filetypes=[
                ("Аудио и видео", "*.mp4 *.mkv *.mov *.avi *.webm *.mts *.ts "
                                  "*.mp3 *.wav *.m4a *.flac *.ogg *.opus *.aac"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.set_media(Path(path))

    def set_media(self, path: Path) -> None:
        self.media_path = path
        self.media_label.configure(text=path.name, fg=TEXT)
        self._refresh_buttons()

    def load_source(self, path: Path) -> None:
        suffix = path.suffix.lower()
        try:
            if suffix in subs.SUBTITLE_EXTENSIONS:
                cues = subs.parse_subtitles(path)
                self.cues = _clean_cues(cues)
                self.transcript_text = None
                self._source_name = path.stem
                media = self._find_media_for(path)
                self.media_path = media
                self.source_label.configure(
                    text=f"{path.name} · {len(cues)} реплик")
                self._set_result("")
                self._set_timecodes("")
            elif suffix == ".txt":
                text = subs.strip_doubt_marks(_read_text(path))
                self.transcript_text = text
                self.cues = ai.parse_timed_cues(text)
                self.media_path = None
                self._source_name = path.stem
                if self.cues:
                    self.source_label.configure(
                        text=f"{path.name} · {len(self.cues)} реплик")
                else:
                    self.source_label.configure(
                        text=f"{path.name} · {len(text)} знаков")
                self._set_result("")
                self._set_timecodes("")
            elif suffix in MEDIA_EXTENSIONS:
                self.media_path = path
                subtitle = subs.find_subtitle_for(path)
                if subtitle is not None:
                    self.load_source(subtitle)
                    self.source_label.configure(
                        text=f"{subtitle.name} · {len(self.cues)} реплик")
                else:
                    self.cues = []
                    self.transcript_text = None
                    self._source_name = path.stem
                    self.source_label.configure(
                        text=f"{path.name} · субтитры не найдены")
                    self._set_result("")
                    self._set_timecodes("")
                    self.status.configure(
                        text="Рядом с видео нет субтитров. Выберите готовый "
                             "SRT/VTT/SBV или TXT с расшифровкой.")
            else:
                messagebox.showinfo(
                    "WhoSaid",
                    "Поддерживаются TXT, SRT, VTT, SBV и медиафайлы.",
                    parent=self.top)
                return
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror(
                "WhoSaid",
                wrap_message(f"Не удалось открыть файл:\n{exc}"),
                parent=self.top)
            return
        self._refresh_source_ui()
        self._refresh_buttons()

    def replace_source(self, cues: list[subs.Cue] | None, *,
                       transcript_text: str | None = None,
                       source_name: str | None = None,
                       media_path: str | Path | None = None) -> bool:
        """Заменить исходник в уже открытом текстовом редакторе."""
        if self._busy:
            messagebox.showinfo(
                "WhoSaid",
                "Идёт обработка текста. Дождитесь окончания или остановите её.",
                parent=self.top)
            return False
        if self._unsaved_work():
            if not messagebox.askyesno(
                    "WhoSaid",
                    "Готовый текст или тайм-коды не сохранены. Заменить их "
                    "новым источником?",
                    parent=self.top):
                return False
        self.cues = _clean_cues(cues)
        self.transcript_text = subs.strip_doubt_marks(transcript_text)
        if not self.cues and self.transcript_text:
            self.cues = ai.parse_timed_cues(self.transcript_text)
        self.media_path = Path(media_path) if media_path else None
        if source_name:
            self._source_name = source_name
        elif self.media_path is not None:
            self._source_name = self.media_path.stem
        else:
            self._source_name = "Расшифровка"
        self._chapters_error = ""
        self._notes_skipped = False
        self._set_result("")
        self._set_timecodes("")
        self._show_initial_source()
        self._refresh_source_ui()
        self._refresh_buttons()
        self.status.configure(text="Источник обновлён. Нажмите «Обработать».")
        if not self._embedded:
            self.top.title(f"WhoSaid — текстовый редактор: "
                           f"{self._source_name}")
        return True

    def _show_initial_source(self) -> None:
        if self.cues:
            self.source_label.configure(
                text=f"{self._source_name} · {len(self.cues)} реплик")
        elif self.transcript_text is not None:
            self.source_label.configure(
                text=f"{self._source_name} · {len(self.transcript_text)} знаков")
        elif self.media_path is not None:
            self.source_label.configure(
                text=f"{self.media_path.name} · субтитры не найдены")

    def _find_media_for(self, subtitle: Path) -> Path | None:
        for extension in MEDIA_EXTENSIONS:
            candidate = subtitle.with_suffix(extension)
            if candidate.is_file():
                return candidate
        return None

    def _refresh_source_ui(self) -> None:
        if self.media_path is not None:
            self.media_label.configure(text=self.media_path.name, fg=TEXT)
        else:
            self.media_label.configure(text="не выбран", fg=MUTED)
        labels: list[str] = []
        if self.cues:
            for cue in self.cues:
                if cue.speaker and cue.speaker not in labels:
                    labels.append(cue.speaker)
        elif self.transcript_text:
            labels = ai.transcript_labels(self.transcript_text)
        self._build_mapping(labels)
        has_timing = bool(self.cues)
        if not has_timing:
            self.var_timecodes_text.set(False)
        self.toggle_timecodes_text.set_enabled(has_timing)

    def _build_mapping(self, labels: list[str]) -> None:
        for child in self.speaker_frame.winfo_children():
            child.destroy()
        if not labels:
            self.speaker_frame.grid_remove()
            self.speaker_hint.grid()
            if self.cues:
                self.speaker_hint.configure(
                    text="Реплики пока не размечены. Имена участников "
                         "задаются в медиа редакторе.")
            elif self.transcript_text is not None:
                self.speaker_hint.configure(
                    text="В тексте не найдено подписей говорящих. Текст "
                         "обработается без подписей.")
            else:
                self.speaker_hint.configure(
                    text="Расшифровка появится после отправки из медиа "
                         "редактора или с вкладки «Главная».")
            return
        self.speaker_hint.grid_remove()
        self.speaker_frame.grid()
        for label in labels:
            tk.Label(
                self.speaker_frame, text=label, bg=PANEL2, fg=TEXT,
                font=("Segoe UI", 9), padx=8, pady=3, anchor="w",
            ).pack(side="left", padx=(0, 8))

    def _cues_with_names(self) -> list[subs.Cue]:
        return list(self.cues)

    def _ai_input(self, with_time: bool = False) -> str:
        if self.cues:
            return ai.cues_to_text(self.cues, with_time=with_time)
        if self.transcript_text:
            return ai.apply_names(self.transcript_text, {})
        return ""

    def _timed_input(self) -> str:
        if not self.cues:
            return ""
        return ai.cues_to_text(self._cues_with_names(), with_time=True)

    # ------------------------------------------------------------------
    # запуск и остановка
    # ------------------------------------------------------------------
    def _on_process(self) -> None:
        if self._busy:
            self._cancel()
            return
        with_time = bool(self.var_timecodes_text.get()) and bool(self.cues)
        text = self._ai_input(with_time=with_time)
        if not text.strip():
            messagebox.showinfo(
                "WhoSaid",
                "Сначала откройте расшифровку, субтитры или видео с субтитрами.",
                parent=self.top)
            return
        provider_id = self._current_provider_id()
        model_id = self._model_ids.get(self.var_model.get(), "")
        provider_label = self.var_provider.get()
        if not provider_id:
            messagebox.showinfo(
                "WhoSaid",
                "Нет доступных провайдеров. Нажмите «Добавить модель» вверху "
                "и настройте провайдера.",
                parent=self.top)
            return
        if not model_id:
            messagebox.showinfo(
                "WhoSaid",
                f"Не выбрана модель {provider_label}. Добавьте модель в "
                "«Настройке модели» и выберите её в списке.",
                parent=self.top)
            return
        if self._unsaved_work():
            if not messagebox.askyesno(
                    "WhoSaid",
                    "Готовый текст или тайм-коды не сохранены — новая "
                    "обработка их заменит. Продолжить?",
                    parent=self.top):
                return
        self.model_store.set_selected_model(provider_id, model_id)
        mode = self.MODE_FOR_LABEL.get(self.var_mode.get(), "verbatim")
        notes = bool(self.var_notes.get())
        title = self._source_name
        context = self.var_context.get().strip()
        self._notes_skipped = notes and len(text) > ai.SINGLE_LIMIT
        named_cues = self._cues_with_names() if self.cues else []
        timed_input = self._timed_input() if self.cues else ""
        self._chapters_error = ""
        # Старые тайм-коды заменяются только готовыми новыми (см. «done»):
        # при ошибке или «Стоп» они остаются.
        self._begin_job("process")
        self.status.configure(
            text=f"ИИ ({provider_label}) обрабатывает текст…")

        def worker() -> None:
            try:
                try:
                    provider_settings = self.model_store.resolve_runtime(
                        provider_id, model_id)
                except Exception as exc:                  # noqa: BLE001
                    self.queue.put(("error", str(exc)))
                    return
                article_share = 0.85 if timed_input else 1.0
                result = ai.process_text(
                    text, mode, model_id, notes=notes, title=title,
                    context=context, with_time=with_time,
                    progress=lambda message, fraction: self.queue.put(
                        ("progress", message, fraction * article_share)),
                    cancelled=self._cancelled,
                    provider=provider_id,
                    provider_settings=provider_settings,
                )
                chapters = ""
                chapter_error = ""
                chapters_ok = False     # тайм-коды заменяются только при True
                if timed_input:
                    self.queue.put(
                        ("progress", "Создаю тайм-коды глав…", article_share))
                    try:
                        chapters = ai.generate_chapters(
                            named_cues, model_id, context=context,
                            progress=lambda message, fraction: self.queue.put(
                                ("progress", message,
                                 article_share + fraction * (1 - article_share))),
                            cancelled=self._cancelled,
                            provider=provider_id,
                            provider_settings=provider_settings,
                        )
                    except ai.Cancelled:
                        # Статья уже готова — «Стоп» на главах её не отменяет.
                        chapter_error = "остановлено до конца."
                        chapters = ""
                    except Exception as exc:              # noqa: BLE001
                        chapter_error = str(exc) or type(exc).__name__
                    if self._cancelled.is_set() and not chapter_error:
                        # Отмена пришла во время последнего запроса глав.
                        chapters, chapter_error = "", "остановлено до конца."
                    chapters_ok = bool(chapters.strip()) and not chapter_error
                    if not chapters_ok and not chapter_error:
                        chapter_error = "модель не вернула тайм-коды."
                self.queue.put(("done", result, chapters, chapter_error,
                                chapters_ok))
            except ai.Cancelled:
                self.queue.put(("cancelled",))
            except ai.PartialResult as exc:
                self.queue.put(("partial", exc.markdown, str(exc),
                                exc.done, exc.total))
            except Exception as exc:                      # noqa: BLE001
                self.queue.put(("error", str(exc)))

        try:
            threading.Thread(target=worker, daemon=True).start()
        except RuntimeError as exc:
            # Поток не запустился — поля не должны остаться заблокированными.
            self._finish_job()
            self.status.configure(text="Ошибка")
            messagebox.showerror(
                "WhoSaid", wrap_message(f"Не удалось запустить обработку:\n{exc}"),
                parent=self.top)

    def _begin_job(self, job: str) -> None:
        self._busy = True
        self._job = job
        self._cancelled.clear()
        self._refresh_buttons()

    def _finish_job(self) -> None:
        self._busy = False
        self._job = None
        self._refresh_buttons()

    def _cancel(self) -> None:
        if not self._busy:
            return
        self._cancelled.set()
        self.status.configure(
            text="Останавливаю после текущего шага…")

    # ------------------------------------------------------------------
    # результат и сохранение
    # ------------------------------------------------------------------
    def _set_result(self, text: str) -> None:
        self.result_text.delete("1.0", "end")
        self.result_text.tag_remove("chapter_hit", "1.0", "end")
        if text:
            self.result_text.insert("1.0", text)
        self._saved_text = ""
        self._update_result_info()

    def _result_text(self) -> str:
        return self.result_text.get("1.0", "end-1c")

    def _update_result_info(self) -> None:
        text = self._result_text()
        self.result_info.configure(
            text=f"{len(text)} знаков" if text.strip() else "")
        self._refresh_buttons()

    def _set_timecodes(self, text: str) -> None:
        self.timecodes_text.delete("1.0", "end")
        if text:
            self.timecodes_text.insert("1.0", text.rstrip())
        self._saved_timecodes = ""
        self._update_timecodes_info()

    def _timecodes_text(self) -> str:
        return self.timecodes_text.get("1.0", "end-1c")

    def _update_timecodes_info(self) -> None:
        text = self._timecodes_text()
        count = len([line for line in text.splitlines() if line.strip()])
        self.timecodes_info.configure(
            text=f"{count} глав" if count else "")
        self._refresh_buttons()

    def _chapter_anchor(self, seconds: float, title: str
                        ) -> tuple[int, str] | None:
        """Найти строку готового текста для главы: время или заголовок."""
        lines = self._result_text().splitlines()
        if not lines:
            return None

        def heading_before(line_no: int) -> int:
            for candidate in range(line_no - 1, 0, -1):
                previous = lines[candidate - 1]
                if not previous.strip():
                    continue
                if re.match(r"^\s*#{1,6}\s+\S", previous):
                    return candidate
                break
            return line_no

        time_re = re.compile(r"\[(\d{1,3}:\d{2}(?::\d{2})?)\]")
        timed: list[tuple[float, int]] = []
        for line_no, line in enumerate(lines, 1):
            match = time_re.search(line)
            if not match:
                continue
            value = ai.parse_clock(match.group(1))
            if value is not None:
                timed.append((value, line_no))
        if timed:
            nearest = min(timed, key=lambda item: abs(item[0] - seconds))
            if abs(nearest[0] - seconds) <= 8.0:
                return heading_before(nearest[1]), "по метке времени"
            later = [item for item in timed if item[0] >= seconds - 1.0]
            if later:
                return heading_before(later[0][1]), "по ближайшей метке времени"

        headings: list[tuple[int, str]] = []
        for line_no, line in enumerate(lines, 1):
            match = re.match(r"^\s*#{1,6}\s+(.+?)\s*$", line)
            if match:
                headings.append((line_no, match.group(1)))
        title_norm = _norm_text(title)
        for line_no, heading in headings:
            heading_norm = _norm_text(heading)
            if title_norm and (title_norm in heading_norm
                               or heading_norm in title_norm):
                return line_no, "по заголовку"
        for line_no, line in enumerate(lines, 1):
            if title_norm and title_norm in _norm_text(line):
                return line_no, "по названию"

        words = {word for word in title_norm.split() if len(word) >= 3}
        best: tuple[float, int] | None = None
        if words:
            for line_no, heading in headings:
                heading_words = {
                    word for word in _norm_text(heading).split()
                    if len(word) >= 3
                }
                if not heading_words:
                    continue
                score = len(words & heading_words) / len(words)
                if best is None or score > best[0]:
                    best = (score, line_no)
        if best and best[0] >= 0.34:
            return best[1], "по похожему заголовку"
        return None

    def _on_chapter_click(self, event) -> None:
        index = self.timecodes_text.index(f"@{event.x},{event.y}")
        line = self.timecodes_text.get(
            f"{index} linestart", f"{index} lineend").strip()
        chapters = ai.parse_chapter_lines(line)
        if not chapters:
            return
        seconds, title = chapters[0]
        self.result_text.tag_remove("chapter_hit", "1.0", "end")
        target = self._chapter_anchor(seconds, title)
        if target is None:
            self.status.configure(
                text=f"В готовом тексте не найден раздел «{title}».")
            return
        line_no, reason = target
        self.result_text.tag_add(
            "chapter_hit", f"{line_no}.0", f"{line_no}.end")
        self.result_text.see(f"{line_no}.0")
        self.result_text.mark_set("insert", f"{line_no}.0")
        self.status.configure(
            text=f"Открыт раздел «{title}» ({reason}).")

    def save(self) -> None:
        markdown = self._result_text()
        if not markdown.strip():
            messagebox.showinfo("WhoSaid", "Готового текста пока нет.",
                                parent=self.top)
            return
        label = self.var_format.get()
        kind, extension = FORMAT_CHOICES[label]
        suffix = self._source_name
        mode_label = self.var_mode.get().strip().lower() or "ии-вычитка"
        initial = f"{suffix} ({mode_label}){extension}"
        target = filedialog.asksaveasfilename(
            parent=self.top, title="Сохранить готовый текст",
            defaultextension=extension, initialfile=initial,
            filetypes=[
                ("Word", "*.docx"), ("Markdown", "*.md"),
                ("Текст", "*.txt"), ("Все файлы", "*.*"),
            ],
        )
        if not target:
            return
        target = Path(target)
        try:
            article.save_article(target, kind, markdown)
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror(
                "WhoSaid",
                wrap_message(f"Не удалось сохранить:\n{exc}"),
                parent=self.top)
            return
        self._saved_text = markdown
        self.status.configure(text=f"Сохранено: {target.name}")

    def copy_text(self) -> None:
        markdown = self._result_text()
        if not markdown.strip():
            return
        self.top.clipboard_clear()
        self.top.clipboard_append(article.markdown_to_plain(markdown))
        self.status.configure(text="Текст скопирован в буфер")

    def save_timecodes(self) -> None:
        text = self._timecodes_text()
        if not text.strip():
            messagebox.showinfo("WhoSaid", "Тайм-кодов пока нет.",
                                parent=self.top)
            return
        target = filedialog.asksaveasfilename(
            parent=self.top, title="Сохранить тайм-коды",
            defaultextension=".txt",
            initialfile=f"{self._source_name} — таймкоды.txt",
            filetypes=[("Текст", "*.txt"), ("Все файлы", "*.*")],
        )
        if not target:
            return
        target = Path(target)
        try:
            target.write_text(text.rstrip() + "\n", encoding="utf-8-sig")
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror(
                "WhoSaid",
                wrap_message(f"Не удалось сохранить:\n{exc}"),
                parent=self.top)
            return
        self._saved_timecodes = text
        self.status.configure(text=f"Тайм-коды сохранены: {target.name}")

    def copy_timecodes(self) -> None:
        text = self._timecodes_text()
        if not text.strip():
            return
        self.top.clipboard_clear()
        self.top.clipboard_append(text)
        self.status.configure(text="Тайм-коды скопированы в буфер")

    # ------------------------------------------------------------------
    # обновление кнопок и очередь событий
    # ------------------------------------------------------------------
    def _refresh_buttons(self) -> None:
        busy = self._busy
        has_source = bool(self.cues or self.transcript_text)
        if busy:
            self.btn_process.configure(
                text="Стоп", bg=STOP_COLOR, fg="#ffffff",
                activebackground=STOP_HOVER, activeforeground="#ffffff")
        else:
            self.btn_process.configure(
                text="Обработать", bg=ACCENT, fg="#16181c",
                activebackground=ACCENT_HOVER, activeforeground="#16181c")
        process_state = "disabled" if (not busy and not has_source) else "normal"
        if not self.var_model.get().strip() and not busy:
            process_state = "disabled"
        self.btn_process.configure(state=process_state)

        self.combo_provider.configure(state="disabled" if busy else "readonly")
        self.combo_mode.configure(state="disabled" if busy else "readonly")
        self.combo_model.configure(state="disabled" if busy else "readonly")
        self.entry_context.configure(state="disabled" if busy else "normal")
        # Пока идёт обработка, правки в результате всё равно затрутся —
        # поля блокируются, чтобы их не потерять.
        self.result_text.configure(state="disabled" if busy else "normal")
        self.timecodes_text.configure(state="disabled" if busy else "normal")
        self.toggle_notes.set_enabled(not busy)
        self.toggle_timecodes_text.set_enabled(not busy and bool(self.cues))
        self.btn_save.configure(
            state="normal" if self._result_text().strip() and not busy
            else "disabled")
        self.combo_format.configure(
            state="readonly" if self._result_text().strip() and not busy
            else "disabled")
        self.btn_save_timecodes.configure(
            state="normal" if self._timecodes_text().strip() and not busy
            else "disabled")

    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    message, fraction = item[1], item[2]
                    self.status.configure(
                        text=f"{message} {int(fraction * 100)} %")
                elif kind == "done":
                    self._finish_job()
                    self._set_result(item[1])
                    self._chapters_error = item[3] if len(item) > 3 else ""
                    chapters_ok = bool(item[4]) if len(item) > 4 else False
                    # Тайм-коды заменяются только полным новым списком: при
                    # ошибке, «Стоп» или без времени в источнике прежние
                    # (в том числе исправленные руками) остаются.
                    if chapters_ok:
                        self._set_timecodes(item[2])
                    self.result_text.configure(fg=TEXT)
                    message = ("Готово. Проверьте текст и сохраните как DOCX, "
                               "MD или TXT.")
                    if self._notes_skipped:
                        message += (" Примечания для длинного текста не "
                                    "делались.")
                    if self._chapters_error:
                        message += (" Тайм-коды не получились: "
                                    + self._chapters_error)
                    elif not self.cues:
                        message += (" В источнике нет времени — "
                                    "тайм-коды не сделаны.")
                    self.status.configure(text=message)
                    if not self._embedded:
                        self.top.title(f"WhoSaid — текстовый редактор: "
                                       f"{self._source_name}")
                elif kind == "cancelled":
                    self._finish_job()
                    self.status.configure(text="Обработка остановлена.")
                elif kind == "partial":
                    _, markdown, message, done, total = item
                    self._finish_job()
                    self._set_result(markdown)
                    self.result_text.configure(fg=TEXT)
                    self.status.configure(
                        text=f"Готово частично: {done} из {total} частей.")
                    messagebox.showwarning(
                        "WhoSaid",
                        wrap_message(
                            message + f"\n\nВ окне — готовые части "
                            f"(1–{done} из {total}). Конец текста не "
                            "обработан: сохраните то, что есть, или "
                            "нажмите «Обработать» ещё раз."),
                        parent=self.top)
                elif kind == "error":
                    self._finish_job()
                    self._notes_skipped = False
                    message = str(item[1])
                    first_line = message.splitlines()[0] if message else "Ошибка."
                    self.status.configure(text=first_line[:180])
                    if self._result_text().strip():
                        message += ("\n\nГотовый текст в окне не изменился — "
                                    "это результат прошлой обработки.")
                    message += ("\n\nНажмите «Обработать» ещё раз или выберите "
                                "другую модель в списке.")
                    messagebox.showerror(
                        "WhoSaid", wrap_message(message), parent=self.top)
        except queue.Empty:
            pass
        except Exception as exc:                          # noqa: BLE001
            # Опрос не должен умирать от одного сбоя, иначе окно перестанет
            # видеть результаты обработки.
            try:
                self._finish_job()
                self.status.configure(text=f"Внутренняя ошибка: {exc}"[:180])
            except tk.TclError:
                pass
        try:
            self.top.after(100, self._poll)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    def _unsaved_work(self) -> bool:
        current = self._result_text().strip()
        timecodes = self._timecodes_text().strip()
        unsaved_text = current and current != self._saved_text.strip()
        unsaved_timecodes = (timecodes
                             and timecodes != self._saved_timecodes.strip())
        return bool(unsaved_text or unsaved_timecodes)

    def confirm_close(self) -> bool:
        target = "программу" if self._embedded else "окно"
        if self._busy:
            if not messagebox.askyesno(
                    "WhoSaid", f"Идёт обработка. Закрыть {target}?",
                    parent=self.top):
                return False
        if self._unsaved_work():
            if not messagebox.askyesno(
                    "WhoSaid",
                    f"Готовый текст или тайм-коды не сохранены. "
                    f"Закрыть {target}?",
                    parent=self.top):
                return False
        return True

    def finish_close(self) -> None:
        if self._busy:
            self._cancelled.set()
        self._closed = True
        if not self._embedded:
            try:
                self.top.destroy()
            except tk.TclError:
                pass

    def close(self) -> bool:
        if not self.confirm_close():
            return False
        self.finish_close()
        return True
