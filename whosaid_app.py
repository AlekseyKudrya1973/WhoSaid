# -*- coding: utf-8 -*-
"""WhoSaid — окно: забросить аудио/видео и получить текст по участникам.

Оформление и структура — в том же ключе, что KeyFlows/TransFormator:
градиентная шапка, карточки, оранжевая главная кнопка, полоса прогресса,
этапы и тёмная тема.
"""
from __future__ import annotations

import os
import queue
import multiprocessing
import sys
import tempfile
import threading
import time
import webbrowser
import ctypes
import ctypes.wintypes as wt
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from tkinterdnd2 import DND_FILES, TkinterDnD

import whosaid_ai as ai
import whosaid_core as core
import whosaid_models as models
import whosaid_subtitles as subs
import sysinfo
from whosaid_editor import EditorWindow
from whosaid_help import HELP_HEADERS, first_run_text, help_text, iter_links
from whosaid_model_window import ModelSettingsWindow
from whosaid_text_window import TextWindow
from whosaid_worker import run_job
from ui_theme import *
from ui_widgets import Card, Toggle, wrap_message

APP_VERSION = core.APP_VERSION

MODEL_CHOICES = {
    "Точная — large-v3-turbo": "large-v3-turbo",
    "Средняя — medium": "medium",
    "Быстрая — small": "small",
    "Очень быстрая — base": "base",
}
LANGUAGE_CHOICES = {
    "Авто": None,
    "Русский": "ru",
    "English": "en",
}
SPEAKER_CHOICES = {
    "Авто": 0,
    "2 участника": 2,
    "3 участника": 3,
    "4 участника": 4,
    "5 участников": 5,
    "6 участников": 6,
}
STAGES = ("Читаю файл", "Распознаю речь", "Определяю участников",
          "Собираю реплики")
STAGE_ACTIONS = {
    "Читаю файл": "чтение файла",
    "Распознаю речь": "распознавание речи",
    "Определяю участников": "определение участников",
    "Собираю реплики": "сборка реплик",
}
PLAN_TEXT = "чтение файла → распознавание речи → определение участников → сборка реплик"


class ProgressBar(tk.Canvas):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent, height=46, bg=PANEL, highlightthickness=0, bd=0)
        self.value = 0.0
        self.bind("<Configure>", lambda _e: self._draw())

    def set(self, value: float) -> None:
        self.value = max(0.0, min(1.0, float(value)))
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        width = max(1, self.winfo_width())
        height = max(1, self.winfo_height())
        self.create_rectangle(0, 0, width, height, fill="#2c323c", outline="")
        if self.value > 0:
            self.create_rectangle(0, 0, int(width * self.value), height,
                                  fill=ACCENT, outline="")
        self.create_text(width // 2, height // 2,
                         text=f"{self.value * 100:.0f} %",
                         fill=TEXT, font=("Segoe UI", 9, "bold"))


def _stop_process_tree(process: multiprocessing.Process) -> None:
    """Остановить рабочий процесс вместе с его ffmpeg.

    terminate() в Windows убивает только сам процесс Python: запущенный им
    ffmpeg доработал бы сиротой и держал бы временный WAV. taskkill /T
    убирает всё дерево; если его нет, остаётся обычный terminate/kill.
    """
    if not process.is_alive():
        return
    if sys.platform == "win32" and process.pid:
        import subprocess
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        process.join(timeout=3)
    if process.is_alive():
        process.terminate()
        process.join(timeout=3)
    if process.is_alive():
        process.kill()
        process.join(timeout=1)


class App:
    def __init__(self) -> None:
        try:
            core.cleanup_stale_temp()
        except Exception:                             # noqa: BLE001
            pass
        self._old_temp_env = {
            "TEMP": os.environ.get("TEMP"),
            "TMP": os.environ.get("TMP"),
        }
        self._old_tempdir = tempfile.tempdir
        self._temp_scope = tempfile.TemporaryDirectory(
            prefix="whosaid-session-")
        os.environ["TEMP"] = self._temp_scope.name
        os.environ["TMP"] = self._temp_scope.name
        tempfile.tempdir = self._temp_scope.name
        self.root = TkinterDnD.Tk()
        self.root.title("WhoSaid")
        self.root.configure(bg=BG_TOP)
        self.root.withdraw()
        self.root.geometry("1500x990+0+0")
        self.root.minsize(1200, 990)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.file_path: Path | None = None
        self.output_path: Path | None = None
        self.busy = False
        self.queue: queue.Queue = queue.Queue()
        self.process: multiprocessing.Process | None = None
        self.help_window: tk.Toplevel | None = None
        self.model_window: tk.Toplevel | None = None
        self.editor_window: EditorWindow | None = None
        self.text_window: TextWindow | None = None
        self.model_store = models.ModelStore()
        self.step_labels: dict[str, tk.Label] = {}
        self.stages_color = {"done": GREEN, "active": ACCENT, "wait": DIM}
        self.job_started_at: float | None = None
        self._elapsed_after_id: str | None = None
        self.device_choices = {"Авто": "auto", "CPU": "cpu"}
        if core.gpu_available():
            self.device_choices["GPU (CUDA)"] = "cuda"
        self.load = sysinfo.Load()
        self._gpu_load: float | None = None
        self._sys_summary: str | None = None
        self._gpu_busy = False
        self._sys_cpu_history: list[float] = []
        self._sys_gpu_history: list[float | None] = []
        self._result_cues: list[subs.Cue] = []
        self._result_media_path: Path | None = None

        self._build_style()
        self._build()
        self._enable_clipboard_paste()
        for sequence in ("<space>", "<Left>", "<Right>", "<F3>"):
            self.root.bind(sequence, self._on_media_hotkey, add="+")
        self.root.after(100, self._poll)
        threading.Thread(target=self._sysinfo_worker, daemon=True).start()
        self.root.after(800, self._tick_sysinfo)
        self.root.bind("<Configure>", lambda _e: self._place_sys_block(), add="+")
        self.topbar.bind("<Configure>", lambda _e: self._place_sys_block(), add="+")
        self.root.after_idle(self._place_sys_block)
        self._center_window()
        try:
            base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
            self.root.iconbitmap(str(base / "icon.ico"))
        except (tk.TclError, OSError):
            pass
        self.root.deiconify()
        self.root.after(900, self._maybe_show_first_run)
        if self.model_store.profile_unreadable:
            # Сразу сказать, что настройки не прочитались и не сохраняются, —
            # а не при первой попытке что-то изменить.
            self.root.after(1200, lambda: messagebox.showwarning(
                "WhoSaid", wrap_message(models.PROFILE_UNREADABLE)))

    def _center_window(self) -> None:
        try:
            self.root.geometry("1500x990+0+0")
            self.root.update_idletasks()
            user32 = ctypes.windll.user32
            hwnd = self.root.winfo_id()
            while True:
                parent = user32.GetParent(hwnd)
                if not parent:
                    break
                hwnd = parent
            outer = wt.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(outer)):
                return
            width, height = self.root.winfo_width(), self.root.winfo_height()
            frame_w = (outer.right - outer.left) - width
            frame_h = (outer.bottom - outer.top) - height
            work = wt.RECT()
            if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0):
                work = wt.RECT(0, 0, self.root.winfo_screenwidth(),
                               self.root.winfo_screenheight())
            max_w = max(1, (work.right - work.left) - frame_w)
            max_h = max(1, (work.bottom - work.top) - frame_h)
            if width > max_w or height > max_h:
                width = min(width, max_w)
                height = min(height, max_h)
                self.root.geometry(f"{width}x{height}")
                self.root.update_idletasks()
                width, height = self.root.winfo_width(), self.root.winfo_height()
            x = work.left + ((work.right - work.left) - (width + frame_w)) // 2
            y = work.top + ((work.bottom - work.top) - (height + frame_h)) // 2
            self.root.geometry(
                f"{width}x{height}+{max(work.left, x)}+{max(work.top, y)}")
        except (tk.TclError, OSError):
            pass

    # ------------------------------------------------------------------
    # вид
    # ------------------------------------------------------------------
    def _build_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "WhoSaid.TCombobox",
            fieldbackground=PANEL2, background=PANEL2, foreground=TEXT,
            arrowcolor=TEXT, bordercolor=BORDER, lightcolor=PANEL2,
            darkcolor=PANEL2, selectbackground=PANEL2, selectforeground=TEXT,
            padding=4,
        )
        style.map(
            "WhoSaid.TCombobox",
            fieldbackground=[("readonly", PANEL2)],
            foreground=[("readonly", TEXT)],
            selectbackground=[("readonly", PANEL2)],
            selectforeground=[("readonly", TEXT)],
        )
        style.configure(
            "Card.TCheckbutton", background=PANEL, foreground=TEXT,
            font=("Segoe UI", 9), focuscolor=PANEL,
            indicatorcolor=PANEL2, indicatorbackground=PANEL2,
            indicatorforeground=ACCENT, indicatorrelief="flat",
        )
        style.map(
            "Card.TCheckbutton",
            background=[("active", PANEL)],
            indicatorcolor=[("selected", ACCENT), ("!selected", PANEL2)],
            indicatorbackground=[("selected", ACCENT), ("!selected", PANEL2)],
            foreground=[("disabled", DIM)],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=PANEL2, troughcolor=PANEL, arrowcolor=MUTED,
            bordercolor=PANEL, lightcolor=PANEL2, darkcolor=PANEL2,
            borderwidth=0,
        )
        style.map("Vertical.TScrollbar",
                  background=[("active", BORDER)], arrowcolor=[("active", TEXT)])
        style.configure(
            "TNotebook", background=BG_TOP, borderwidth=0,
            tabmargins=(0, 4, 0, 0), lightcolor=BG_TOP, darkcolor=BG_TOP,
        )
        style.configure(
            "TNotebook.Tab", font=("Segoe UI", 9), padding=(16, 7),
            background=PANEL2, foreground=MUTED, borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", ACCENT), ("active", ACCENT_HOVER),
                        ("!selected", PANEL2)],
            foreground=[("selected", "#ffffff"), ("active", "#ffffff"),
                        ("!selected", MUTED)],
            font=[("selected", ("Segoe UI", 11, "bold")),
                  ("!selected", ("Segoe UI", 9))],
        )
        style.layout("WhoSaid.TNotebook",
                     [("Notebook.client", {"sticky": "nswe"})])
        style.configure("WhoSaid.TNotebook", background=BG_BOTTOM,
                        borderwidth=0)

    def _build(self) -> None:
        # фон с плавным градиентом, как в KeyFlows
        self.bg = tk.Canvas(self.root, highlightthickness=0, bg=BG_TOP)
        self.bg.place(x=0, y=0, relwidth=1, relheight=1)
        self.bg.bind("<Configure>", self._draw_background)

        # справочные кнопки справа
        self.topbar = tk.Frame(self.root, bg=BG_TOP)
        self.topbar.place(relx=1.0, x=-18, y=16, anchor="ne")
        self.topbar_row = tk.Frame(self.topbar, bg=BG_TOP)
        self.topbar_row.pack(side="top", anchor="e")
        self.btn_help = self._outline_button(
            self.topbar_row, "Справка", self.show_help)
        self.btn_help.master.pack(side="left", padx=(0, 8))
        self.btn_exit = self._outline_button(
            self.topbar_row, "Выход", self.close)
        self.btn_exit.master.pack(side="left")
        row_width = (int(self.btn_help.master.cget("width")) + 8
                     + int(self.btn_exit.master.cget("width")))
        self.btn_models = self._outline_button(
            self.topbar, "Добавить модель", self.open_model_settings,
            width=row_width)
        self.btn_models.master.pack(side="top", anchor="e", pady=(8, 0))

        # sysinfo: машина, загрузка ЦП и ГП — как в KeyFlows
        self.sys_block = tk.Frame(self.root, bg=BG_TOP)
        self.sys_label = tk.Label(self.sys_block, text="опрашиваю компьютер…",
                                  bg=BG_TOP, fg=MUTED, font=("Segoe UI", 8),
                                  anchor="e")
        self.sys_label.pack(side="top", anchor="e")
        self.sys_row = tk.Frame(self.sys_block, bg=BG_TOP)
        self.sys_row.pack(side="top", fill="x", pady=(2, 0))
        self.cpu_load_label = tk.Label(self.sys_row, text="ЦП 0%", bg=BG_TOP,
                                       fg=ACCENT, font=("Segoe UI", 8), anchor="w",
                                       width=8)
        self.cpu_load_label.pack(side="left")
        self.gpu_load_label = tk.Label(self.sys_row, text="ГП —", bg=BG_TOP,
                                       fg=BLUE, font=("Segoe UI", 8), anchor="w",
                                       width=8)
        self.gpu_load_label.pack(side="left", padx=(8, 0))
        self.sys_graph = tk.Canvas(self.sys_row, width=180, height=24,
                                   bg=PANEL2, highlightthickness=0)
        self.busy_label = tk.Label(self.sys_row, text="○ свободно", bg=BG_TOP,
                                   fg=MUTED, font=("Segoe UI", 8), width=10,
                                   anchor="e")
        self.busy_label.pack(side="right")
        self.sys_graph.pack(side="left", fill="x", expand=True, padx=(10, 10))

        # вкладки: главная, медиа редактор, текстовый редактор
        self.notebook = tk.Frame(self.root, bg=BG_BOTTOM)
        self.notebook.place(x=0, y=171, relwidth=1.0, relheight=1.0, height=-171)
        self.main_tab = tk.Frame(self.notebook, bg=BG_BOTTOM)
        self.editor_tab = tk.Frame(self.notebook, bg=BG_BOTTOM)
        self.text_tab = tk.Frame(self.notebook, bg=BG_BOTTOM)
        self.current_tab = self.main_tab
        self.main_tab.pack(fill="both", expand=True)

        # отдельная полоса вкладок: активная вкладка крупнее и жирнее
        self.tabbar = tk.Frame(self.root, bg=BG_TOP)
        self.tabbar.place(x=18, y=132, relwidth=1.0, width=-36, height=39)
        self.tab_buttons: dict[tk.Misc, tk.Button] = {}
        for index, (page, label) in enumerate((
                (self.main_tab, "Главная"),
                (self.editor_tab, "Медиа редактор"),
                (self.text_tab, "Текстовый редактор"))):
            holder = tk.Frame(self.tabbar, bg=BORDER, padx=1, pady=1)
            holder.pack(side="left", anchor="s", padx=(0, 4))
            button = tk.Button(
                holder, text=label,
                command=lambda p=page: self._select_tab(p),
                relief="flat", bd=0, highlightthickness=0,
                bg=PANEL2, fg=MUTED,
                activebackground=ACCENT_HOVER,
                activeforeground="#ffffff",
                font=("Segoe UI", 9), padx=10, pady=4, cursor="hand2",
            )
            button.pack(fill="both", expand=True)
            self.tab_buttons[page] = button
        self._update_tab_sizes()

        # верх: зона перетаскивания + карточка выбранного файла
        top = tk.Frame(self.main_tab, bg=BG_BOTTOM)
        top.pack(fill="x", padx=18, pady=(12, 10))
        top.columnconfigure(0, weight=3)
        top.columnconfigure(1, weight=2, minsize=360)
        top.rowconfigure(0, weight=1)

        self.drop = tk.Canvas(top, height=124, bg=PANEL, highlightthickness=0,
                              cursor="hand2")
        self.drop.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.drop.bind("<Configure>", lambda _e: self._draw_drop())
        self.drop.bind("<Button-1>", lambda _e: self.choose_file())
        self.drop.drop_target_register(DND_FILES)
        self.drop.dnd_bind("<<Drop>>", self._on_drop)

        file_card = Card(top)
        file_card.grid(row=0, column=1, sticky="nsew")
        inner = tk.Frame(file_card, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=12, pady=10)
        tk.Label(inner, text="Файл", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.file_label = tk.Label(
            inner, text="Файл не выбран", bg=PANEL, fg=TEXT,
            font=("Segoe UI", 10), anchor="w", justify="left", wraplength=330,
        )
        self.file_label.pack(anchor="w", fill="x", pady=(4, 2))
        self.file_status = tk.Label(
            inner, text="Перетащите файл или нажмите «Выбрать»", bg=PANEL,
            fg=MUTED, font=("Segoe UI", 8), anchor="w", justify="left",
            wraplength=330,
        )
        self.file_status.pack(anchor="w", fill="x")
        buttons = tk.Frame(inner, bg=PANEL)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        self.btn_choose = self._small_button(buttons, "Выбрать файл",
                                             self.choose_file)
        self.btn_choose.pack(side="left")
        self.btn_clear = self._small_button(buttons, "Убрать", self.clear_file)
        self.btn_clear.pack(side="left", padx=(8, 0))
        self.btn_clear.configure(state="disabled")

        # настройки
        options_card = Card(self.main_tab)
        options_card.pack(fill="x", padx=18, pady=(0, 8))
        options = tk.Frame(options_card, bg=PANEL)
        options.pack(fill="x", padx=14, pady=12)
        self.var_model = tk.StringVar(value=list(MODEL_CHOICES)[0])
        self.var_language = tk.StringVar(value="Русский")
        self.var_speakers = tk.StringVar(value="Авто")
        self.var_device = tk.StringVar(
            value="GPU (CUDA)" if "GPU (CUDA)" in self.device_choices
            else "Авто")
        self.var_time = tk.BooleanVar(value=True)
        self._combo(options, "Модель", self.var_model,
                    list(MODEL_CHOICES), 25).pack(side="left", padx=(0, 18))
        self._combo(options, "Язык", self.var_language,
                    list(LANGUAGE_CHOICES), 10).pack(side="left", padx=(0, 18))
        self._combo(options, "Участники", self.var_speakers,
                    list(SPEAKER_CHOICES), 14).pack(side="left", padx=(0, 18))
        self._combo(options, "Устройство", self.var_device,
                    list(self.device_choices), 12).pack(side="left", padx=(0, 18))
        self.toggle_time = Toggle(options, "Метки времени", self.var_time)
        self.toggle_time.pack(side="left", pady=(14, 0))

        # этапы
        self.steps_card = Card(self.main_tab)
        steps_inner = tk.Frame(self.steps_card, bg=PANEL)
        steps_inner.pack(fill="x", padx=14, pady=10)
        steps_head = tk.Frame(steps_inner, bg=PANEL)
        steps_head.pack(fill="x")
        tk.Label(steps_head, text="Этапы", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        self.elapsed_label = tk.Label(steps_head, text="", bg=PANEL,
                                      fg=MUTED, font=("Segoe UI", 8))
        self.elapsed_label.pack(side="right")
        self.steps_frame = tk.Frame(steps_inner, bg=PANEL)
        self.steps_frame.pack(anchor="w", pady=(2, 0))
        self.stage_info = tk.Label(
            steps_inner, text="", bg=PANEL, fg=MUTED,
            font=("Segoe UI", 8), anchor="w", justify="left",
            wraplength=920,
        )
        self.stage_info.pack(anchor="w", fill="x", pady=(4, 0))
        self._make_steps()

        # результат
        self.result_card = Card(self.main_tab)
        result_inner = tk.Frame(self.result_card, bg=PANEL)
        result_inner.pack(fill="both", expand=True, padx=14, pady=12)
        head = tk.Frame(result_inner, bg=PANEL)
        head.pack(fill="x")
        tk.Label(head, text="Расшифровка", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        self.status = tk.Label(head, text="Файл не выбран", bg=PANEL,
                               fg=MUTED, font=("Segoe UI", 8), anchor="e")
        self.status.pack(side="right")

        text_box = tk.Frame(result_inner, bg=PANEL)
        text_box.pack(fill="both", expand=True, pady=(8, 0))
        self.text = tk.Text(
            text_box, bg=PANEL2, fg=TEXT, insertbackground=TEXT, relief="flat",
            bd=0, wrap="word", font=("Segoe UI", 10), padx=10, pady=8,
            state="disabled", highlightthickness=0,
        )
        scroll = ttk.Scrollbar(text_box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self._set_text("Здесь появится расшифровка.", muted=True)

        # нижняя панель: главная кнопка и полоса прогресса
        bottom = Card(self.main_tab)
        self.bottom_card = bottom
        bottom.pack_propagate(False)
        bottom.configure(height=72)
        bottom.pack(side="bottom", fill="x", padx=18, pady=(0, 10))
        row = tk.Frame(bottom, bg=PANEL)
        row.pack(fill="x", padx=12, pady=12)
        go_width = tkfont.Font(family="Segoe UI", size=11, weight="bold").measure(
            "Расшифровать") + 54
        holder = tk.Frame(row, bg=PANEL, height=46, width=go_width)
        holder.pack(side="left")
        holder.pack_propagate(False)
        self.btn_go = tk.Button(
            holder, text="Расшифровать", command=self.on_go, bg=ACCENT,
            fg="#16181c", activebackground=ACCENT_HOVER, activeforeground="#16181c",
            relief="flat", bd=0, font=("Segoe UI", 11, "bold"), padx=0, pady=0,
            cursor="hand2", highlightthickness=0,
        )
        self.btn_go.pack(fill="both", expand=True)
        self.progress = ProgressBar(row)
        self.progress.pack(side="left", fill="x", expand=True, padx=(14, 0))

        # результат растягивается на всё свободное место над нижней панелью
        self.result_card.pack(fill="both", expand=True, padx=18, pady=(0, 8))

    def _draw_background(self, _event=None) -> None:
        c = self.bg
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        if width < 10 or height < 10:
            return
        top = tuple(int(BG_TOP[i:i + 2], 16) for i in (1, 3, 5))
        bottom = tuple(int(BG_BOTTOM[i:i + 2], 16) for i in (1, 3, 5))
        for y in range(height):
            t = y / max(1, height - 1)
            color = "#%02x%02x%02x" % tuple(
                int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
            c.create_line(0, y, width, y, fill=color)
        c.create_text(20, 34, text="WhoSaid", anchor="w", fill=TEXT,
                      font=("Segoe UI", 22, "bold"))
        c.create_text(20, 68, text="Речь в текст — с разбивкой по участникам",
                      anchor="w", fill=MUTED, font=("Segoe UI", 9))

    def _draw_drop(self) -> None:
        c = self.drop
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        c.create_rectangle(2, 2, width - 2, height - 2, outline=BORDER,
                           dash=(6, 4), width=2)
        c.create_text(width / 2, height / 2 - 10,
                      text="Перетащите сюда аудио или видео",
                      fill=TEXT, font=("Segoe UI", 12))
        c.create_text(width / 2, height / 2 + 12,
                      text="MP3, WAV, M4A, FLAC · MP4, MOV, MTS, MKV",
                      fill=MUTED, font=("Segoe UI", 9))

    # ------------------------------------------------------------------
    # sysinfo: машина и загрузка ЦП/ГП
    # ------------------------------------------------------------------
    def _sysinfo_worker(self) -> None:
        try:
            self._sys_summary = sysinfo.summary()
        except Exception as exc:                       # noqa: BLE001
            self._sys_summary = f"сведения о компьютере не прочитались: {exc}"

    def _tick_sysinfo(self) -> None:
        summary = getattr(self, "_sys_summary", None)
        if summary:
            self.sys_label.configure(text=summary)
        cpu = self.load.cpu() if getattr(self, "load", None) else 0.0
        gpu = self._gpu_load
        self.cpu_load_label.configure(text=f"ЦП {cpu:.0f}%")
        self.gpu_load_label.configure(
            text=f"ГП {gpu:.0f}%" if gpu is not None else "ГП —")
        self._sys_cpu_history.append(cpu)
        self._sys_gpu_history.append(gpu)
        self._sys_cpu_history = self._sys_cpu_history[-60:]
        self._sys_gpu_history = self._sys_gpu_history[-60:]
        self._draw_sys_graph()
        self._place_sys_block()
        if not self._gpu_busy:
            self._gpu_busy = True
            threading.Thread(target=self._gpu_worker, daemon=True).start()
        self.root.after(2000, self._tick_sysinfo)

    def _gpu_worker(self) -> None:
        try:
            self._gpu_load = sysinfo.Load.gpu()
        except Exception:                              # noqa: BLE001
            self._gpu_load = None
        self._gpu_busy = False

    def _place_sys_block(self) -> None:
        block = getattr(self, "sys_block", None)
        if block is None:
            return
        try:
            width = max(block.winfo_reqwidth(), 1)
            bar = getattr(self, "topbar", None)
            bar_width = 0
            if bar is not None:
                bar_width = max(bar.winfo_width(), bar.winfo_reqwidth())
            x = self.root.winfo_width() - 18 - bar_width - 16 - width
            if x < 420:
                block.place_forget()
                return
            block.place(x=x, y=6)
        except tk.TclError:
            pass

    def _enable_clipboard_paste(self) -> None:
        for class_name in ("Entry", "Text", "TEntry", "TCombobox",
                           "TSpinbox", "Spinbox"):
            for sequence in ("<Control-v>", "<Control-Cyrillic_em>"):
                try:
                    self.root.bind_class(class_name, sequence, self._paste_into)
                except tk.TclError:
                    pass
        try:
            self.root.bind_all("<Control-KeyPress>", self._paste_into, add="+")
        except tk.TclError:
            pass

    def _paste_into(self, event):
        if (event.keycode != 86
                and str(event.keysym).lower() not in ("v", "cyrillic_em")):
            return None
        widget = event.widget
        if not isinstance(widget, (tk.Entry, tk.Text, tk.Spinbox,
                                   ttk.Entry, ttk.Combobox, ttk.Spinbox)):
            return None
        try:
            if isinstance(widget, ttk.Widget):
                if widget.instate(["disabled"]) or widget.instate(["readonly"]):
                    return "break"
            elif str(widget.cget("state")) in ("disabled", "readonly"):
                return "break"
            text = self.root.clipboard_get()
        except tk.TclError:
            return "break"
        if not text:
            return "break"
        if not isinstance(widget, tk.Text):
            text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        try:
            if isinstance(widget, tk.Text):
                selected = widget.tag_ranges("sel")
                if selected:
                    widget.delete(selected[0], selected[1])
                widget.insert("insert", text)
            else:
                if widget.selection_present():
                    widget.delete("sel.first", "sel.last")
                widget.insert("insert", text)
        except tk.TclError:
            pass
        return "break"

    def _on_media_hotkey(self, event):
        try:
            if self.current_tab is not self.editor_tab:
                return None
        except tk.TclError:
            return None
        editor = self.editor_window
        if editor is None:
            return None
        if event.keysym == "F3":
            # F3 ничего не печатает — работает и из поля правки реплики.
            editor.next_doubt()
            return "break"
        widget = event.widget
        if isinstance(widget, (tk.Entry, tk.Text, tk.Spinbox,
                               ttk.Entry, ttk.Combobox, ttk.Spinbox)):
            return None
        key = event.keysym
        if key == "space":
            if isinstance(widget, (tk.Button, ttk.Button,
                                   tk.Checkbutton, ttk.Checkbutton)):
                return None
            editor._toggle_play()
            return "break"
        if key == "Left":
            editor._step(-5.0)
            return "break"
        if key == "Right":
            editor._step(5.0)
            return "break"
        return None

    def _draw_sys_graph(self) -> None:
        canvas = getattr(self, "sys_graph", None)
        if canvas is None:
            return
        canvas.delete("all")
        width = max(canvas.winfo_width(), 20)
        height = max(canvas.winfo_height(), 8)
        for fraction in (0.25, 0.5, 0.75):
            y = 1 + (height - 2) * (1 - fraction)
            canvas.create_line(0, y, width, y, fill=BORDER)

        def line(values, color: str) -> None:
            points: list[float] = []
            denominator = max(2, len(values) - 1)
            for index, value in enumerate(values):
                if value is None:
                    if len(points) >= 4:
                        canvas.create_line(*points, fill=color, width=2)
                    points = []
                    continue
                x = 1 + (width - 2) * index / denominator
                y = 1 + (height - 2) * (
                    1 - max(0.0, min(100.0, float(value))) / 100.0)
                points.extend((x, y))
            if len(points) >= 4:
                canvas.create_line(*points, fill=color, width=2)

        line(self._sys_cpu_history, ACCENT)
        line(self._sys_gpu_history, BLUE)

    def _outline_button(self, parent: tk.Misc, text: str, command,
                        width: int = 92) -> tk.Button:
        holder = tk.Frame(parent, bg=BORDER, padx=1, pady=1, width=width, height=28)
        holder.pack_propagate(False)
        button = tk.Button(
            holder, text=text, command=command, relief="flat", bd=0,
            bg=BG_TOP, fg=TEXT, activebackground=PANEL2, activeforeground=TEXT,
            font=("Segoe UI", 9), padx=18, pady=4, cursor="hand2",
            highlightthickness=0,
        )
        button.pack(fill="both", expand=True)
        return button

    def _small_button(self, parent: tk.Misc, text: str, command) -> tk.Button:
        return tk.Button(
            parent, text=text, command=command, relief="flat", bd=0,
            bg=PANEL2, fg=TEXT, activebackground=BORDER, activeforeground=TEXT,
            font=("Segoe UI", 8), padx=10, pady=5, cursor="hand2",
            highlightthickness=0,
        )

    def _combo(self, parent: tk.Misc, title: str, variable: tk.StringVar,
               values: list[str], width: int) -> tk.Frame:
        box = tk.Frame(parent, bg=PANEL)
        tk.Label(box, text=title, bg=PANEL, fg=MUTED,
                 font=("Segoe UI", 8)).pack(anchor="w")
        combo = ttk.Combobox(box, textvariable=variable, values=values,
                             state="readonly", width=width,
                             font=("Segoe UI", 9), style="WhoSaid.TCombobox")
        combo.pack(anchor="w", pady=(2, 0))
        if not hasattr(self, "_combos"):
            self._combos = []
        self._combos.append(combo)
        return box

    # ------------------------------------------------------------------
    # этапы
    # ------------------------------------------------------------------
    def _make_steps(self) -> None:
        for index, name in enumerate(STAGES):
            if index:
                tk.Label(self.steps_frame, text="   ", bg=PANEL,
                         font=("Segoe UI", 8)).pack(side="left")
            label = tk.Label(self.steps_frame, text=f"· {name}", bg=PANEL,
                             fg=DIM, font=("Segoe UI", 8))
            label.pack(side="left")
            self.step_labels[name] = label

    def _ensure_steps_visible(self) -> None:
        if not self.steps_card.winfo_manager():
            self.steps_card.pack(fill="x", padx=18, pady=(0, 8),
                                 before=self.result_card)

    def _show_plan(self) -> None:
        """Показать план до запуска: что будет делаться."""
        self._ensure_steps_visible()
        for name in STAGES:
            label = self.step_labels.get(name)
            if label is not None:
                label.configure(text=f"· {name}", fg=DIM)
        self.elapsed_label.configure(text="")
        self.stage_info.configure(
            text="После нажатия «Расшифровать»: " + PLAN_TEXT)

    def _show_steps(self) -> None:
        self._ensure_steps_visible()
        self._update_steps(0.0)

    def _start_elapsed(self) -> None:
        self._stop_elapsed()
        self.job_started_at = time.monotonic()
        self.elapsed_label.configure(text="прошло 00:00")
        self._tick_elapsed()

    def _tick_elapsed(self) -> None:
        if not self.busy or self.job_started_at is None:
            return
        elapsed = time.monotonic() - self.job_started_at
        self.elapsed_label.configure(
            text=f"прошло {core.format_time(elapsed)}")
        self._elapsed_after_id = self.root.after(1000, self._tick_elapsed)

    def _stop_elapsed(self, prefix: str | None = None) -> None:
        if self._elapsed_after_id is not None:
            try:
                self.root.after_cancel(self._elapsed_after_id)
            except tk.TclError:
                pass
            self._elapsed_after_id = None
        if prefix and self.job_started_at is not None:
            elapsed = time.monotonic() - self.job_started_at
            self.elapsed_label.configure(
                text=f"{prefix} {core.format_time(elapsed)}")
        self.job_started_at = None

    def _update_steps(self, fraction: float) -> None:
        bounds = (0.05, 0.65, 0.95, 1.0)
        done: list[str] = []
        current: str | None = None
        upcoming: list[str] = []
        for name, end in zip(STAGES, bounds):
            if fraction >= end:
                done.append(name)
                text, color = f"✓ {name}", GREEN
            elif current is None:
                current = name
                text, color = f"● {name}", ACCENT
            else:
                upcoming.append(name)
                text, color = f"· {name}", DIM
            if name in self.step_labels:
                self.step_labels[name].configure(text=text, fg=color)
        if current is None:
            self.stage_info.configure(
                text="Сделано: " + ", ".join(STAGE_ACTIONS[n] for n in done)
                     + ". Все этапы выполнены.")
            return
        parts = []
        if done:
            parts.append("Сделано: " + ", ".join(STAGE_ACTIONS[n] for n in done))
        parts.append("Сейчас: " + STAGE_ACTIONS[current])
        if current == "Определяю участников":
            parts[-1] += " (на CPU это может занять несколько минут)"
        if upcoming:
            parts.append("Дальше: " + " → ".join(STAGE_ACTIONS[n] for n in upcoming))
        self.stage_info.configure(text=" · ".join(parts))

    def _finish_steps(self) -> None:
        for name in STAGES:
            label = self.step_labels.get(name)
            if label is not None:
                label.configure(text=f"✓ {name}", fg=GREEN)
        self.stage_info.configure(
            text="Сделано: " + ", ".join(STAGE_ACTIONS[n] for n in STAGES)
                 + ". Все этапы выполнены.")

    # ------------------------------------------------------------------
    # файл
    # ------------------------------------------------------------------
    def _on_drop(self, event) -> None:
        if self.busy:
            return
        try:
            paths = self.root.tk.splitlist(event.data)
        except tk.TclError:
            paths = [event.data]
        for raw in paths:
            candidate = Path(raw.strip("{}"))
            if candidate.is_file():
                self.set_file(candidate)
                return
        self.status.configure(text="Перетащите один файл, а не папку")

    def choose_file(self) -> None:
        if self.busy:
            return
        path = filedialog.askopenfilename(
            title="Выберите аудио или видео",
            filetypes=[
                ("Аудио и видео", "*.mp3 *.wav *.m4a *.flac *.ogg *.opus *.aac "
                                  "*.mp4 *.mkv *.mov *.avi *.webm *.ts *.mts"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            self.set_file(Path(path))

    def set_file(self, path: Path) -> None:
        if self.busy:
            return
        self.file_path = path
        self.output_path = None
        self._result_cues = []
        self._result_media_path = None
        self.file_label.configure(text=path.name)
        try:
            size = path.stat().st_size
            size_text = (f"{size / 1_000_000:.1f} МБ" if size >= 1_000_000
                         else f"{size / 1000:.0f} КБ")
        except OSError:
            size_text = ""
        self.file_status.configure(text=f"{size_text} · готов к расшифровке")
        self.btn_clear.configure(state="normal")
        self.status.configure(text="Файл выбран")
        self.progress.set(0)
        self._set_text("Здесь появится расшифровка.", muted=True)
        self._stop_elapsed()
        self._show_plan()
        self.root.title(f"WhoSaid — {path.name}")

    def clear_file(self) -> None:
        if self.busy:
            return
        self.file_path = None
        self.output_path = None
        self._result_cues = []
        self._result_media_path = None
        self.file_label.configure(text="Файл не выбран")
        self.file_status.configure(text="Перетащите файл или нажмите «Выбрать»")
        self.btn_clear.configure(state="disabled")
        self.status.configure(text="Файл не выбран")
        self.progress.set(0)
        self._set_text("Здесь появится расшифровка.", muted=True)
        self._stop_elapsed()
        if self.steps_card.winfo_manager():
            self.steps_card.pack_forget()
        self.root.title("WhoSaid")

    def _set_text(self, text: str, muted: bool = False) -> None:
        self.text.configure(state="normal", fg=MUTED if muted else TEXT)
        self.text.delete("1.0", "end")
        if text:
            self.text.insert("1.0", text)
        self.text.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.btn_choose.configure(state="disabled" if busy else "normal")
        self.btn_clear.configure(
            state="disabled" if busy or self.file_path is None else "normal")
        if busy:
            self.btn_go.configure(
                state="normal", text="Стоп", bg=STOP_COLOR, fg="#ffffff",
                activebackground=STOP_HOVER, activeforeground="#ffffff")
        else:
            self.btn_go.configure(
                state="normal", text="Расшифровать", bg=ACCENT, fg="#16181c",
                activebackground=ACCENT_HOVER, activeforeground="#16181c")
        for combo in getattr(self, "_combos", []):
            combo.configure(state="disabled" if busy else "readonly")
        if hasattr(self, "toggle_time"):
            self.toggle_time.set_enabled(not busy)
        if hasattr(self, "busy_label"):
            self.busy_label.configure(
                text="● работаю" if busy else "○ свободно",
                fg=ACCENT if busy else MUTED,
            )

    # ------------------------------------------------------------------
    # запуск
    # ------------------------------------------------------------------
    def on_go(self) -> None:
        if self.busy:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        if self.busy:
            return
        if self.file_path is None or not self.file_path.is_file():
            messagebox.showinfo("WhoSaid", "Сначала выберите аудио или видео.")
            return
        self._set_busy(True)
        self._show_steps()
        self._start_elapsed()
        self._result_cues = []
        self._result_media_path = None
        self.progress.set(0)
        self._set_text("Идёт расшифровка…", muted=True)
        self.output_path = None
        self.status.configure(text="Начинаю…")
        self.file_status.configure(text="Идёт расшифровка…")
        model = MODEL_CHOICES.get(self.var_model.get(), core.DEFAULT_MODEL)
        language = LANGUAGE_CHOICES.get(self.var_language.get())
        speakers = SPEAKER_CHOICES.get(self.var_speakers.get(), 0)
        device = self.device_choices.get(self.var_device.get(), "auto")
        # Счётчик «процесс мёртв» — только для этой задачи: тики прошлой
        # задачи (Стоп и сразу новый запуск) не должны его сокращать.
        self._dead_polls = 0
        try:
            context = multiprocessing.get_context("spawn")
            self.queue = context.Queue()
            self.process = context.Process(
                target=run_job,
                args=(str(self.file_path), model, language, speakers, device,
                      self.queue),
                daemon=True,
            )
            self.process.start()
        except Exception as exc:                      # noqa: BLE001
            # Не запустился — окно не должно остаться «занятым» без процесса.
            self.process = None
            self.queue = queue.Queue()
            self._stop_elapsed("остановлено за")
            self._set_busy(False)
            self.status.configure(text="Ошибка")
            self.file_status.configure(text="Ошибка")
            messagebox.showerror("WhoSaid", wrap_message(
                f"Не удалось запустить расшифровку:\n{exc}"))

    def stop(self) -> None:
        """Кнопка-переключатель: остановить текущий расчёт."""
        if not self.busy:
            return
        process = self.process
        if process is not None:
            _stop_process_tree(process)
            self.process = None
        self._dead_polls = 0
        # Всё, что процесс успел прислать, больше не должно попасть в окно.
        self.queue = queue.Queue()
        self._stop_elapsed("остановлено за")
        self.stage_info.configure(
            text="Остановлено пользователем. Этапы не завершены.")
        self._set_text("Расшифровка остановлена.", muted=True)
        self.status.configure(text="Остановлено")
        self.file_status.configure(text="Остановлено пользователем")
        self._set_busy(False)

    def _poll(self) -> None:
        try:
            self._drain_queue()
            self._check_worker_alive()
        except Exception as exc:                      # noqa: BLE001
            # Сбой обработки одного сообщения не должен останавливать опрос:
            # иначе окно больше никогда не увидит прогресс и результат.
            try:
                messagebox.showerror(
                    "WhoSaid", wrap_message(f"Внутренняя ошибка окна:\n{exc}"))
            except tk.TclError:
                pass
        finally:
            try:
                self.root.after(100, self._poll)
            except tk.TclError:
                pass        # окно уже закрыто — опрашивать некого

    def _check_worker_alive(self) -> None:
        """Рабочий процесс умер, не прислав ни результата, ни ошибки."""
        process = self.process
        if not self.busy or process is None or process.is_alive():
            self._dead_polls = 0
            return
        # Несколько тиков подряд: даём очереди дочитать последнее сообщение.
        self._dead_polls = getattr(self, "_dead_polls", 0) + 1
        if self._dead_polls < 3:
            return
        self._dead_polls = 0
        code = process.exitcode
        self.process = None
        self._stop_elapsed("остановлено за")
        self.stage_info.configure(
            text="Расчёт прервался аварийно. Этапы не завершены.")
        self._set_busy(False)
        self.status.configure(text="Ошибка")
        self.file_status.configure(text="Ошибка")
        messagebox.showerror("WhoSaid", wrap_message(
            "Процесс распознавания неожиданно завершился "
            f"(код {code}). Возможная причина — нехватка памяти или "
            "сбой GPU. Попробуйте выбрать CPU или модель поменьше."))

    def _drain_queue(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if not self.busy:
                    continue
                if kind == "progress":
                    _, message, fraction = item
                    self.status.configure(text=message)
                    self.progress.set(fraction)
                    self._update_steps(fraction)
                elif kind == "done":
                    result = item[1]
                    if self.process is not None:
                        self.process.join(timeout=1)
                    self.progress.set(1.0)
                    self._set_busy(False)
                    self._show_result(result)
                elif kind == "error":
                    if self.process is not None:
                        self.process.join(timeout=1)
                    self._stop_elapsed("остановлено за")
                    self.stage_info.configure(
                        text="Расчёт остановлен из-за ошибки. Этапы не завершены.")
                    self._set_busy(False)
                    self.status.configure(text="Ошибка")
                    self.file_status.configure(text="Ошибка")
                    messagebox.showerror("WhoSaid", wrap_message(str(item[1])))
        except queue.Empty:
            pass

    def _show_result(self, result: core.TranscriptResult) -> None:
        text = core.transcript_text(result.turns, with_time=self.var_time.get())
        if not text:
            text = "Речь не распознана."
        self._set_text(text)
        save_error = ""
        try:
            # Имя подбирается внутри обработки ошибок: недоступная папка или
            # тысяча занятых имён не должны терять готовую расшифровку.
            target = core.output_path(self.file_path)
            target.write_text(text + "\n", encoding="utf-8-sig")
            self.output_path = target
        except (OSError, RuntimeError) as exc:
            target = self.file_path.with_name(
                f"{self.file_path.stem} (расшифровка).txt")
            # Папка исходника может быть только для чтения: расшифровка
            # не теряется, она остаётся в окне и в медиа редакторе.
            save_error = str(exc)
            self.output_path = None
        self._stop_elapsed("за")
        self._finish_steps()
        self.status.configure(
            text=f"Готово · язык {result.language or '—'} · "
                 f"участников {result.speaker_count}")
        self.file_status.configure(
            text=(f"Сохранено: {target.name}" if not save_error
                  else "Не сохранено рядом с файлом"))
        self.root.title(f"WhoSaid — {self.file_path.name} (готово)")
        self._result_cues = [
            subs.Cue(turn.start, turn.end, turn.text, turn.speaker,
                     list(getattr(turn, "doubts", None) or []))
            for turn in result.turns
        ]
        doubts = core.doubt_count(result.turns)
        if doubts:
            self.status.configure(
                text=self.status.cget("text")
                + f" · сомнительных слов {doubts} (подсвечены, F3 — к следующему)")
        self._result_media_path = self.file_path
        in_editor = False
        editor_error = ""
        if self._result_cues:
            try:
                in_editor = self.open_editor(
                    cues=self._result_cues,
                    media_path=self.file_path,
                    transcript_name=target.name,
                    force_load=True,
                )
            except Exception as exc:                  # noqa: BLE001
                # Редактор не открылся (например, диск переполнен) —
                # расшифровка в окне, и сохранить её всё равно можно.
                editor_error = str(exc) or type(exc).__name__
        if editor_error:
            messagebox.showerror("WhoSaid", wrap_message(
                f"Не удалось открыть медиа редактор:\n{editor_error}\n\n"
                "Расшифровка показана в главном окне."))
        if save_error:
            message = (f"Не удалось сохранить расшифровку рядом с файлом:\n"
                       f"{save_error}\n\n")
            if in_editor:
                message += ("Текст открыт в медиа редакторе — сохраните его "
                            "оттуда в другую папку.\n\n")
            message += "Сохранить расшифровку в другую папку сейчас?"
            if messagebox.askyesno("WhoSaid", wrap_message(message)):
                self.save_as()

    # ------------------------------------------------------------------
    # результат
    # ------------------------------------------------------------------
    def save_as(self) -> None:
        if self.file_path is None:
            return
        initial_name = (self.output_path.name if self.output_path
                        else f"{self.file_path.stem} (расшифровка).txt")
        path = filedialog.asksaveasfilename(
            title="Сохранить расшифровку", defaultextension=".txt",
            initialfile=initial_name,
            filetypes=[("Текст", "*.txt"), ("Все файлы", "*.*")],
        )
        if not path:
            return
        target = Path(path)
        try:
            target.write_text(self.text.get("1.0", "end-1c") + "\n",
                              encoding="utf-8-sig")
        except OSError as exc:
            messagebox.showerror("WhoSaid", wrap_message(
                f"Не удалось сохранить:\n{exc}"))
            return
        self.output_path = target
        self.status.configure(text="Сохранено")
        self.file_status.configure(text=f"Сохранено: {target.name}")
        self.root.title(f"WhoSaid — {self.file_path.name} (готово)")

    def open_txt(self) -> None:
        target = self.output_path
        if target and target.is_file():
            os.startfile(str(target))          # noqa: S606
        else:
            messagebox.showinfo("WhoSaid", "Расшифровка ещё не сохранена.")

    def open_folder(self) -> None:
        if self.file_path:
            os.startfile(str(self.file_path.parent))     # noqa: S606

    def copy_text(self) -> None:
        text = self.text.get("1.0", "end-1c")
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.status.configure(text="Текст скопирован в буфер")

    # ------------------------------------------------------------------
    # справка и закрытие
    # ------------------------------------------------------------------
    def _create_editor(self, cues: list[subs.Cue] | None = None,
                       media_path: Path | None = None,
                       transcript_name: str | None = None) -> None:
        if self.editor_window is not None:
            return
        if cues is None and self._result_cues and \
                self._result_media_path == self.file_path:
            cues = list(self._result_cues)
            transcript_name = transcript_name or (
                self.file_path.name if self.file_path else None)
        initial = (media_path if media_path is not None else
                   (self.file_path if self.file_path and self.file_path.is_file()
                    else None))
        self.editor_window = EditorWindow(
            self.editor_tab,
            initial_media=initial,
            transcript_cues=cues,
            transcript_name=transcript_name,
            model_store=self.model_store,
            embedded=True,
            on_send=self._send_editor_to_text,
        )

    def _ensure_editor(self) -> None:
        if self.editor_window is None:
            self._create_editor()

    def _main_text_args(self) -> dict:
        text = self.text.get("1.0", "end-1c").strip()
        placeholders = {
            "", "Здесь появится расшифровка.", "Идёт расшифровка…",
            "Расшифровка остановлена.", "Речь не распознана.",
        }
        transcript = None if self.busy or text in placeholders else text
        media = self.file_path if self.file_path and self.file_path.is_file() else None
        cues = None
        if self._result_cues and self._result_media_path == self.file_path:
            cues = list(self._result_cues)
        return {
            "media_path": media,
            "cues": cues,
            "transcript_text": transcript,
            "source_name": media.stem if media is not None else None,
        }

    def _create_text(self) -> None:
        if self.text_window is not None:
            return
        self.text_window = TextWindow(
            self.text_tab,
            model_store=self.model_store,
            embedded=True,
            **self._main_text_args(),
        )

    def _ensure_text(self) -> None:
        if self.text_window is not None:
            return
        editor = self.editor_window
        if editor is not None and editor.cues:
            editor._commit_edit()
            editor._apply_speaker_names()
            self._create_text_from_editor(editor)
        else:
            self._create_text()

    def _update_tab_sizes(self) -> None:
        try:
            selected = str(self.current_tab)
        except tk.TclError:
            return
        for page, button in getattr(self, "tab_buttons", {}).items():
            active = str(page) == selected
            try:
                if active:
                    button.configure(
                        font=("Segoe UI", 11, "bold"),
                        padx=40, pady=5, bg=ACCENT, fg="#ffffff",
                        activebackground=ACCENT,
                    )
                else:
                    button.configure(
                        font=("Segoe UI", 9),
                        padx=10, pady=4, bg=PANEL2, fg=MUTED,
                        activebackground=ACCENT_HOVER,
                    )
            except tk.TclError:
                pass

    def _editor_text_data(self, editor) -> tuple[list[subs.Cue], str, Path | None]:
        cues = list(editor.cues)
        source_name = editor.transcript_name or "Расшифровка"
        if editor.media_path is not None:
            source_name = editor.media_path.stem
        elif editor.subtitle_path is not None:
            source_name = editor.subtitle_path.stem
        return cues, source_name, editor.media_path

    def _create_text_from_editor(self, editor) -> None:
        cues, source_name, media_path = self._editor_text_data(editor)
        self.text_window = TextWindow(
            self.text_tab, embedded=True,
            media_path=media_path, cues=cues,
            source_name=source_name, model_store=self.model_store,
        )

    def _select_tab(self, page) -> None:
        pages = (self.main_tab, self.editor_tab, self.text_tab)
        if page not in pages:
            return
        for child in pages:
            if child is page:
                child.pack(fill="both", expand=True)
            else:
                child.pack_forget()
        self.current_tab = page
        self._update_tab_sizes()
        if page is self.editor_tab:
            self._ensure_editor()
            editor = self.editor_window
            if editor is not None:
                try:
                    editor.preview_canvas.focus_set()
                except tk.TclError:
                    pass
        elif page is self.text_tab:
            self._ensure_text()

    def open_editor(self, cues: list[subs.Cue] | None = None,
                    media_path: Path | None = None,
                    transcript_name: str | None = None,
                    force_load: bool = False) -> bool:
        """Открыть медиа редактор; True — переданные реплики в нём."""
        if self.editor_window is not None:
            if force_load and cues is not None:
                if not self.editor_window.load_transcript(
                        cues, name=transcript_name, media_path=media_path):
                    return False
            self._select_tab(self.editor_tab)
            return cues is not None and force_load
        self._create_editor(cues, media_path, transcript_name)
        self._select_tab(self.editor_tab)
        return cues is not None

    def open_text(self) -> None:
        self._ensure_text()
        self._select_tab(self.text_tab)

    def open_model_settings(self) -> None:
        window = self.model_window
        if window is not None:
            try:
                if window.winfo_exists():
                    window.lift()
                    window.focus_force()
                    return
            except tk.TclError:
                pass
        self.model_window = ModelSettingsWindow(
            self.root, self.model_store,
            on_change=self._on_models_changed,
            on_close=self._on_model_window_closed,
        )

    def _on_models_changed(self) -> None:
        if self.text_window is not None:
            try:
                self.text_window.refresh_models()
            except tk.TclError:
                pass

    def _on_model_window_closed(self) -> None:
        self.model_window = None
        self._on_models_changed()

    def _send_editor_to_text(self, editor) -> None:
        cues, source_name, media_path = self._editor_text_data(editor)
        if self.text_window is None:
            self._create_text_from_editor(editor)
        else:
            if not self.text_window.replace_source(
                    cues, source_name=source_name, media_path=media_path):
                return
        self._select_tab(self.text_tab)

    def show_help(self) -> None:
        if self.help_window is not None and self.help_window.winfo_exists():
            self.help_window.lift()
            return
        window = tk.Toplevel(self.root)
        self.help_window = window
        window.title("Справка — WhoSaid")
        window.configure(bg=BG_TOP)
        window.transient(self.root)
        window.geometry("900x760")
        window.minsize(680, 520)
        window.update_idletasks()
        help_x = self.root.winfo_rootx() + max(
            0, (self.root.winfo_width() - 900) // 2)
        help_y = self.root.winfo_rooty() + max(
            0, (self.root.winfo_height() - 760) // 2)
        window.geometry(f"900x760+{help_x}+{help_y}")
        header = tk.Frame(window, bg=BG_TOP)
        header.pack(fill="x", padx=18, pady=(16, 8))
        icon_path = Path(getattr(
            sys, "_MEIPASS", Path(__file__).resolve().parent)) / "icon.png"
        if icon_path.is_file():
            try:
                icon = tk.PhotoImage(file=str(icon_path)).subsample(4)
                window._help_icon = icon
                tk.Label(header, image=icon, bg=BG_TOP).pack(
                    side="left", padx=(0, 12))
            except tk.TclError:
                pass
        self._build_help_donate(header, window)
        titles = tk.Frame(header, bg=BG_TOP)
        titles.pack(side="left", fill="x", expand=True)
        tk.Label(titles, text="WhoSaid", bg=BG_TOP, fg=TEXT,
                 font=("Segoe UI", 18, "bold")).pack(anchor="w")
        tk.Label(titles, text="Речь в текст — с разбивкой по участникам",
                 bg=BG_TOP, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        body = tk.Frame(window, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 12))
        text = tk.Text(body, bg=PANEL, fg=TEXT, relief="flat", bd=0,
                       wrap="word", font=("Segoe UI", 10), padx=14, pady=12,
                       highlightthickness=0, spacing1=2, spacing3=2)
        scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        content = help_text(APP_VERSION)
        position = 0
        link_number = 0
        link_targets: dict[str, str] = {}
        for match in iter_links(content):
            text.insert("end", content[position:match.start()])
            url = match.group(0)
            tag = f"link{link_number}"
            text.insert("end", url, (tag,))
            text.tag_configure(tag, foreground=BLUE, underline=True)
            link_targets[tag] = url
            position = match.end()
            link_number += 1
        text.insert("end", content[position:])
        text.tag_configure("h", font=("Segoe UI", 10, "bold"),
                           foreground=ACCENT, spacing1=10, spacing3=2)
        for number, line in enumerate(content.splitlines(), start=1):
            if line.strip() in HELP_HEADERS:
                text.tag_add("h", f"{number}.0", f"{number}.end")
        text.tag_configure("k", font=("Consolas", 9),
                           background=PANEL2)
        text.configure(state="disabled")
        window._help_link_targets = link_targets
        text.bind("<Button-1>", lambda event: self._open_help_link(
            text, window, event))
        footer = tk.Frame(window, bg=BG_TOP)
        footer.pack(fill="x", padx=18, pady=(0, 14))
        readme = self._find_readme()
        if readme is not None:
            readme_btn = self._outline_button(
                footer, "Открыть README",
                lambda path=readme: webbrowser.open(path.resolve().as_uri()),
                width=140)
            readme_btn.master.pack(side="left")
        exit_btn = self._outline_button(footer, "Закрыть", window.destroy)
        exit_btn.master.pack(side="right")
        window.bind("<Escape>", lambda _event: window.destroy())
        window.lift()

    def _maybe_show_first_run(self) -> None:
        if getattr(self, "_first_run_notice_done", False):
            return
        self._first_run_notice_done = True
        try:
            ready = core.models_ready()
        except Exception:                             # noqa: BLE001
            return
        if ready:
            return
        messagebox.showinfo(
            "WhoSaid — первый запуск",
            wrap_message(first_run_text()),
            parent=self.root,
        )

    def _build_help_donate(self, parent: tk.Frame,
                           window: tk.Toplevel) -> None:
        try:
            from PIL import Image, ImageTk
        except Exception:                             # noqa: BLE001
            return
        base = Path(getattr(
            sys, "_MEIPASS", Path(__file__).resolve().parent))
        box = tk.Frame(parent, bg=BG_TOP)
        box.pack(side="right", padx=(6, 0), pady=(8, 0))
        images = []
        for label, filename in (("Boosty", "qr_boosty.png"),
                                ("Сбер", "qr_sber.png")):
            path = base / filename
            if not path.is_file():
                continue
            try:
                image = Image.open(path).convert("RGBA")
                image.thumbnail((80, 80), Image.LANCZOS)
                photo = ImageTk.PhotoImage(image)
            except Exception:                         # noqa: BLE001
                continue
            images.append(photo)
            block = tk.Frame(box, bg=BG_TOP)
            block.pack(side="left", padx=(0, 12))
            tk.Label(block, text=label, bg=BG_TOP, fg=ACCENT,
                     font=("Segoe UI", 9, "bold")).pack()
            tk.Label(block, image=photo, bg=BG_TOP, bd=0).pack(pady=(2, 0))
        window._help_qr_images = images
        if not images:
            box.destroy()

    @staticmethod
    def _open_help_link(text: tk.Text, window: tk.Toplevel,
                        event) -> str | None:
        index = text.index(f"@{event.x},{event.y}")
        targets = getattr(window, "_help_link_targets", {})
        for tag in text.tag_names(index):
            target = targets.get(tag)
            if target:
                webbrowser.open(target)
                return "break"
        return None

    def _find_readme(self) -> Path | None:
        bases: list[Path] = []
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable).resolve()
            bases.extend((exe.parent, exe.parent.parent))
        bases.append(Path(__file__).resolve().parent)
        for base in dict.fromkeys(bases):
            for name in ("README.md", "README.txt"):
                candidate = base / name
                if candidate.is_file():
                    return candidate
        return None

    def close(self) -> None:
        if self.busy and not messagebox.askyesno(
            "WhoSaid", "Идёт расшифровка. Закрыть программу?"):
            return
        if self.text_window is not None:
            try:
                if not self.text_window.confirm_close():
                    return
            except tk.TclError:
                pass
        if self.editor_window is not None:
            try:
                if not self.editor_window.confirm_close():
                    return
            except tk.TclError:
                pass
        if self.text_window is not None:
            try:
                self.text_window.finish_close()
            except tk.TclError:
                pass
        if self.editor_window is not None:
            try:
                self.editor_window.finish_close()
            except tk.TclError:
                pass
        if self.process is not None:
            _stop_process_tree(self.process)
        try:
            core.cleanup_stale_temp()
        except Exception:                             # noqa: BLE001
            pass
        try:
            self._temp_scope.cleanup()
        except Exception:                             # noqa: BLE001
            pass
        for key, value in self._old_temp_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        tempfile.tempdir = self._old_tempdir
        self.root.destroy()




if __name__ == "__main__":
    multiprocessing.freeze_support()
    if "--selftest" in sys.argv:
        from whosaid_selftest import run_selftest
        raise SystemExit(run_selftest())
    if "--cli" in sys.argv:
        from whosaid import main as cli_main
        raise SystemExit(cli_main([arg for arg in sys.argv[1:] if arg != "--cli"]))
    App().root.mainloop()
