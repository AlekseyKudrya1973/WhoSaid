# -*- coding: utf-8 -*-
"""Медиа редактор WhoSaid: текст слева, видео/звук справа."""
from __future__ import annotations

import queue
import math
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import whosaid_media as media
import whosaid_ai as ai
import whosaid_core as core
import whosaid_models as models
import whosaid_subtitles as subs
from whosaid_text_window import TextWindow
from ui_theme import *
from ui_widgets import Card, SeekBar, wrap_message

FORMAT_CHOICES = {
    "SRT — субтитры с временем": ("srt", ".srt"),
    "SRT с именами говорящих": ("srt-names", ".srt"),
    "VTT — веб-субтитры (с именами)": ("vtt", ".vtt"),
}
# Подсветка слов, в которых распознавание не уверено.
DOUBT_FG = "#ffb74d"
DOUBT_BG = "#5c4613"
SPEAKER_CHOICES = {
    "Авто": 0,
    "2 участника": 2,
    "3 участника": 3,
    "4 участника": 4,
    "5 участников": 5,
    "6 участников": 6,
}


def _ms_clock(seconds: float) -> str:
    total = max(0, int(round(float(seconds) * 1000)))
    hours, rest = divmod(total, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}.{millis:03d}"
    return f"{minutes:02d}:{secs:02d}.{millis:03d}"


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


class EditorWindow:
    """Окно редактора. Открывается из главного окна WhoSaid."""

    def __init__(self, parent: tk.Misc, initial_media: str | Path | None = None,
                 transcript_cues: list[subs.Cue] | None = None,
                 transcript_name: str | None = None,
                 model_store: models.ModelStore | None = None,
                 embedded: bool = False, on_send=None) -> None:
        self._embedded = embedded
        self._on_send = on_send
        if embedded:
            self.top = tk.Frame(parent, bg=BG_BOTTOM)
            self.top.pack(fill="both", expand=True)
        else:
            self.top = tk.Toplevel(parent)
            self.top.title("WhoSaid — медиа редактор")
            self.top.geometry("1500x1000")
            self.top.minsize(1200, 960)
            self.top.protocol("WM_DELETE_WINDOW", self.close)
        self.top.configure(bg=BG_BOTTOM)
        self._closed = False
        self.text_window: TextWindow | None = None
        self.model_store = model_store or models.ModelStore()

        self.media_path: Path | None = None
        self.subtitle_path: Path | None = None
        self.media_info: media.MediaInfo | None = None
        self.cues: list[subs.Cue] = list(transcript_cues) if transcript_cues else []
        self.transcript_name = transcript_name
        self._speaker_rows: list[list] = []
        self.selected_index: int | None = None
        self.dirty = False
        self._active_index: int | None = None
        self._edit_after = None
        self._frame_after = None
        self._updating_list = False
        self._diarizing = False
        # Текущее сомнительное слово для «Следующее (F3)»: (реплика, слово).
        self._doubt_pos: tuple[int, int] | None = None

        self.queue: queue.Queue = queue.Queue()
        self._temp = tempfile.TemporaryDirectory(prefix="whosaid-editor-")
        self._audio_player = media.AudioPlayer()
        self._audio_path: Path | None = None
        self._audio_ready = True
        self._audio_error: str | None = None
        self._want_play = False
        self._media_token = 0
        self._frame_token = 0
        self._frame_size: tuple[int, int] = (0, 0)
        self._last_frame: bytes | None = None
        self._photo = None
        self._playing = False
        self._current = 0.0
        self._play_start = 0.0
        self._play_wall0 = 0.0
        self._play_has_audio = False
        self._decoder: media.FrameDecoder | None = None
        self._play_after = None
        self._eq_phase = 0.0
        self._eq_after = None
        self._eq_animating = False

        self._build_style()
        self._build()
        if self.cues:
            self._populate_cues()
            self._refresh_speakers()
            if self.transcript_name:
                self.subtitle_label.configure(
                    text=f"Расшифровка: {self.transcript_name} · "
                         f"{len(self.cues)} репл.")
            else:
                self.subtitle_label.configure(
                    text=f"Расшифровка WhoSaid · {len(self.cues)} репл.")
        self._update_export_state()
        self._update_controls()
        self.top.after(100, self._poll)
        if initial_media:
            self.load_media(Path(initial_media))
        elif self.cues and not self._embedded:
            self.top.title(
                f"WhoSaid — медиа редактор: "
                f"{transcript_name or 'расшифровка'}")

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
                     font=("Segoe UI", 19, "bold")).pack(anchor="w", padx=20, pady=(14, 0))
            tk.Label(header, text="Медиа редактор: текст слева, видео и звук справа",
                     bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(
                anchor="w", padx=22, pady=(1, 12))
            self._outline_button(header, "Закрыть", self.close).pack(
                side="right", padx=18, pady=16, anchor="n")
            self._outline_button(header, "Отправить в текстовый редактор",
                                 self.open_text_window, width=230).pack(
                side="right", padx=(0, 8), pady=16, anchor="n")
            tk.Frame(header, bg=BORDER, height=1).pack(fill="x")

        files_card = Card(self.top)
        files_card.pack(fill="x", padx=18, pady=(12, 8))
        files = tk.Frame(files_card, bg=PANEL)
        files.pack(fill="x", padx=12, pady=9)
        files.columnconfigure(1, weight=1)

        tk.Label(files, text="Видео / аудио", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=0, column=0, sticky="w")
        self.media_label = tk.Label(files, text="файл не выбран", bg=PANEL, fg=TEXT,
                                    font=("Segoe UI", 9), anchor="w")
        self.media_label.grid(row=0, column=1, sticky="ew", padx=(10, 8))

        tk.Label(files, text="Расшифровка", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=1, column=0, sticky="w",
                                                    pady=(6, 0))
        self.subtitle_label = tk.Label(files, text="файл не выбран", bg=PANEL,
                                       fg=TEXT, font=("Segoe UI", 9), anchor="w")
        self.subtitle_label.grid(row=1, column=1, sticky="ew", padx=(10, 8), pady=(6, 0))
        self.media_status = tk.Label(files, text="", bg=PANEL, fg=MUTED,
                                     font=("Segoe UI", 8), anchor="w")
        self.media_status.grid(row=2, column=0, columnspan=3, sticky="w", pady=(7, 0))

        tk.Label(files, text="Говорящие", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 8, "bold")).grid(row=3, column=0, sticky="nw",
                                                    pady=(7, 0))
        speaker_head = tk.Frame(files, bg=PANEL)
        speaker_head.grid(row=3, column=1, columnspan=2, sticky="ew",
                          padx=(10, 0), pady=(7, 0))
        self.speaker_hint = tk.Label(
            speaker_head,
            text="Имена появятся после расшифровки или загрузки субтитров.",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w",
            justify="left", wraplength=600,
        )
        self.speaker_hint.pack(side="left", fill="x", expand=True)
        self.speaker_frame = tk.Frame(files, bg=PANEL)
        self.speaker_frame.grid(row=4, column=1, columnspan=2, sticky="ew",
                                padx=(10, 0), pady=(4, 0))

        body = tk.Frame(self.top, bg=BG_BOTTOM)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        body.columnconfigure(0, weight=3, minsize=380)
        body.columnconfigure(1, weight=4, minsize=560)
        body.rowconfigure(0, weight=1)

        # левая панель — текст
        left = Card(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left_inner = tk.Frame(left, bg=PANEL)
        left_inner.pack(fill="both", expand=True, padx=12, pady=10)
        left_inner.columnconfigure(0, weight=1)
        left_inner.rowconfigure(1, weight=1)
        left_head = tk.Frame(left_inner, bg=PANEL)
        left_head.grid(row=0, column=0, sticky="ew")
        tk.Label(left_head, text="Текст", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.count_label = tk.Label(left_head, text="субтитры не загружены",
                                    bg=PANEL, fg=MUTED, font=("Segoe UI", 8))
        self.count_label.pack(side="right")
        # Слова, в которых распознавание не уверено (ниже порога ядра).
        self.doubt_button = tk.Button(
            left_head, text="Следующее ▸ F3", command=self.next_doubt,
            relief="flat", bd=0, bg=PANEL2, fg=DOUBT_FG,
            activebackground=BORDER, activeforeground=DOUBT_FG,
            font=("Segoe UI", 8), padx=8, pady=1, cursor="hand2",
            highlightthickness=0)
        self.doubt_label = tk.Label(left_head, text="", bg=PANEL, fg=DOUBT_FG,
                                    font=("Segoe UI", 8))

        list_frame = tk.Frame(left_inner, bg=PANEL)
        list_frame.grid(row=1, column=0, sticky="nsew", pady=(7, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.cue_list = tk.Text(
            list_frame, bg=PANEL2, fg=TEXT, relief="flat", bd=0,
            wrap="word", font=("Segoe UI", 9), padx=6, pady=4,
            highlightthickness=0, cursor="arrow", state="disabled",
            takefocus=0,
        )
        list_scroll = ttk.Scrollbar(list_frame, orient="vertical",
                                    command=self.cue_list.yview)
        self.cue_list.configure(yscrollcommand=list_scroll.set)
        self.cue_list.grid(row=0, column=0, sticky="nsew")
        list_scroll.grid(row=0, column=1, sticky="ns")
        self.cue_list.tag_configure(
            "cue", spacing1=2, spacing2=2, spacing3=5)
        self.cue_list.tag_configure(
            "selected", background=ACCENT, foreground="#16181c")
        self.cue_list.tag_configure(
            "active", background="#35506b", foreground="#ffffff")
        self.cue_list.tag_configure("doubt", foreground=DOUBT_FG, underline=True)
        self.cue_list.tag_raise("active")
        self.cue_list.tag_raise("selected")
        self.cue_list.bind("<Button-1>", self._on_cue_click)

        self.editor_label = tk.Label(left_inner, text="Выберите реплику",
                                     bg=PANEL, fg=MUTED, font=("Segoe UI", 8),
                                     anchor="w")
        self.editor_label.grid(row=2, column=0, sticky="ew")
        editor_frame = tk.Frame(left_inner, bg=PANEL)
        editor_frame.grid(row=3, column=0, sticky="ew", pady=(4, 0))
        editor_frame.columnconfigure(0, weight=1)
        editor_frame.rowconfigure(0, weight=1)
        self.editor = tk.Text(
            editor_frame, height=5, bg=PANEL2, fg=TEXT, insertbackground=TEXT,
            relief="flat", bd=0, wrap="word", font=("Segoe UI", 10), padx=8,
            pady=6, highlightthickness=0, state="disabled",
        )
        editor_scroll = ttk.Scrollbar(editor_frame, orient="vertical",
                                      command=self.editor.yview)
        self.editor.configure(yscrollcommand=editor_scroll.set)
        self.editor.grid(row=0, column=0, sticky="ew")
        editor_scroll.grid(row=0, column=1, sticky="ns")
        self.editor.tag_configure("doubt", background=DOUBT_BG, foreground="#ffe6b3")
        self.editor.tag_configure("doubt_current", background="#a86f12",
                                  foreground="#ffffff")
        self.editor.tag_raise("doubt_current")
        self.editor.bind("<KeyRelease>", self._schedule_edit)
        self.editor.bind("<FocusOut>", lambda _e: self._commit_edit())
        if not self._embedded:
            self.top.bind("<F3>", lambda _e: (self.next_doubt(), "break")[1])

        # правая панель — просмотр
        right = Card(body)
        right.grid(row=0, column=1, sticky="nsew")
        right_inner = tk.Frame(right, bg=PANEL)
        right_inner.pack(fill="both", expand=True, padx=12, pady=10)
        right_head = tk.Frame(right_inner, bg=PANEL)
        right_head.pack(fill="x")
        tk.Label(right_head, text="Просмотр", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.preview_info = tk.Label(right_head, text="", bg=PANEL, fg=MUTED,
                                     font=("Segoe UI", 8))
        self.preview_info.pack(side="right")

        self.preview_canvas = tk.Canvas(right_inner, bg="#090b0e",
                                        highlightthickness=0, height=390)
        self.preview_canvas.pack(fill="both", expand=True, pady=(7, 8))
        self.preview_canvas.bind("<Configure>", lambda _e: self._paint_frame())
        self.preview_canvas.bind(
            "<Button-1>", lambda _e: self.preview_canvas.focus_set(), add="+")

        controls = tk.Frame(right_inner, bg=PANEL)
        controls.pack(fill="x")
        self.btn_play = self._small_button(controls, "▶ Играть", self._toggle_play)
        self.btn_play.pack(side="left")
        self._small_button(controls, "−5 с", lambda: self._step(-5.0)).pack(
            side="left", padx=(6, 0))
        self._small_button(controls, "+5 с", lambda: self._step(5.0)).pack(
            side="left", padx=(6, 0))
        self.time_label = tk.Label(controls, text="00:00 / 00:00", bg=PANEL,
                                   fg=MUTED, font=("Segoe UI", 8))
        self.time_label.pack(side="right")
        self.seek_bar = SeekBar(right_inner, height=20, on_seek=self._on_seek_bar)
        self.seek_bar.pack(fill="x", pady=(7, 0))
        self.seek_bar.set_enabled(False)

        # нижняя панель — сохранение исправленных субтитров
        save_card = Card(self.top)
        save_card.pack(fill="x", padx=18, pady=(0, 12))
        save = tk.Frame(save_card, bg=PANEL)
        save.pack(fill="x", padx=12, pady=9)
        tk.Label(save, text="Сохранить субтитры", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 10))
        self.var_format = tk.StringVar(value=list(FORMAT_CHOICES)[0])
        self.combo_format = ttk.Combobox(
            save, textvariable=self.var_format, values=list(FORMAT_CHOICES),
            state="readonly", width=25, font=("Segoe UI", 9),
            style="WhoSaid.TCombobox",
        )
        self.combo_format.pack(side="left")
        if self._embedded:
            self.btn_send = self._small_button(
                save, "Отправить в текстовый редактор",
                self.open_text_window, accent=True)
            self.btn_send.pack(side="right")
        self.btn_save = self._small_button(
            save, "Сохранить…", self.export_file,
            accent=not self._embedded)
        self.btn_save.pack(side="right", padx=(0, 8 if self._embedded else 0))
        self.status = tk.Label(save, text="", bg=PANEL, fg=MUTED,
                               font=("Segoe UI", 8))
        self.status.pack(side="right", padx=(0, 12))

    def _outline_button(self, parent: tk.Misc, text: str, command,
                        width: int = 92) -> tk.Frame:
        holder = tk.Frame(parent, bg=BORDER, padx=1, pady=1,
                          width=width, height=28)
        holder.pack_propagate(False)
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
    # файлы
    # ------------------------------------------------------------------
    def choose_media(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.top, title="Выберите видео или аудио",
            filetypes=[
                ("Видео и аудио", "*.mp4 *.mkv *.mov *.avi *.webm *.mts *.ts "
                                  "*.mp3 *.wav *.m4a *.flac *.ogg *.opus"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.load_media(Path(path))

    def load_media(self, path: Path) -> None:
        self._stop_playback()
        self._stop_audio_animation()
        self._audio_player.stop()
        self.media_path = path
        self.media_label.configure(text=path.name)
        self._media_token += 1
        token = self._media_token
        self._audio_ready = False
        self._audio_path = None
        self._audio_error = None
        self._want_play = False
        self._current = 0.0
        self._last_frame = None
        self._photo = None
        self.preview_canvas.delete("all")
        self._paint_placeholder("Загрузка файла…")
        self.preview_info.configure(text="")
        self.time_label.configure(text="00:00 / 00:00")
        self.seek_bar.set_progress(0.0)
        self.seek_bar.set_enabled(False)
        self.status.configure(text="")
        try:
            info = media.probe_media(path)
        except Exception as exc:                      # noqa: BLE001
            messagebox.showerror(
                "WhoSaid",
                wrap_message(f"Не удалось прочитать файл:\n{exc}"),
                parent=self.top)
            return
        self.media_info = info
        if not self._embedded:
            self.top.title(f"WhoSaid — медиа редактор: {path.name}")
        self.preview_info.configure(text=self._info_text(info))
        self._audio_ready = not info.has_audio
        if info.has_audio:
            self.media_status.configure(text="Готовлю звук…")
            threading.Thread(target=self._prepare_audio,
                             args=(path, token), daemon=True).start()
        else:
            self.media_status.configure(text="Звука в файле нет")
        if info.has_video:
            self._stop_audio_animation()
            self._request_frame(0.0)
        elif info.has_audio:
            self._paint_audio_preview()
            self._start_audio_animation()
        else:
            self._paint_placeholder("В файле нет видео и звука")
        self._update_time_ui()
        self._update_controls()
        self._mark_active_cue(self._current)
        if not self.cues:
            candidate = subs.find_subtitle_for(path)
            if candidate is not None:
                self.load_subtitles(candidate, quiet=True)
            else:
                self.media_status.configure(text="Субтитры не найдены")

    def choose_subtitle(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.top, title="Выберите субтитры",
            filetypes=[("Субтитры", "*.srt *.vtt *.sbv"), ("Все файлы", "*.*")],
        )
        if path:
            self.load_subtitles(Path(path))

    def load_subtitles(self, path: Path, quiet: bool = False) -> None:
        try:
            cues = subs.parse_subtitles(path)
        except Exception as exc:                      # noqa: BLE001
            if not quiet:
                messagebox.showerror(
                    "WhoSaid", wrap_message(str(exc)), parent=self.top)
            return
        self.subtitle_path = path
        self.transcript_name = None
        self.subtitle_label.configure(text=f"Субтитры: {path.name} · {len(cues)} репл.")
        self.cues = cues
        self._populate_cues()
        self._refresh_speakers()
        self._update_export_state()
        self.media_status.configure(text=f"Загружено субтитров: {len(cues)}")

    def load_transcript(self, cues: list[subs.Cue],
                        name: str | None = None,
                        media_path: str | Path | None = None) -> bool:
        """Загрузить расшифровку WhoSaid (с временем и говорящими)."""
        self._commit_edit()
        self._apply_speaker_names()
        if self.dirty and self.cues:
            if not messagebox.askyesno(
                "WhoSaid",
                "В медиа редакторе есть несохранённые изменения. "
                "Заменить текст новой расшифровкой?",
                parent=self.top,
            ):
                return False
        if self.text_window is not None:
            try:
                if self.text_window.top.winfo_exists():
                    self.text_window.close()
                    if self.text_window.top.winfo_exists():
                        return False
            except tk.TclError:
                pass
        self._stop_playback()
        self.cues = list(cues)
        self.transcript_name = name
        self.subtitle_path = None
        if name:
            self.subtitle_label.configure(
                text=f"Расшифровка: {name} · {len(self.cues)} репл.")
        else:
            self.subtitle_label.configure(
                text=f"Расшифровка WhoSaid · {len(self.cues)} репл.")
        self._populate_cues()
        self._refresh_speakers()
        self._update_export_state()
        self.dirty = False
        self.media_status.configure(
            text=f"Расшифровка WhoSaid: {len(self.cues)} реплик")
        if media_path is not None:
            self.load_media(Path(media_path))
        elif not self._embedded:
            self.top.title(
                f"WhoSaid — медиа редактор: {name or 'расшифровка'}")
        return True

    def _populate_cues(self, keep_index: int | None = None) -> None:
        self._updating_list = True
        self.cue_list.configure(state="normal")
        self.cue_list.delete("1.0", "end")
        for index, cue in enumerate(self.cues):
            start = self.cue_list.index("end-1c")
            self.cue_list.insert(
                "end", self._cue_line(index, cue) + "\n",
                ("cue", self._cue_tag(index)))
            self._tag_list_doubts(index, start)
        self.cue_list.configure(state="disabled")
        self.count_label.configure(text=f"{len(self.cues)} реплик")
        self._doubt_pos = None
        self._update_doubt_count()
        self._active_index = None
        if self.cues:
            index = 0 if keep_index is None else max(
                0, min(len(self.cues) - 1, int(keep_index)))
            if keep_index is None:
                self.cue_list.yview_moveto(0.0)
            self._set_selected_cue(index)
            self.selected_index = index
            self._load_editor(index)
        else:
            self.selected_index = None
            self._set_editor("", 0, None)
        self._updating_list = False
        self._mark_active_cue(self._current)

    def _cue_tag(self, index: int) -> str:
        return f"cue{index}"

    # ------------------------------------------------------------------
    # сомнительные слова
    # ------------------------------------------------------------------
    @staticmethod
    def _cue_doubts(cue: subs.Cue) -> list:
        """Места сомнительных слов, если они ещё соответствуют тексту."""
        doubts = getattr(cue, "doubts", None) or []
        text = cue.text or ""
        return [d for d in doubts if 0 <= d[0] < d[1] <= len(text)]

    def _tag_list_doubts(self, index: int, line_start: str) -> None:
        cue = self.cues[index]
        doubts = self._cue_doubts(cue)
        # В списке текст показан одной строкой; места слов верны, только
        # если такое сжатие текст не изменило (у свежей расшифровки — так).
        if not doubts or _one_line(cue.text) != cue.text:
            return
        line = self._cue_line(index, cue)
        prefix = len(line) - len(_one_line(cue.text))
        for start, end, *_rest in doubts:
            self.cue_list.tag_add("doubt", f"{line_start}+{prefix + start}c",
                                  f"{line_start}+{prefix + end}c")

    def _tag_editor_doubts(self, cue: subs.Cue | None) -> None:
        self.editor.tag_remove("doubt", "1.0", "end")
        self.editor.tag_remove("doubt_current", "1.0", "end")
        if cue is None:
            return
        for start, end, *_rest in self._cue_doubts(cue):
            self.editor.tag_add("doubt", f"1.0+{start}c", f"1.0+{end}c")

    def _doubt_list(self) -> list[tuple[int, int]]:
        return [(ci, si) for ci, cue in enumerate(self.cues)
                for si, _d in enumerate(self._cue_doubts(cue))]

    def _update_doubt_count(self) -> None:
        total = len(self._doubt_list())
        if total:
            self.doubt_label.configure(text=f"Сомнительных слов: {total}")
            if not self.doubt_button.winfo_manager():
                self.doubt_button.pack(side="right", padx=(0, 10))
                self.doubt_label.pack(side="right", padx=(0, 6))
        else:
            self.doubt_button.pack_forget()
            self.doubt_label.pack_forget()

    def next_doubt(self) -> None:
        """Перейти к следующему сомнительному слову и перемотать к нему."""
        if self._updating_list or self._diarizing:
            return
        self._commit_edit()
        items = self._doubt_list()
        if not items:
            self._update_doubt_count()
            return
        current = self._doubt_pos
        # Пользователь сам выбрал другую реплику — идём от неё, а не от
        # прошлого места перехода.
        if (self.selected_index is not None
                and (current is None or current[0] != self.selected_index)):
            current = (self.selected_index, -1)
        target = next((item for item in items
                       if current is None or item > current), items[0])
        cue_index, word_index = target
        cue = self.cues[cue_index]
        if cue_index != self.selected_index:
            self.selected_index = cue_index
            self._load_editor(cue_index)
            self._set_selected_cue(cue_index)
        start, end, *rest = self._cue_doubts(cue)[word_index]
        self.editor.tag_remove("doubt_current", "1.0", "end")
        self.editor.tag_add("doubt_current", f"1.0+{start}c", f"1.0+{end}c")
        self.editor.see(f"1.0+{start}c")
        self._doubt_pos = target
        # Чуть раньше слова, чтобы его было слышно целиком.
        word_time = float(rest[0]) if rest else cue.start
        self._seek_to(max(cue.start, word_time - 0.3))
        self.doubt_label.configure(
            text=f"Сомнительных слов: {len(items)} · "
                 f"{items.index(target) + 1}-е")

    def _cue_line(self, index: int, cue: subs.Cue) -> str:
        text = _one_line(cue.text)
        speaker = f"{cue.speaker}: " if cue.speaker else ""
        return (f"{index + 1:03d}  {subs.format_clock(cue.start)}  "
                f"{speaker}{text}")

    def _refresh_speakers(self) -> None:
        for child in self.speaker_frame.winfo_children():
            child.destroy()
        self._speaker_rows = []
        labels: list[str] = []
        for cue in self.cues:
            if cue.speaker and cue.speaker not in labels:
                labels.append(cue.speaker)
        if not labels:
            self.speaker_hint.configure(
                text="В этом файле подписей говорящих нет. Разметка "
                     "участников делается при расшифровке на вкладке "
                     "«Главная».")
            return
        self.speaker_hint.configure(
            text="Программа определила участников так; впишите настоящие "
                 "имена — они заменят подписи во всех репликах.")
        for index, label in enumerate(labels):
            row, column = divmod(index, 2)
            label_widget = tk.Label(
                self.speaker_frame, text=label, bg=PANEL, fg=TEXT,
                font=("Segoe UI", 9), anchor="w", cursor="hand2")
            label_widget.grid(
                row=row, column=column * 2, sticky="w", padx=(0, 5), pady=2)
            variable = tk.StringVar(value=label)
            entry = tk.Entry(
                self.speaker_frame, textvariable=variable, bg=PANEL2, fg=TEXT,
                insertbackground=TEXT, relief="flat", bd=0,
                font=("Segoe UI", 9), width=22, highlightthickness=1,
                highlightbackground=BORDER, highlightcolor=ACCENT,
            )
            entry.grid(row=row, column=column * 2 + 1, sticky="ew",
                       padx=(0, 18), pady=2)
            label_widget.bind(
                "<Button-1>",
                lambda _e, target=entry: self._focus_speaker_entry(target),
            )
            entry.bind(
                "<Button-1>",
                lambda event, target=entry, default=label:
                    self._speaker_entry_click(event, target, default),
                add="+",
            )
            entry.bind("<FocusOut>", self._apply_speaker_names)
            entry.bind("<Return>", self._apply_speaker_names)
            self.speaker_frame.columnconfigure(column * 2 + 1, weight=1)
            self._speaker_rows.append([label, variable, entry])

    def _focus_speaker_entry(self, entry: tk.Entry):
        """Клик по подписи ставит фокус в поле имени и выделяет его."""
        entry.focus_set()
        entry.selection_range(0, "end")
        return "break"

    def _speaker_entry_click(self, _event, entry: tk.Entry, label: str):
        # После обычного клика: если в поле ещё стандартная подпись,
        # выделяем её, чтобы Ctrl+V сразу заменял «Участник 1» целиком.
        self.top.after_idle(
            lambda: self._select_default_speaker(entry, label))

    def _select_default_speaker(self, entry: tk.Entry, label: str) -> None:
        try:
            if entry.winfo_exists() and entry.get().strip() == label:
                entry.selection_range(0, "end")
        except tk.TclError:
            pass

    def start_diarize(self) -> None:
        if self._diarizing:
            return
        if not self.cues:
            messagebox.showinfo(
                "WhoSaid",
                "Сначала загрузите расшифровку или субтитры.",
                parent=self.top)
            return
        if self.media_path is None or not self.media_path.is_file():
            messagebox.showinfo(
                "WhoSaid",
                "Для определения говорящих по звуку нужно видео или аудио. "
                "Откройте его на вкладке «Главная».",
                parent=self.top)
            return
        if any(cue.speaker for cue in self.cues):
            if not messagebox.askyesno(
                "WhoSaid",
                "Текст уже размечен по участникам. Переопределить говорящих "
                "по звуку? Текущие имена будут заменены.",
                parent=self.top,
            ):
                return
        self._commit_edit()
        number = 0
        cues = list(self.cues)
        media_path = self.media_path
        self._set_diarizing(True)
        self.status.configure(text="Определяю говорящих по звуку…")

        def worker() -> None:
            try:
                with tempfile.TemporaryDirectory(prefix="whosaid-voice-") as folder:
                    self.queue.put(("diar_progress", "Готовлю звук…", 0.0))
                    wav = core.extract_audio(
                        media_path, Path(folder) / "audio.wav")

                    def progress(message: str, fraction: float) -> None:
                        self.queue.put(("diar_progress", message, fraction))

                    diarization = core.diarize(
                        wav, num_speakers=number, progress=progress)
                    labelled = ai.assign_speakers(cues, diarization)
                if not labelled:
                    raise RuntimeError(
                        "Не удалось сопоставить голоса с субтитрами.")
                self.queue.put(("diar_done", labelled))
            except Exception as exc:                      # noqa: BLE001
                self.queue.put(("diar_error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _set_diarizing(self, busy: bool) -> None:
        self._diarizing = busy
        state = "disabled" if busy else "normal"
        if hasattr(self, "btn_send"):
            self.btn_send.configure(state=state)
        for _label, _variable, entry in self._speaker_rows:
            try:
                entry.configure(state=state)
            except tk.TclError:
                pass
        if busy or self.selected_index is None:
            self.editor.configure(state="disabled")
        else:
            self.editor.configure(state="normal")
        self._update_export_state()

    def _apply_speaker_names(self, _event=None) -> None:
        if not self._speaker_rows:
            return
        self._commit_edit()
        mapping: dict[str, str] = {}
        changed = False
        for row in self._speaker_rows:
            current, variable, _entry = row
            new = variable.get().strip() or current
            if new == current:
                variable.set(current)
            else:
                changed = True
            mapping[current] = new
        if not changed:
            return
        for cue in self.cues:
            if cue.speaker in mapping:
                cue.speaker = mapping[cue.speaker]
        for row in self._speaker_rows:
            row[0] = mapping.get(row[0], row[0])
        self._populate_cues(keep_index=self.selected_index)
        self._mark_dirty()

    def _info_text(self, info: media.MediaInfo) -> str:
        parts = [subs.format_clock(info.duration)]
        if info.has_video:
            parts.append(f"{info.width}×{info.height}")
        else:
            parts.append("аудио")
        parts.append("звук есть" if info.has_audio else "без звука")
        return " · ".join(parts)

    # ------------------------------------------------------------------
    # редактор текста
    # ------------------------------------------------------------------
    def _set_selected_cue(self, index: int) -> None:
        if index < 0 or index >= len(self.cues):
            return
        self.cue_list.tag_remove("selected", "1.0", "end")
        ranges = self.cue_list.tag_ranges(self._cue_tag(index))
        if ranges:
            self.cue_list.tag_add("selected", ranges[0], ranges[1])
            self.cue_list.see(ranges[0])

    def _cue_index_at(self, x: int, y: int) -> int | None:
        try:
            index = self.cue_list.index(f"@{x},{y}")
        except tk.TclError:
            return None
        for name in self.cue_list.tag_names(index):
            if name.startswith("cue") and name[3:].isdigit():
                return int(name[3:])
        return None

    def _on_cue_click(self, event):
        if self._updating_list or self._diarizing:
            return "break"
        index = self._cue_index_at(event.x, event.y)
        if index is None:
            return "break"
        if index == self.selected_index:
            self._seek_to(self.cues[index].start)
        else:
            self._commit_edit()
            self.selected_index = index
            self._load_editor(index)
            self._set_selected_cue(index)
            self._seek_to(self.cues[index].start)
        self.preview_canvas.focus_set()
        return "break"

    def _load_editor(self, index: int) -> None:
        if index < 0 or index >= len(self.cues):
            return
        cue = self.cues[index]
        self._set_editor(cue.text, index, cue)

    def _set_editor(self, text: str, index: int, cue: subs.Cue | None) -> None:
        self.editor.configure(state="normal")
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", text)
        self._tag_editor_doubts(cue)
        if cue is None:
            self.editor_label.configure(text="Выберите реплику")
            self.editor.configure(state="disabled")
        else:
            self.editor_label.configure(
                text=f"Реплика {index + 1}: {_ms_clock(cue.start)} — {_ms_clock(cue.end)}")
            self.editor.configure(state="normal")
        self.editor.see("1.0")

    def _schedule_edit(self, _event=None) -> None:
        if self._edit_after is not None:
            try:
                self.top.after_cancel(self._edit_after)
            except tk.TclError:
                pass
        self._edit_after = self.top.after(450, self._commit_edit)

    def _commit_edit(self, _event=None) -> None:
        self._edit_after = None
        if self.selected_index is None or self.selected_index >= len(self.cues):
            return
        index = self.selected_index
        text = self.editor.get("1.0", "end-1c")
        if self.cues[index].text == text:
            return
        self.cues[index].text = text
        # Реплику поправили — подсветку сомнительных слов в ней снимаем.
        if getattr(self.cues[index], "doubts", None):
            self.cues[index].doubts = []
            self._tag_editor_doubts(None)
            self._doubt_pos = None
            self._update_doubt_count()
        # Обновляем строку списка, не сбрасывая выделение.
        self._updating_list = True
        self._replace_cue_line(index)
        self._updating_list = False
        self._set_selected_cue(index)
        self._active_index = None
        self._mark_active_cue(self._current)
        self._mark_dirty()

    def _replace_cue_line(self, index: int) -> None:
        tag = self._cue_tag(index)
        ranges = self.cue_list.tag_ranges(tag)
        if not ranges:
            self._populate_cues(keep_index=index)
            return
        start, end = ranges[0], ranges[1]
        self.cue_list.configure(state="normal")
        self.cue_list.delete(start, end)
        self.cue_list.insert(
            start, self._cue_line(index, self.cues[index]) + "\n",
            ("cue", tag))
        self.cue_list.configure(state="disabled")

    def _mark_dirty(self) -> None:
        self.dirty = True
        name = (self.media_path.name if self.media_path
                else self.transcript_name or "медиа редактор")
        if not self._embedded:
            if not self.top.title().endswith("*"):
                self.top.title(f"WhoSaid — медиа редактор: {name} *")

    def _update_export_state(self) -> None:
        state = ("normal" if self.cues and not self._diarizing
                 else "disabled")
        self.btn_save.configure(state=state)
        self.combo_format.configure(
            state="readonly" if self.cues and not self._diarizing
            else "disabled")

    def export_file(self) -> None:
        self._commit_edit()
        if not self.cues:
            messagebox.showinfo("WhoSaid", "Сначала загрузите расшифровку или субтитры.",
                                parent=self.top)
            return
        label = self.var_format.get()
        kind, extension = FORMAT_CHOICES[label]
        stem = (self.media_path or self.subtitle_path)
        stem = stem.stem if stem else "субтитры"
        target = filedialog.asksaveasfilename(
            parent=self.top, title="Сохранить субтитры",
            defaultextension=extension,
            initialfile=f"{stem} (редакция){extension}",
            filetypes=[
                ("Субтитры SRT", "*.srt"), ("Субтитры VTT", "*.vtt"),
                ("Все файлы", "*.*"),
            ],
        )
        if not target:
            return
        target = Path(target)
        try:
            subs.export_file(target, kind, self.cues)
        except Exception as exc:                      # noqa: BLE001
            messagebox.showerror(
                "WhoSaid",
                wrap_message(f"Не удалось сохранить:\n{exc}"),
                parent=self.top)
            return
        self.dirty = False
        if not self._embedded:
            self.top.title(f"WhoSaid — медиа редактор: {stem}")
        self.media_status.configure(text=f"Сохранено: {target.name}")
        self.status.configure(text=f"Сохранено: {target.name}")

    # ------------------------------------------------------------------
    # предпросмотр медиа
    # ------------------------------------------------------------------
    def _prepare_audio(self, path: Path, token: int) -> None:
        try:
            wav = Path(self._temp.name) / f"audio-{token}.wav"
            media.extract_audio(path, wav)
            self.queue.put(("audio_ready", token, str(wav), None))
        except Exception as exc:                      # noqa: BLE001
            self.queue.put(("audio_ready", token, None, str(exc)))

    def _request_frame(self, at: float) -> None:
        if self.media_info is None or not self.media_info.has_video:
            return
        self._frame_token += 1
        token = self._frame_token
        path = self.media_path
        info = self.media_info
        threading.Thread(target=self._frame_worker, args=(path, at, info, token),
                         daemon=True).start()

    def _schedule_frame(self, at: float) -> None:
        if self._frame_after is not None:
            try:
                self.top.after_cancel(self._frame_after)
            except tk.TclError:
                pass
        self._frame_after = self.top.after(120, lambda: self._request_frame(at))

    def _frame_worker(self, path: Path, at: float, info: media.MediaInfo,
                      token: int) -> None:
        data = media.extract_frame(path, at, info)
        self.queue.put(("frame", token, data))

    def _on_audio_ready(self, token: int, path: str | None, error: str | None) -> None:
        if token != self._media_token:
            return
        self._audio_ready = True
        if path:
            self._audio_path = Path(path)
            self._audio_error = None
            self.media_status.configure(text="Звук готов")
        else:
            self._audio_path = None
            self._audio_error = error or "не удалось подготовить звук"
            if self.media_info is not None and not self.media_info.has_video:
                self.media_status.configure(text="Звук недоступен")
            else:
                self.media_status.configure(
                    text="Звук недоступен — видео без звука")
        if self._want_play:
            self._want_play = False
            self._start_playback()
        self._update_controls()

    def _show_frame(self, data: bytes | None) -> None:
        if not data:
            return
        info = self.media_info
        if info is None:
            return
        width, height = media.preview_size(info)
        try:
            image = Image.frombytes("RGB", (width, height), data)
        except Exception:                              # noqa: BLE001
            return
        self._last_frame = data
        self._photo = ImageTk.PhotoImage(image)
        self._paint_frame()

    def _paint_frame(self) -> None:
        canvas = self.preview_canvas
        if not canvas.winfo_exists():
            return
        if self._is_audio_only():
            self._paint_audio_preview()
            return
        canvas.delete("all")
        if self._photo is not None:
            width = max(1, canvas.winfo_width())
            height = max(1, canvas.winfo_height())
            canvas.create_image(width // 2, height // 2,
                                image=self._photo, anchor="center")
            return
        canvas.create_text(max(1, canvas.winfo_width()) // 2,
                           max(1, canvas.winfo_height()) // 2,
                           text="Видео не выбрано", fill=MUTED,
                           font=("Segoe UI", 11))

    def _is_audio_only(self) -> bool:
        info = self.media_info
        return bool(info is not None and info.has_audio and not info.has_video)

    @staticmethod
    def _short_name(name: str, limit: int = 68) -> str:
        return name if len(name) <= limit else name[:limit - 1] + "…"

    def _paint_audio_preview(self) -> None:
        canvas = self.preview_canvas
        if not canvas.winfo_exists():
            return
        canvas.delete("all")
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        if width < 80 or height < 80:
            return
        canvas.create_text(width // 2, 26, text="АУДИОФАЙЛ", fill=ACCENT,
                           font=("Segoe UI", 10, "bold"))
        name = self.media_path.name if self.media_path else ""
        canvas.create_text(width // 2, 48, text=self._short_name(name),
                           fill=MUTED, font=("Segoe UI", 8))

        bands, rows = 20, 14
        left, right, top, bottom = 44, 44, 78, 42
        plot_w = max(120, width - left - right)
        plot_h = max(60, height - top - bottom)
        cell_w = max(8, plot_w // bands)
        cell_h = max(4, plot_h // rows)
        x_start = (width - cell_w * bands) // 2
        y_start = top + max(0, (plot_h - cell_h * rows) // 2)

        for i in range(bands):
            x0 = x_start + i * cell_w
            for row in range(rows):
                y0 = y_start + (rows - row - 1) * cell_h
                canvas.create_rectangle(
                    x0 + 1, y0 + 1, x0 + cell_w - 2, y0 + cell_h - 2,
                    fill="#252a32", outline="")

        for i in range(bands):
            wave = 0.50 + 0.28 * math.sin(self._eq_phase + i * 0.46)
            jitter = 0.12 * math.sin(self._eq_phase * 2.4 + i * 1.7)
            if not self._playing:
                wave = 0.30 + 0.16 * math.sin(self._eq_phase * 0.8 + i * 0.35)
                jitter *= 0.4
            level = max(0.05, min(1.0, wave + jitter))
            lit = max(1, min(rows, int(round(level * rows))))
            x0 = x_start + i * cell_w
            for row in range(lit):
                y0 = y_start + (rows - row - 1) * cell_h
                canvas.create_rectangle(
                    x0 + 2, y0 + 2, x0 + cell_w - 3, y0 + cell_h - 3,
                    fill=ACCENT, outline="")

        for freq in (31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000):
            band = int(round(math.log2(freq / 31.0) * 2))
            x = x_start + (band + 0.5) * cell_w
            label = f"{freq // 1000}K" if freq >= 1000 else str(freq)
            canvas.create_text(x, height - 13, text=label, fill=MUTED,
                               font=("Segoe UI", 7))

        if self._audio_error:
            status = "Звук недоступен"
        elif not self._audio_ready:
            status = "Готовлю звук…"
        else:
            status = "Играет" if self._playing else "Аудио загружено"
        canvas.create_text(width // 2, height - 29, text=status, fill=MUTED,
                           font=("Segoe UI", 8))

    def _start_audio_animation(self) -> None:
        if self._eq_animating:
            return
        self._eq_animating = True
        self._eq_tick()

    def _stop_audio_animation(self) -> None:
        self._eq_animating = False
        if self._eq_after is not None:
            try:
                self.top.after_cancel(self._eq_after)
            except tk.TclError:
                pass
            self._eq_after = None

    def _eq_tick(self) -> None:
        self._eq_after = None
        if self._closed or not self._eq_animating:
            return
        self._eq_phase += 0.34 + (0.14 if self._playing else 0.0)
        if self._is_audio_only():
            self._paint_audio_preview()
        else:
            self._stop_audio_animation()
            return
        self._eq_after = self.top.after(80, self._eq_tick)

    def _paint_placeholder(self, text: str) -> None:
        self.preview_canvas.delete("all")
        self.preview_canvas.create_text(
            max(1, self.preview_canvas.winfo_width()) // 2,
            max(1, self.preview_canvas.winfo_height()) // 2,
            text=text, fill=MUTED, font=("Segoe UI", 11))

    def _toggle_play(self) -> None:
        if self.media_info is None or self.media_path is None:
            return
        self._commit_edit()
        if self._playing:
            self._pause_playback()
            return
        if self.media_info.has_audio and not self._audio_ready:
            self._want_play = True
            self.media_status.configure(text="Готовлю звук…")
            return
        self._start_playback()

    def _start_playback(self) -> None:
        if self.media_info is None or self.media_path is None:
            return
        self._stop_transport()
        duration = max(0.0, self.media_info.duration)
        if self._current >= duration - 0.05:
            self._current = 0.0
        self._play_start = self._current
        self._play_wall0 = time.monotonic()
        self._play_has_audio = False
        self._playing = True
        if self.media_info.has_audio and self._audio_path and self._audio_path.exists():
            try:
                self._audio_player.play(self._audio_path, self._current)
                self._play_has_audio = True
            except Exception as exc:                  # noqa: BLE001
                self.media_status.configure(text=f"Звук недоступен: {exc}")
                self._play_has_audio = False
        if self.media_info.has_video:
            self._decoder = media.FrameDecoder(
                self.media_path, self._current, self.media_info)
            if not self._decoder.start():
                self._decoder = None
        self._update_controls()
        self._play_after = self.top.after(30, self._tick_playback)

    def _transport_time(self) -> float:
        if self._play_has_audio:
            try:
                return float(self._audio_player.position())
            except Exception:                          # noqa: BLE001
                pass
        return self._play_start + max(0.0, time.monotonic() - self._play_wall0)

    def _tick_playback(self) -> None:
        self._play_after = None
        if not self._playing or self.media_info is None:
            return
        duration = max(0.0, self.media_info.duration)
        now = self._transport_time()
        if now >= duration - 0.03:
            self._finish_playback()
            return
        if self._decoder is not None:
            data = self._decoder.take(now)
            if data:
                self._show_frame(data)
        self._current = max(0.0, min(duration, now))
        self._update_time_ui()
        self._mark_active_cue(self._current)
        self._play_after = self.top.after(33, self._tick_playback)

    def _finish_playback(self) -> None:
        self._stop_transport()
        self._playing = False
        self._current = max(0.0, self.media_info.duration if self.media_info else 0.0)
        self._update_time_ui()
        self._update_controls()
        self._mark_active_cue(self._current)
        self._request_frame(self._current)

    def _pause_playback(self) -> None:
        if not self._playing:
            return
        position = self._transport_time()
        self._stop_transport()
        self._playing = False
        self._current = max(0.0, position)
        self._update_time_ui()
        self._update_controls()
        self._request_frame(self._current)

    def _stop_playback(self) -> None:
        self._want_play = False
        self._stop_transport()
        self._playing = False
        self._update_controls()

    def _stop_transport(self) -> None:
        if self._play_after is not None:
            try:
                self.top.after_cancel(self._play_after)
            except tk.TclError:
                pass
            self._play_after = None
        try:
            self._audio_player.stop()
        except Exception:                              # noqa: BLE001
            pass
        if self._decoder is not None:
            self._decoder.stop()
            self._decoder = None
        self._play_has_audio = False

    def _seek_to(self, at: float) -> None:
        self._stop_playback()
        duration = self.media_info.duration if self.media_info else 0.0
        self._current = max(0.0, min(duration, float(at)))
        self._update_time_ui()
        self._update_controls()
        self._mark_active_cue(self._current)
        if self.media_info and self.media_info.has_video:
            self._request_frame(self._current)

    def _step(self, delta: float) -> None:
        if self.media_info is None:
            return
        self._commit_edit()
        self._seek_to(self._current + delta)

    def _on_seek_bar(self, fraction: float) -> None:
        if self.media_info is None:
            return
        self._commit_edit()
        duration = max(0.0, self.media_info.duration)
        self._stop_playback()
        self._current = max(0.0, min(duration, fraction * duration))
        self._update_time_ui()
        self._update_controls()
        self._mark_active_cue(self._current)
        self._schedule_frame(self._current)

    def _update_time_ui(self) -> None:
        duration = max(0.0, self.media_info.duration if self.media_info else 0.0)
        self.time_label.configure(
            text=f"{subs.format_clock(self._current)} / {subs.format_clock(duration)}")
        self.seek_bar.set_progress(self._current / duration if duration > 0 else 0.0)

    def _update_controls(self) -> None:
        media_ok = self.media_info is not None
        self.seek_bar.set_enabled(media_ok and self.media_info.duration > 0.05)
        self.btn_play.configure(
            state="normal" if media_ok else "disabled",
            text="⏸ Пауза" if self._playing else "▶ Играть",
        )

    def _mark_active_cue(self, at: float) -> None:
        index = None
        for candidate, cue in enumerate(self.cues):
            if cue.start <= at < cue.end:
                index = candidate
                break
        if index == self._active_index:
            if index is not None and index < len(self.cues):
                ranges = self.cue_list.tag_ranges(self._cue_tag(index))
                if ranges:
                    self.cue_list.see(ranges[0])
            return
        self.cue_list.tag_remove("active", "1.0", "end")
        self._active_index = index
        if index is not None and index < len(self.cues):
            ranges = self.cue_list.tag_ranges(self._cue_tag(index))
            if ranges:
                self.cue_list.tag_add("active", ranges[0], ranges[1])
                self.cue_list.see(ranges[0])

    # ------------------------------------------------------------------
    # сообщения фоновых потоков
    # ------------------------------------------------------------------
    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "audio_ready":
                    _, token, path, error = item
                    self._on_audio_ready(token, path, error)
                elif kind == "frame":
                    _, token, data = item
                    if token == self._frame_token:
                        self._show_frame(data)
                elif kind == "diar_progress":
                    _, message, fraction = item
                    self.status.configure(
                        text=f"{message} {int(fraction * 100)} %")
                elif kind == "diar_done":
                    self._set_diarizing(False)
                    self.cues = item[1]
                    self._populate_cues(keep_index=self.selected_index)
                    self._refresh_speakers()
                    self._update_export_state()
                    self._mark_dirty()
                    count = len({
                        cue.speaker for cue in self.cues if cue.speaker
                    })
                    self.status.configure(
                        text=f"Голоса определены: участников {count}. "
                             "Впишите имена.")
                elif kind == "diar_error":
                    self._set_diarizing(False)
                    self._load_editor(self.selected_index)
                    self.status.configure(
                        text="Ошибка определения голосов.")
                    messagebox.showerror(
                        "WhoSaid", wrap_message(str(item[1])),
                        parent=self.top)
        except queue.Empty:
            pass
        try:
            self.top.after(100, self._poll)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # ИИ-текст
    # ------------------------------------------------------------------
    def open_text_window(self) -> None:
        self._commit_edit()
        self._apply_speaker_names()
        if not self.cues:
            messagebox.showinfo(
                "WhoSaid",
                "Сначала загрузите расшифровку или субтитры.",
                parent=self.top,
            )
            return
        if self._embedded and self._on_send is not None:
            self._on_send(self)
            return
        if self.text_window is not None:
            try:
                if self.text_window.top.winfo_exists():
                    self.text_window.close()
                    if self.text_window.top.winfo_exists():
                        return
            except tk.TclError:
                pass
        source_name = self.transcript_name or "Расшифровка"
        if self.media_path is not None:
            source_name = self.media_path.stem
        elif self.subtitle_path is not None:
            source_name = self.subtitle_path.stem
        self.text_window = TextWindow(
            self.top,
            media_path=self.media_path,
            cues=list(self.cues),
            source_name=source_name,
            model_store=self.model_store,
        )

    # ------------------------------------------------------------------
    # закрытие
    # ------------------------------------------------------------------
    def confirm_close(self) -> bool:
        self._commit_edit()
        if self.dirty and self.cues:
            if not messagebox.askyesno(
                "WhoSaid", "В медиа редакторе есть несохранённые изменения. "
                           "Закрыть его?",
                parent=self.top,
            ):
                return False
        return True

    def finish_close(self) -> None:
        self.dirty = False
        self._closed = True
        self._stop_playback()
        self._stop_audio_animation()
        try:
            self._audio_player.stop()
        except Exception:                              # noqa: BLE001
            pass
        try:
            self._temp.cleanup()
        except Exception:                              # noqa: BLE001
            pass
        if not self._embedded:
            try:
                self.top.destroy()
            except tk.TclError:
                pass

    def close(self) -> bool:
        if not self._embedded and self.text_window is not None:
            try:
                if self.text_window.top.winfo_exists():
                    self.text_window.close()
                    if self.text_window.top.winfo_exists():
                        return False
            except tk.TclError:
                pass
        if not self.confirm_close():
            return False
        self.finish_close()
        return True
