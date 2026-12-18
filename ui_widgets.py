# -*- coding: utf-8 -*-
"""Небольшие виджеты WhoSaid в стиле KeyFlows."""
from __future__ import annotations

import textwrap
import tkinter as tk

from PIL import Image, ImageDraw, ImageTk

from ui_theme import *


def wrap_message(text: str, width: int = 42) -> str:
    """Перенести длинное сообщение по словам для стандартного messagebox."""
    lines: list[str] = []
    for line in str(text).splitlines():
        if not line.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(
            line, width=width, break_long_words=False,
            break_on_hyphens=False,
        )
        lines.extend(wrapped or [""])
    return "\n".join(lines)


class Card(tk.Frame):
    """Тёмная карточка с тонкой рамкой."""

    def __init__(self, parent: tk.Misc, **kwargs) -> None:
        super().__init__(parent, bg=PANEL, highlightbackground=BORDER,
                         highlightthickness=1, bd=0, **kwargs)


class SeekBar(tk.Canvas):
    """Полоса перемотки: клик и перетаскивание мышью."""

    def __init__(self, parent: tk.Misc, height: int = 20, on_seek=None) -> None:
        super().__init__(parent, height=height, bg=PANEL, highlightthickness=0,
                         bd=0, cursor="hand2")
        self.progress = 0.0
        self.dragging = False
        self.enabled = True
        self.on_seek = on_seek
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Configure>", lambda _e: self._draw())

    def set_progress(self, value: float) -> None:
        if self.dragging:
            return
        self.progress = max(0.0, min(1.0, float(value)))
        self._draw()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self._draw()

    def _fraction(self, x: float) -> float:
        width = max(self.winfo_width(), 20)
        return max(0.0, min(1.0, (x - 6) / max(1, width - 12)))

    def _press(self, event) -> None:
        if not self.enabled:
            return
        self.dragging = True
        self.progress = self._fraction(event.x)
        self._draw()
        if self.on_seek:
            self.on_seek(self.progress)

    def _motion(self, event) -> None:
        if not self.dragging:
            return
        self.progress = self._fraction(event.x)
        self._draw()
        if self.on_seek:
            self.on_seek(self.progress)

    def _release(self, _event) -> None:
        if not self.dragging:
            return
        self.dragging = False
        if self.on_seek:
            self.on_seek(self.progress)

    def _draw(self) -> None:
        self.delete("all")
        width = max(self.winfo_width(), 20)
        height = max(self.winfo_height(), 8)
        middle = height / 2
        half = max(3, min(6, round(height * 0.19)))
        knob = max(5, min(9, round(height * 0.30)))
        self.create_rectangle(6, middle - half, width - 6, middle + half,
                              fill="#2b3038", outline=BORDER)
        x = 6 + (width - 12) * self.progress
        if self.progress > 0:
            self.create_rectangle(6, middle - half, x, middle + half,
                                  fill=ACCENT if self.enabled else "#5a4a3a",
                                  outline="")
        self.create_oval(x - knob, middle - knob, x + knob, middle + knob,
                         fill="#ffffff" if self.enabled else "#5a616b", outline="")


class Toggle(tk.Frame):
    """Переключатель-пилюля: оранжевый — включено, как в KeyFlows."""

    def __init__(self, parent: tk.Misc, text: str, variable: tk.BooleanVar) -> None:
        super().__init__(parent, bg=PANEL)
        self.var = variable
        self.enabled = True
        self.canvas = tk.Canvas(self, width=56, height=30, bg=PANEL,
                                highlightthickness=0, cursor="hand2")
        self.canvas.pack(side="left")
        self.label = tk.Label(self, text=text, bg=PANEL, fg=TEXT,
                              font=("Segoe UI", 10), cursor="hand2")
        self.label.pack(side="left", padx=(8, 0))
        for widget in (self.canvas, self.label):
            widget.bind("<Button-1>", self._toggle)
        self._images: dict[tuple[bool, bool], ImageTk.PhotoImage] = {}
        self.var.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _toggle(self, _event=None) -> None:
        if not self.enabled:
            return
        self.var.set(not self.var.get())

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self.label.configure(fg=TEXT if enabled else DIM,
                             cursor="hand2" if enabled else "arrow")
        self.canvas.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def _draw(self) -> None:
        c = self.canvas
        c.delete("all")
        on = self.var.get()
        key = (on, self.enabled)
        image = self._images.get(key)
        if image is None:
            image = self._render(on, self.enabled)
            self._images[key] = image
        c.create_image(0, 0, anchor="nw", image=image)

    @staticmethod
    def _render(on: bool, enabled: bool) -> ImageTk.PhotoImage:
        scale = 4
        width, height = 56, 30
        color = "#2b3038" if not enabled else (ACCENT if on else BORDER)
        img = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([0, 0, width * scale - 1, height * scale - 1],
                               radius=15 * scale, fill=color)
        x = 30 if on else 4
        knob = "#ffffff" if enabled else "#5a616b"
        draw.ellipse([x * scale, 4 * scale, (x + 22) * scale, 26 * scale], fill=knob)
        return ImageTk.PhotoImage(img.resize((width, height), Image.LANCZOS))
