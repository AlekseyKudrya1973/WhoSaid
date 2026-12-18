# -*- coding: utf-8 -*-
"""Окно входа по подписке (OAuth) для «Настройки модели»."""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import messagebox

import whosaid_oauth as oauth
from ui_theme import *


class OAuthDialog(tk.Toplevel):
    """Показать код/ссылку и дождаться входа, не блокируя Tk."""

    def __init__(self, parent: tk.Misc, *, provider_id: str,
                 provider_name: str, flow: str, oauth_label: str,
                 store, on_success) -> None:
        super().__init__(parent)
        self.provider_id = provider_id
        self.provider_name = provider_name
        self.flow = flow
        self.oauth_label = oauth_label or "подписка"
        self.store = store
        self.on_success = on_success
        self._queue: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._closed = False
        self._busy = True
        self._url = ""
        self._session: dict | None = None
        self._server = None
        self._server_thread: threading.Thread | None = None
        self._code_entry: tk.Entry | None = None
        self._submit_button: tk.Button | None = None
        self.title(f"Вход — {provider_name}")
        self.configure(bg=BG_TOP)
        self.geometry("660x600")
        self.minsize(580, 500)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.after(100, self._poll)
        self._start()

    # ------------------------------------------------------------------
    # интерфейс
    # ------------------------------------------------------------------
    def _button(self, parent: tk.Misc, text: str, command,
                *, accent: bool = False, width: int | None = None) -> tk.Button:
        button = tk.Button(
            parent, text=text, command=command, relief="flat", bd=0,
            bg=ACCENT if accent else PANEL2, fg="#16181c" if accent else TEXT,
            activebackground=ACCENT_HOVER if accent else BORDER,
            activeforeground="#16181c" if accent else TEXT,
            font=("Segoe UI", 9, "bold" if accent else "normal"),
            padx=14, pady=6, cursor="hand2", highlightthickness=0,
            width=width,
        )
        return button

    def _build(self) -> None:
        header = tk.Frame(self, bg=BG_TOP)
        header.pack(fill="x", padx=18, pady=(16, 6))
        tk.Label(header, text=f"Вход в {self.provider_name}",
                 bg=BG_TOP, fg=TEXT, font=("Segoe UI", 15, "bold")).pack(anchor="w")
        tk.Label(header, text=self.oauth_label, bg=BG_TOP, fg=MUTED,
                 font=("Segoe UI", 9)).pack(anchor="w", pady=(2, 0))

        body = tk.Frame(self, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        body.pack(fill="both", expand=True, padx=18, pady=(4, 16))
        self.message = tk.Label(
            body, text="Готовлю вход…", bg=PANEL, fg=TEXT,
            font=("Segoe UI", 9), justify="left", wraplength=590, anchor="w")
        self.message.pack(fill="x", padx=14, pady=(14, 8))

        self.code_var = tk.StringVar(value="")
        self.code_label = tk.Label(
            body, textvariable=self.code_var, bg=PANEL, fg=ACCENT,
            font=("Consolas", 24, "bold"))
        self.code_label.pack(pady=(2, 2))
        self.copy_button = self._button(
            body, "Скопировать код", self._copy_code)
        self.copy_button.pack(pady=(0, 8))

        self.url = ""
        self.url_label = tk.Label(
            body, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 8),
            justify="left", wraplength=590, anchor="w")
        self.url_label.pack(fill="x", padx=14)
        self.open_button = self._button(
            body, "Открыть страницу входа", self._open_browser, accent=True)
        self.open_button.pack(pady=(6, 8))

        self.manual_frame = tk.Frame(body, bg=PANEL)
        self.manual_label = tk.Label(
            self.manual_frame, text="Код из браузера (code#state или адрес):",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 8))
        self.manual_label.pack(anchor="w", padx=14)
        row = tk.Frame(self.manual_frame, bg=PANEL)
        row.pack(fill="x", padx=14, pady=(3, 0))
        self._code_entry = tk.Entry(
            row, bg=PANEL2, fg=TEXT, insertbackground=TEXT, relief="flat",
            bd=0, font=("Segoe UI", 9), highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT)
        self._code_entry.pack(side="left", fill="x", expand=True)
        self._code_entry.bind("<Return>", lambda _e: self._submit_manual())
        self._submit_button = self._button(row, "Готово", self._submit_manual)
        self._submit_button.pack(side="left", padx=(8, 0))
        self.manual_frame.pack(fill="x", pady=(4, 6))

        self.status = tk.Label(
            body, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 8),
            justify="left", wraplength=590, anchor="w")
        self.status.pack(fill="x", padx=14, pady=(2, 8))

        bottom = tk.Frame(body, bg=PANEL)
        bottom.pack(fill="x", padx=14, pady=(4, 12))
        self.cancel_button = self._button(bottom, "Отмена", self.close)
        self.cancel_button.pack(side="right")

        # Для device-code и OpenRouter поля ручного ввода не нужны.
        self.manual_frame.pack_forget()
        self.copy_button.pack_forget()
        self.url_label.pack_forget()
        self.open_button.pack_forget()

    # ------------------------------------------------------------------
    # запуск конкретного входа
    # ------------------------------------------------------------------
    def _start(self) -> None:
        # Входы по подпискам ChatGPT/Codex, Claude и Grok убраны в 0.8.7:
        # правила этих провайдеров не разрешают сторонним программам входить
        # чужим клиентом. Остался только документированный вход OpenRouter.
        if self.flow == "openrouter":
            self._start_openrouter()
        else:
            self._error("Вход по подписке для этого провайдера не "
                        "поддерживается — используйте API-ключ.")

    def _show_manual(self, visible: bool) -> None:
        if visible:
            if not self.manual_frame.winfo_manager():
                self.manual_frame.pack(fill="x", pady=(4, 6),
                                       before=self.status)
        else:
            self.manual_frame.pack_forget()

    def _show_url(self, url: str, *, manual: bool) -> None:
        self._url = url
        if url:
            self.url_label.configure(text=url)
            if not self.url_label.winfo_manager():
                self.url_label.pack(fill="x", padx=14, before=self.status)
            if not self.open_button.winfo_manager():
                self.open_button.pack(pady=(6, 8), before=self.status)
        self._show_manual(manual)
        if not manual:
            self.copy_button.pack_forget()

    def _start_openrouter(self) -> None:
        self.code_label.pack_forget()
        try:
            server, port = self._start_callback_server()
            self._server = server
        except Exception as exc:  # noqa: BLE001
            self._error(f"Не удалось открыть локальный порт для входа: {exc}")
            return
        callback = f"http://127.0.0.1:{port}/oauth/callback"
        self._session = oauth.openrouter_start(callback)
        self._session["callback_url"] = callback
        self.message.configure(
            text="Откройте ссылку и войдите в OpenRouter. После входа браузер "
                 "вернётся на локальный адрес; окно можно закрыть. Если вход "
                 "не вернулся, вставьте адрес из браузера ниже.")
        self._show_url(self._session["authorize_url"], manual=True)
        self._server_thread = threading.Thread(
            target=self._serve_callback, daemon=True)
        self._server_thread.start()
        self._set_status("Браузер откроется автоматически.")
        self._open_browser()

    def _start_callback_server(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/oauth/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                query = urllib.parse.parse_qs(parsed.query)
                code = (query.get("code") or [""])[0]
                error = (query.get("error") or [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                body = (
                    "<html><body style='font-family:Segoe UI,sans-serif;"
                    "background:#101216;color:#e6e9ee;padding:30px'>"
                    "<h3>WhoSaid</h3>"
                    f"<p>{'Вход выполнен. Можно закрыть это окно.' if code else 'Ошибка входа.'}</p>"
                    "</body></html>"
                )
                self.wfile.write(body.encode("utf-8"))
                if error:
                    outer._queue.put(("error", f"OpenRouter: {error}"))
                elif code:
                    outer._queue.put(("code", code))

            def log_message(self, _format, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        return server, int(server.server_address[1])

    def _serve_callback(self) -> None:
        try:
            if self._server is not None:
                self._server.serve_forever(poll_interval=0.3)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # ручной код и опрос
    # ------------------------------------------------------------------
    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "code":
                    self._finish_with_code(str(item[1]))
                elif kind == "credential":
                    self._success(item[1])
                    return
                elif kind == "status":
                    self._set_status(str(item[1]))
                elif kind == "error":
                    self._error(str(item[1]))
        except queue.Empty:
            pass
        if not self._closed:
            self.after(100, self._poll)

    def _submit_manual(self) -> None:
        if self.flow == "openrouter":
            value = self._code_entry.get().strip() if self._code_entry else ""
            code, _state = oauth.parse_code_input(value)
            if not code:
                self._set_status("Вставьте адрес из браузера с параметром code.")
                return
            self._finish_with_code(code)
        else:
            self._set_status("В этом входе код вводится в браузере.")

    def _finish_with_code(self, code: str) -> None:
        if self.flow == "openrouter":
            self._set_busy(True)
            verifier = str((self._session or {}).get("verifier") or "")
            threading.Thread(
                target=self._exchange_worker,
                args=("openrouter", (code, verifier)),
                daemon=True).start()

    def _exchange_worker(self, flow: str, args: tuple) -> None:
        try:
            credential = oauth.openrouter_exchange(*args)
        except Exception as exc:  # noqa: BLE001
            self._queue.put(("error", str(exc)))
            return
        self._queue.put(("credential", credential))

    # ------------------------------------------------------------------
    # состояние окна
    # ------------------------------------------------------------------
    def _set_status(self, text: str, *, error: bool = False) -> None:
        self.status.configure(text=text, fg="#ff8a80" if error else MUTED)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if self._code_entry is not None:
            self._code_entry.configure(state="disabled" if busy else "normal")
        if self._submit_button is not None:
            self._submit_button.configure(state="disabled" if busy else "normal")

    def _open_browser(self, *_args) -> None:
        if self._url:
            try:
                webbrowser.open(self._url)
            except Exception as exc:  # noqa: BLE001
                self._set_status(
                    f"Не удалось открыть браузер: {exc}. Откройте ссылку вручную.",
                    error=True)

    def _copy_code(self) -> None:
        code = self.code_var.get().strip()
        if not code:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(code)
            self._set_status("Код скопирован.")
        except tk.TclError:
            pass

    def _success(self, credential: dict) -> None:
        try:
            self.store.set_oauth(self.provider_id, credential)
        except Exception as exc:  # noqa: BLE001
            self._error(f"Не удалось сохранить вход: {exc}")
            return
        self._closed = True
        self._cancel.set()
        self._close_server()
        try:
            self.on_success()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass

    def _error(self, message: str) -> None:
        self._set_busy(False)
        # Совета обходить региональные ограничения здесь нет намеренно:
        # условия провайдеров запрещают доступ из неподдерживаемых стран.
        self._set_status(message, error=True)

    def _close_server(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        self._close_server()
        try:
            self.destroy()
        except tk.TclError:
            pass
