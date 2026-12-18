# -*- coding: utf-8 -*-
"""Проверки субтитров, экспорта и геометрии предпросмотра."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import whosaid_media as media
import whosaid_help as help_mod
import whosaid_subtitles as subs
from ui_widgets import wrap_message


SRT = """1
00:00:01,000 --> 00:00:02,500
Первая реплика

2
00:00:03,000 --> 00:00:04,000
Вторая реплика
"""

VTT = """WEBVTT

00:01.000 --> 00:02.500
Первая реплика

00:03.000 --> 00:04.000
Вторая реплика
"""

SBV = """0:00:01.000,0:00:02.500
Первая реплика

0:00:03.000,0:00:04.000
Вторая реплика
"""


class SubtitleTests(unittest.TestCase):
    def test_formats_parse(self):
        with tempfile.TemporaryDirectory() as folder:
            for suffix, text in ((".srt", SRT), (".vtt", VTT), (".sbv", SBV)):
                path = Path(folder) / ("sample" + suffix)
                path.write_text(text, encoding="utf-8")
                cues = subs.parse_subtitles(path)
                self.assertEqual(len(cues), 2)
                self.assertEqual(cues[0].text, "Первая реплика")
                self.assertAlmostEqual(cues[0].start, 1.0)
                self.assertAlmostEqual(cues[1].end, 4.0)

    def test_find_same_name(self):
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "Лекция.mp4"
            video.write_bytes(b"")
            sub = Path(folder) / "Лекция.srt"
            sub.write_text(SRT, encoding="utf-8")
            self.assertEqual(subs.find_subtitle_for(video), sub)

    def test_export_all(self):
        with tempfile.TemporaryDirectory() as folder:
            cues = [subs.Cue(1.0, 2.0, "Привет"), subs.Cue(3.0, 4.0, "Мир")]
            for suffix in (".txt", ".md", ".docx", ".srt", ".vtt"):
                target = Path(folder) / ("out" + suffix)
                subs.export_file(target, suffix[1:], cues, with_time=True, title="Тест")
                self.assertTrue(target.is_file())
                self.assertGreater(target.stat().st_size, 0)
            self.assertIn("[00:01] Привет",
                          (Path(folder) / "out.txt").read_text("utf-8-sig"))

    def test_preview_size(self):
        info = media.MediaInfo(10.0, 1920, 1080, 25.0, True, True)
        self.assertEqual(media.preview_size(info), (640, 360))
        audio = media.MediaInfo(10.0, 0, 0, 0.0, False, True)
        self.assertEqual(media.preview_size(audio), (0, 0))

    def test_message_wraps_by_words(self):
        text = ("Провайдер сообщил, что лимит, квота или пакет исчерпаны "
                "(429). Проверьте баланс/пакет и тариф или выберите другую "
                "модель.")
        wrapped = wrap_message(text, width=30)
        self.assertEqual(wrapped.replace("\n", " ").split(), text.split())
        self.assertTrue(all(len(line) <= 30 for line in wrapped.splitlines()))
        self.assertEqual(wrap_message("x" * 80, width=20), "x" * 80)

    def test_help_covers_beginner_model_paths(self):
        text = help_mod.help_text("0.8.4")
        for needle in (
            "С ЧЕГО НАЧАТЬ",
            "МИНИМАЛЬНАЯ РАБОЧАЯ КОНФИГУРАЦИЯ",
            "ПОДКЛЮЧЕНИЕ МОДЕЛЕЙ",
            "OLLAMA — ЛОКАЛЬНЫЕ МОДЕЛИ",
            "ЕСЛИ НЕТ RTX",
            "https://ollama.com/download/windows",
            "https://z.ai/manage-apikey/apikey-list",
            "https://platform.deepseek.com/",
        ):
            self.assertIn(needle, text)
        urls = [match.group(0) for match in help_mod.iter_links(text)]
        self.assertGreaterEqual(len(urls), 8)
        self.assertIn("0.8.4", text)
        self.assertNotIn("%VERSION%", text)

    def test_first_run_text_explains_model_download(self):
        text = help_mod.first_run_text()
        self.assertIn("Whisper", text)
        self.assertIn("около 1,6 ГБ", text)
        self.assertIn("около 0,5 ГБ", text)
        self.assertIn("Интернет нужен только для скачивания", text)
        self.assertIn("%LOCALAPPDATA%\\WhoSaid\\models", text)

    def test_multi_voice(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.vtt"
            for body, speaker, text in (
                ("<v Анна>Да</v>\n<v Борис>Нет</v>",
                 "", "Анна: Да\nБорис: Нет"),
                ("<v.loud Анна>Да</v><v Борис>Нет",
                 "", "Анна: Да\nБорис: Нет"),
                ("<v Анна>Да</v>", "Анна", "Да"),
            ):
                with self.subTest(body=body):
                    p.write_text(
                        "WEBVTT\n\n00:00.000 --> 00:02.000\n" + body,
                        "utf-8")
                    self.assertEqual(
                        subs.parse_subtitles(p),
                        [subs.Cue(0, 2, text, speaker)])

    def test_release_guidance(self):
        import whosaid_oauth as oauth
        import whosaid_providers as providers

        readme = " ".join(
            Path(__file__).with_name("README.md")
            .read_text("utf-8").split())
        for phrase in (
            "«SRT с именами» открывается как обычный текст",
            "в окне — готовые части с предупреждением",
            "разрешения для сторонних программ не найдено",
            "самопроверка не трогает ключи профиля",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, readme)

        self.assertIn(
            "Вход Grok убран, пока не найдено разрешения",
            oauth.__doc__)
        self.assertIn(
            "Anthropic Messages (только API-ключ)",
            providers.__doc__)
        self.assertNotIn("ChatGPT Codex", providers.__doc__)
    def test_vtt_close_and_unvoiced(self):
        self.assertEqual(_vtt("<v Анна></v>Ремарка<v Борис>Нет</v>"),
                         [subs.Cue(0, 2, "Ремарка\nБорис: Нет", "")])
    # ROLLBACK: r4 — new/whosaid_subtitles.py:24-26,122-129

    def test_vtt_equal_adjacent_voices(self):
        for body in ("<v Анна>Да</v>\n<v Анна>Нет</v>",
                     "<v.loud Анна>Да</v> <v Анна>Нет</v>"):
            with self.subTest(body=body):
                self.assertEqual(_vtt(body),
                                 [subs.Cue(0, 2, "Анна: Да\nАнна: Нет", "")])
    # ROLLBACK: r5 — new/whosaid_subtitles.py:128-137

    def test_vtt_single_voice_mixed_content(self):
        for body, text, speaker in (
            ("<v Анна></v>Ремарка", "Ремарка", ""),
            ("<v Анна>Да</v>Ремарка", "Анна: Да\nРемарка", ""),
            ("Ремарка<v Анна>Да</v>", "Ремарка\nАнна: Да", ""),
            ("<v Анна>Да</v>", "Да", "Анна"),
        ):
            with self.subTest(body=body):
                self.assertEqual(_vtt(body), [subs.Cue(0, 2, text, speaker)])
    # ROLLBACK: r5 — new/whosaid_subtitles.py:115,130-137

from types import SimpleNamespace as NS
from unittest import mock
import os
import queue
import tkinter as tk

import whosaid_ai as ai
import whosaid_app as app
import whosaid_core as core
import whosaid_editor as editor
import whosaid_models as models
import whosaid_model_window as mw
import whosaid_text_window as tw

import json
import threading
from io import BytesIO


def _r6_deny(method, path):
    original = getattr(Path, method)

    def guarded(p, *args, **kw):
        if p == path:
            raise PermissionError("busy")
        return original(p, *args, **kw)

    return mock.patch.object(Path, method, guarded)


def _reopen(store):
    return models.ModelStore(settings_path=store.settings_path,
                             credentials_path=store.credentials_path)


def _base_form(store, url):
    w = NS(store=store, _selected_id="ollama", var_base=mock.Mock(),
           _open_provider=mock.Mock(), _notify_change=mock.Mock())
    w.var_base.get.return_value = url
    return w


def _vtt(body):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "речь.vtt"
        path.write_text("WEBVTT\n\n00:00.000 --> 00:02.000\n" + body, "utf-8")
        return subs.parse_subtitles(path)


def _two_cues():
    return [subs.Cue(0, 30, "а" * 6400), subs.Cue(60, 90, "б" * 6400)]


def _chapter_case(case, cues, articles, replies, calls, expected=None, error=""):
    old = "0:00:00 Вручную"
    w = case._window(cues=cues)
    w._set_timecodes(old)
    prompts = case._process(w, ["# Тема\nСтатья"] + ["Хвост"] * (articles - 1) + replies)
    case.assertEqual(len(prompts), articles + calls)
    case.assertIn("Статья", w._result_text())
    case.assertFalse(w._busy)
    case.assertEqual(w._timecodes_text(), old if expected is None else expected)
    if expected is None:
        case.assertTrue(error)
        case.assertIn(error, w._chapters_error)
        case.assertIn(error, w.status.cget("text"))
    else:
        case.assertEqual(w._chapters_error, "")
    return prompts[articles:]


class WindowRegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.addCleanup(self.root.destroy)

        self.enterContext(mock.patch.dict(os.environ, {
            "WHOSAID_ZAI_KEY_FILE": str(self.folder / "missing"),
            "ZAI_API_KEY": "",
        }))
        self.store = models.ModelStore(
            settings_path=self.folder / "s",
            credentials_path=self.folder / "c")
        self.store.add_model(
            "ollama", {"id": "x:cloud", "name": "Моя модель"})

        self.dialog = self.enterContext(
            mock.patch.object(app, "messagebox"))
        self.enterContext(
            mock.patch.object(tw, "messagebox", self.dialog))

    def _app(self):
        a = app.App.__new__(app.App)
        a.root = mock.Mock()
        a.file_path = self.folder / "Урок.mp4"
        a.file_path.write_bytes(b"x")
        a.text = tk.Text(self.root)
        a.var_time = tk.BooleanVar(self.root, False)
        a.busy = False
        a.process = a.job_started_at = a._elapsed_after_id = None
        a.step_labels = {}
        a.device_choices = {}

        for name in (
            "status file_status elapsed_label stage_info steps_card progress "
            "btn_choose btn_clear btn_go var_model var_device var_language "
            "var_speakers editor_window editor_tab _select_tab"
        ).split():
            setattr(a, name, mock.Mock())
        return a

    def test_output_recovery(self):
        for error, loaded in (
            (OSError("busy"), False),
            (RuntimeError("full"), True),
        ):
            with self.subTest(error=error):
                a = self._app()
                a.editor_window.load_transcript.return_value = loaded
                a.busy = True
                a.queue = queue.Queue()
                turn = core.Turn(
                    0, "Иван", 0, 1, "Тест", [(0, 4, 0)])
                a.queue.put((
                    "done",
                    core.TranscriptResult([turn], "ru", 1, 1, 1, "m"),
                ))

                out = self.folder / f"{loaded}.txt"
                self.dialog.reset_mock()
                self.dialog.askyesno.return_value = True
                a.status.cget.return_value = ""

                with mock.patch.object(
                        core, "output_path", side_effect=error) as pick, \
                        mock.patch.object(
                            app.filedialog, "asksaveasfilename",
                            return_value=str(out)):
                    a._poll()

                pick.assert_called_once()
                self.dialog.showerror.assert_not_called()
                self.dialog.askyesno.assert_called_once()
                msg = " ".join(
                    self.dialog.askyesno.call_args.args[1].split())
                self.assertEqual(
                    "Текст открыт в медиа редакторе" in msg, loaded)
                self.assertIn(
                    "Сохранить расшифровку в другую папку сейчас?", msg)
                a.editor_window.load_transcript.assert_called_once()
                self.assertEqual(a._result_cues[0].text, "Тест")
                self.assertEqual(
                    out.read_text("utf-8-sig"), "Иван: Тест[?]\n")
                self.assertEqual(a.output_path, out)
                self.assertFalse(a.busy)
                a.root.after.assert_called_with(100, a._poll)

    def test_save_as_write_failure(self):
        a = self._app()
        a.output_path = None
        a._set_text("Текст")
        with mock.patch.object(
                app.filedialog, "asksaveasfilename",
                return_value=str(self.folder / "out.txt")), \
                mock.patch.object(
                    Path, "write_text", side_effect=OSError("full")):
            a.save_as()

        self.assertIsNone(a.output_path)
        self.dialog.showerror.assert_called_once()
        self.assertIn("full", self.dialog.showerror.call_args.args[1])

    def test_dead_ticks_are_per_job(self):
        a = self._app()
        with mock.patch.object(
                app.multiprocessing, "get_context") as get:
            ctx = get.return_value
            ctx.Queue.side_effect = queue.Queue
            ctx.Process.return_value.is_alive.return_value = False
            ctx.Process.return_value.exitcode = 2

            a._dead_polls = 2
            a.start()
            self.assertEqual(a._dead_polls, 0)
            a._poll()
            a._poll()
            self.assertTrue(a.busy)

            a.stop()
            self.assertEqual(a._dead_polls, 0)
            a.start()
            a._poll()
            a._poll()
            self.assertTrue(a.busy)
            self.dialog.showerror.assert_not_called()

            a._poll()
            self.assertFalse(a.busy)
            self.dialog.showerror.assert_called_once()

    def test_worker_start_failure(self):
        for step in ("Queue", "Process", "start"):
            with self.subTest(step=step), mock.patch.object(
                    app.multiprocessing, "get_context") as get:
                a = self._app()
                self.dialog.reset_mock()
                ctx = get.return_value
                fn = (ctx.Process.return_value.start
                      if step == "start" else getattr(ctx, step))
                fn.side_effect = OSError("busy")

                a.start()

                self.assertFalse(a.busy)
                self.assertIsNone(a.process)
                self.assertIsNone(a.job_started_at)
                self.assertIsInstance(a.queue, queue.Queue)
                a.btn_choose.configure.assert_called_with(state="normal")
                self.dialog.showerror.assert_called_once()

    def _window(self, **kw):
        w = tw.TextWindow(
            self.root, embedded=True, model_store=self.store, **kw)
        self.addCleanup(w.finish_close)
        return w

    def _process(self, w, answers):
        self.dialog.askyesno.return_value = True
        with mock.patch.object(tw.threading, "Thread") as thread, \
                mock.patch.object(
                    ai, "chat", side_effect=answers) as chat:
            thread.return_value.start.side_effect = (
                lambda: thread.call_args.kwargs["target"]())
            w._on_process()
            w._poll()

        self.dialog.showerror.assert_not_called()
        self.assertFalse(w._busy)
        return [c.args[1] for c in chat.call_args_list]

    def test_thread_start_failure(self):
        w = self._window(transcript_text="Текст")
        with mock.patch.object(
                tw.threading.Thread, "start",
                side_effect=RuntimeError("busy")):
            w._on_process()

        self.assertFalse(w._busy)
        self.assertIsNone(w._job)
        for field in (w.result_text, w.timecodes_text, w.btn_process):
            self.assertEqual(str(field.cget("state")), "normal")
        self.dialog.showerror.assert_called_once()

    def test_keep_edited_chapters(self):
        one = [subs.Cue(0, 2, "Тест")]
        two = [
            subs.Cue(0, 30, "а" * 6400),
            subs.Cue(60, 90, "б" * 6400),
        ]
        old = "0:00:00 Вручную"
        new = "0:00:00 Начало"

        for cues, replies, error, expected in (
            ([], [], "", old),
            (one, [RuntimeError()], "RuntimeError", old),
            (two, [new, "Нет глав"], "часть 2 из 2", old),
            (one, [new], "", new),
        ):
            with self.subTest(replies=replies):
                w = self._window(cues=cues, transcript_text="Текст")
                w._set_timecodes(old)
                self._process(
                    w, ["# Тема\nСтатья"]
                    + (["Хвост"] if cues == two else [])
                    + replies)

                self.assertIn("Статья", w._result_text())
                self.assertEqual(w._timecodes_text(), expected)
                if error:
                    self.assertIn(error, w.status.cget("text"))
                else:
                    self.assertEqual(w._chapters_error, "")

    def test_clean_cue_sources(self):
        cue = subs.Cue(
            2, 3, "Тест[?]!", "Иван", [(0, 4, 2)])
        w = self._window(cues=[cue])
        p = self.folder / "t.vtt"
        p.write_text(subs.format_vtt([cue]), "utf-8")

        for source in ("constructor", "replace", "subtitle"):
            with self.subTest(source=source):
                if source == "replace":
                    self.assertTrue(w.replace_source([cue]))
                if source == "subtitle":
                    w.load_source(p)

                prompts = self._process(
                    w, ["# Тема\nСтатья", "0:00:00 Начало"])

                self.assertEqual(len(prompts), 2)
                self.assertIn("Иван: Тест!", prompts[0])
                self.assertIn("[0:00:02] Иван: Тест!", prompts[1])
                self.assertNotIn("[?]", "".join(prompts))
                self.assertEqual(w.cues[0].doubts, [])
                self.assertEqual(
                    (cue.text, cue.doubts),
                    ("Тест[?]!", [(0, 4, 2)]))

    def test_picker_alias(self):
        w = self._window()
        self.assertEqual(
            w.var_model.get(),
            "Моя модель — облако, текст уходит в интернет")
        self.assertEqual(
            w._model_ids[w.var_model.get()], "x:cloud")

    def test_f3_after_click(self):
        cues = [
            subs.Cue(t, t + 2, "Да", "Иван", [(0, 2, t + .6)])
            for t in (0, 10, 20, 30)
        ]
        e = editor.EditorWindow(
            self.root, transcript_cues=cues, embedded=True,
            model_store=self.store)
        self.addCleanup(e.finish_close)
        a = self._app()
        a.current_tab = a.editor_tab
        a.editor_window = e

        with mock.patch.object(e, "_seek_to") as seek, \
                mock.patch.object(e, "_cue_index_at", return_value=3):
            a._on_media_hotkey(NS(keysym="F3"))
            e._on_cue_click(NS(x=0, y=0))
            a._on_media_hotkey(NS(keysym="F3"))

            self.assertEqual(e.selected_index, 3)
            self.assertAlmostEqual(seek.call_args.args[0], 30.3)
            self.assertEqual(
                e.editor.get(*e.editor.tag_ranges("doubt_current")), "Да")

    def test_base_edit_error(self):
        bad = "https://api.kimi.com/coding/v1"
        before = self.store.get_provider("ollama")
        w = NS(
            store=self.store,
            _selected_id="ollama",
            var_base=mock.Mock(),
            _open_provider=mock.Mock(),
            _notify_change=mock.Mock(),
        )
        w.var_base.get.return_value = bad

        with mock.patch.object(mw, "messagebox") as dialogs:
            mw.ModelSettingsWindow._save_base(w)
            dialogs.showerror.assert_called_once()
            self.assertIn(
                "api.kimi.com", dialogs.showerror.call_args.args[1])

        self.assertEqual(self.store.get_provider("ollama"), before)
        w._notify_change.assert_not_called()
    def test_auto_discovered_subtitles_are_clean(self):
        media_path = self.folder / "Урок.mp4"
        media_path.write_bytes(b"")
        vtt = media_path.with_suffix(".vtt")
        vtt.write_text(subs.format_vtt([
            subs.Cue(2, 3, "Тест[?]!", "Иван")
        ]), "utf-8")
        before = vtt.read_bytes()

        w = self._window(media_path=media_path)
        self.assertEqual(w._ai_input(), "Иван: Тест!")
        self.assertEqual(w._timed_input(), "[0:00:02] Иван: Тест!")
        self.assertEqual(vtt.read_bytes(), before)
    def test_unreadable_settings_readd_and_picker(self):
        s = self.store
        s.add_catalog_provider("openai")
        s.update_provider("openai", base_url="https://old.invalid/v1")
        s.set_api_key("openai", "K")
        paths = (s.settings_path, s.credentials_path)
        before = [p.read_bytes() for p in paths]
        with _r6_deny("read_text", s.settings_path):
            self.store = _reopen(s)
        with mock.patch.object(models.urllib.request, "urlopen",
                               side_effect=lambda *a, **k: BytesIO(
                                   b'{"models":[{"name":"local"}]}')) as send:
            for _ in range(2):
                with self.assertRaises(models.ModelError):
                    self.store.add_catalog_provider("openai")
                self.assertIsNone(self.store.get_provider("openai"))
            w = self._window(transcript_text="Исходник")
            w.refresh_models()
            self.assertNotIn("openai", w._provider_ids.values())
            self.assertEqual(self.store.selected_model("ollama"), "local")
            prompts = self._process(w, ["# Тема\nСтатья"])
            self.assertEqual(len(prompts), 1)
            self.assertIn("Статья", w._result_text())
            send.assert_called_once()
            self.assertTrue(send.call_args.args[0].full_url.endswith("/api/tags"))
        self.assertEqual([p.read_bytes() for p in paths], before)
    # ROLLBACK: r4 — new/whosaid_models.py:540-541,847-861

    def test_startup_profile_warning(self):
        env = {"WHOSAID_MODEL_SETTINGS_FILE": str(self.store.settings_path),
               "WHOSAID_CREDENTIALS_FILE": str(self.store.credentials_path)}
        for denied in (False, True):
            with self.subTest(denied=denied), mock.patch.dict(os.environ, env), \
                    mock.patch.object(tempfile, "tempdir", str(self.folder)), \
                    mock.patch.object(tempfile, "TemporaryDirectory",
                                      return_value=NS(name=str(self.folder))), \
                    mock.patch.object(app.TkinterDnD, "Tk") as root, \
                    mock.patch.object(core, "cleanup_stale_temp"), \
                    mock.patch.object(core, "gpu_available", return_value=False), \
                    mock.patch.object(app.sysinfo, "Load"), \
                    mock.patch.object(threading.Thread, "start"), \
                    mock.patch.object(app.App, "_build_style"), \
                    mock.patch.object(app.App, "_enable_clipboard_paste"), \
                    mock.patch.object(app.App, "_center_window"), \
                    mock.patch.object(app.App, "_build",
                                      lambda a: setattr(a, "topbar", mock.Mock())):
                self.dialog.reset_mock()
                path = self.store.credentials_path if denied else self.folder / "unused"
                with _r6_deny("read_text", path):
                    a = app.App()
                callbacks = [c.args[1] for c in root.return_value.after.call_args_list
                             if c.args[0] == 1200]
                self.assertEqual(len(callbacks), int(denied))
                self.dialog.showwarning.assert_not_called()
                for callback in callbacks:
                    callback()
                if denied:
                    self.dialog.showwarning.assert_called_once_with(
                        "WhoSaid", wrap_message(models.PROFILE_UNREADABLE))
                else:
                    self.dialog.showwarning.assert_not_called()
                self.assertEqual(getattr(a.model_store, "profile_unreadable", False),
                                 denied)
    # ROLLBACK: r4 — new/whosaid_app.py:193-197 and new/whosaid_models.py:493-496

    def test_stored_bad_ollama_url(self):
        self.store._provider_ref("ollama").update(models=[], base_url="http://[::1")
        self.store.save()
        self.store = _reopen(self.store)
        with mock.patch.object(models.urllib.request, "urlopen") as send:
            try:
                w = self._window()
            except ValueError as exc:
                self.fail(f"Invalid URL prevented opening: {exc}")
            self.assertEqual(w._model_ids, {})
            send.assert_not_called()
    # ROLLBACK: r4 — new/whosaid_models.py:128-133,690-691

    def test_chapter_contributions(self):
        many = [subs.Cue(t, t + 2, "а" * 89)
                for t in list(range(0, 300, 3)) + list(range(298, 598, 3))]
        first = "0:04:57 Япервая"
        repeat = "0:04:57 Аповтор"
        start = "0:00:00 Старт"
        far = "0:59:59 Другая запись"
        for cues, n, replies, calls, expected, error in (
            (many, 3, [first, repeat], 2, None, "часть 2 из 2"),
            (many, 3, [first, repeat + "\n0:04:58 Вторая"], 2,
             "0:00:00 Вступление\n0:04:57 Япервая\n0:04:58 Вторая", ""),
            (_two_cues(), 2, [start, far], 2, None, "часть 2 из 2"),
            (_two_cues(), 2, [start, far + "\n0:01:00 Конец"], 2,
             start + "\n0:01:00 Конец", ""),
            ([subs.Cue(0, 120, "а" * 12001)], 2, [start, start], 0, None,
             "части 2 из 2 нет отметок"),
        ):
            with self.subTest(replies=replies):
                _chapter_case(self, cues, n, replies, calls, expected, error)
    # ROLLBACK: r4 — new/whosaid_ai.py:1268-1277,1287-1303

    def test_chapter_outside_own_fragment(self):
        _chapter_case(self, _two_cues(), 2,
                      ["0:01:20 Из будущего", "0:01:00 Последняя тема"], 1,
                      error="часть 1 из 2")
    # ROLLBACK: r5 — new/whosaid_ai.py:1232-1235,1268-1276

    def test_split_cue_cannot_invent_time(self):
        _chapter_case(self, [subs.Cue(0, 120, "а" * 12001)], 2,
                      ["0:00:00 Старт", "0:01:00 Выдуманная метка"], 0,
                      error="части 2 из 2 нет отметок")
    # ROLLBACK: r5 — new/whosaid_ai.py:1225-1231

    def test_distinct_chapter_clocks_near_boundary(self):
        replies = ["0:08:17 Первая", "0:08:18 Вторая"]
        for left, right, expected in (
            (497.46, 497.75, None),
            (497.499, 498.10, None),
            (497.46, 498.10, "0:00:00 Вступление\n" + "\n".join(replies)),
        ):
            with self.subTest(left=left, right=right):
                cues = [subs.Cue(i * 5, i * 5 + 2, "а" * 89) for i in range(98)]
                cues += [subs.Cue(t, t + 1, "б" * n)
                         for t, n in ((490, 174), (left, 4), (right, 22))]
                prompts = _chapter_case(self, cues, 1, replies, 2, expected,
                                        "часть 2 из 2")
                self.assertIn("[0:08:17] бббб", prompts[0])
                self.assertIn("[0:08:18] " + "б" * 22, prompts[1])
    # ROLLBACK: r5 — new/whosaid_ai.py:1292-1303 (497.499 and 498.10)

    def test_editor_construction_recovery(self):
        for denied in (False, True):
            with self.subTest(denied=denied):
                a = self._app()
                a.editor_window = None
                a.editor_tab = self.root
                a.model_store = self.store
                if denied:
                    path = self.store.settings_path
                    try:
                        with _r6_deny("read_text", path), _r6_deny("stat", path):
                            a.model_store = _reopen(self.store)
                    except OSError as exc:
                        self.fail(f"Profile prevented recovery: {exc}")
                    self.assertTrue(a.model_store.profile_unreadable)
                a.busy = True
                a.queue = queue.Queue()
                turn = core.Turn(0, "Иван", 0, 1, "Тест", [(0, 4, 0)])
                a.queue.put(("done", core.TranscriptResult([turn], "ru", 1, 1, 1, "m")))
                a.status.cget.return_value = ""
                self.dialog.reset_mock()
                self.dialog.askyesno.return_value = True
                out = self.folder / f"копия-{denied}.txt"
                with mock.patch.object(core, "output_path", side_effect=OSError("busy")), \
                        mock.patch.object(editor.tempfile, "TemporaryDirectory",
                                          side_effect=OSError("temp full")) as temp, \
                        mock.patch.object(app.filedialog, "asksaveasfilename",
                                          return_value=str(out)) as save:
                    a._poll()
                temp.assert_called_once_with(prefix="whosaid-editor-")
                self.dialog.showerror.assert_called_once()
                self.assertIn("temp full", self.dialog.showerror.call_args.args[1])
                self.dialog.askyesno.assert_called_once()
                msg = " ".join(self.dialog.askyesno.call_args.args[1].split())
                self.assertNotIn("Текст открыт в медиа редакторе", msg)
                self.assertIn("Сохранить расшифровку в другую папку сейчас?", msg)
                save.assert_called_once()
                self.assertEqual(out.read_text("utf-8-sig"), "Иван: Тест[?]\n")
                self.assertEqual(a.output_path, out)
                self.assertEqual(a._result_cues[0].text, "Тест")
                self.assertFalse(a.busy)
                a.root.after.assert_called_with(100, a._poll)
    # ROLLBACK: r5 — new/whosaid_models.py:379-385 (denied profile), recovery at new/whosaid_app.py:1137-1161

    def test_accepted_base_save_failure(self):
        s = self.store
        before = s.get_provider("ollama")
        old = before["base_url"]
        proposed = "https://new.invalid/v1"
        real_write = models._write_json
        for fail_at in (s.settings_path, s.credentials_path):
            with self.subTest(fail_at=fail_at):
                w = _base_form(s, proposed)
                writes, payloads, results = [], [], []
                started, done = threading.Event(), threading.Event()

                def resolve():
                    started.set()
                    try:
                        results.append(s.resolve_runtime("ollama", "x:cloud")["base_url"])
                    except Exception as exc:
                        results.append(exc)
                    finally:
                        done.set()

                thread = threading.Thread(target=resolve, daemon=True)

                def write(path, data, **kw):
                    writes.append(path)
                    if path == s.settings_path:
                        payloads.append(data["providers"]["ollama"]["base_url"])
                    if path == fail_at:
                        thread.start()
                        if not started.wait(3):
                            raise TimeoutError("resolver")
                        done.wait(0.5)
                        raise OSError("full")
                    return real_write(path, data, **kw)

                with mock.patch.object(models, "_write_json", write), \
                        mock.patch.object(mw, "messagebox") as dialogs:
                    mw.ModelSettingsWindow._save_base(w)
                    if thread.ident is not None:
                        thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(results, [old])
                self.assertEqual(writes, [s.credentials_path] + (
                    [s.settings_path] if fail_at == s.settings_path else []))
                self.assertEqual(payloads,
                                 [proposed] if fail_at == s.settings_path else [])
                dialogs.showerror.assert_called_once()
                self.assertIn("full", dialogs.showerror.call_args.args[1])
                w._open_provider.assert_not_called()
                w._notify_change.assert_not_called()
                for current in (s, _reopen(s)):
                    self.assertEqual(current.get_provider("ollama"), before)
                    rt = current.resolve_runtime("ollama", "x:cloud")
                    self.assertEqual(rt["base_url"], old)
    # ROLLBACK: r5 — new/whosaid_models.py:633-634,1054-1055 (pending save), rollback at new/whosaid_models.py:656-661

    def test_failed_url_edit_during_ollama_discovery(self):
        s = self.store
        old = "http://127.0.0.1:11434"
        s.update_provider("ollama", base_url=old, models=[])
        form = _base_form(s, "https://mistyped.invalid")
        discovery, pending, sent = (threading.Event() for _ in range(3))
        requests, workers, payloads = [], [], []
        real_thread, real_write = threading.Thread, models._write_json

        def spawn(*a, **kw):
            worker = real_thread(*a, **kw)
            workers.append(worker)
            return worker

        def transport(req, **kw):
            requests.append((req.full_url, req.data))
            if req.full_url.endswith("/api/tags"):
                if len(requests) > 1:
                    discovery.set()
                    if not pending.wait(5):
                        raise TimeoutError("settings")
                return BytesIO(b'{"models":[{"name":"local"}]}')
            sent.set()
            return BytesIO(json.dumps({"message": {"content": "# Тема\nСтатья"}}).encode())

        def write(path, data, **kw):
            if path != s.settings_path:
                return real_write(path, data, **kw)
            payloads.append(data["providers"]["ollama"]["base_url"])
            pending.set()
            sent.wait(1)
            raise OSError("full")

        with mock.patch.object(models.urllib.request, "urlopen", side_effect=transport), \
                mock.patch.object(mw, "messagebox") as dialogs:
            w = self._window(transcript_text="Секрет")
            s._ollama_cache = None
            try:
                with mock.patch.object(tw.threading, "Thread", spawn):
                    w._on_process()
                self.assertTrue(discovery.wait(5))
                with mock.patch.object(models, "_write_json", write):
                    mw.ModelSettingsWindow._save_base(form)
            finally:
                pending.set()
                for worker in workers:
                    worker.join(5)
            self.assertEqual(len(workers), 1)
            self.assertFalse(workers[0].is_alive())
            w._poll()
            self.assertEqual(payloads, ["https://mistyped.invalid"])
            dialogs.showerror.assert_called_once()
            self.assertIn("full", dialogs.showerror.call_args.args[1])
            self.assertEqual([url for url, _ in requests],
                             [old + "/api/tags"] * 2 + [old + "/api/chat"])
            self.assertIn("Секрет",
                          json.loads(requests[-1][1])["messages"][-1]["content"])
            self.assertIn("Статья", w._result_text())
            self.assertFalse(w._busy)
            self.dialog.showerror.assert_not_called()
            for live in (s, _reopen(s)):
                self.assertEqual(live.get_provider("ollama")["base_url"], old)
                self.assertEqual(live.resolve_runtime("ollama", "local")["base_url"],
                                 old)
    # ROLLBACK: r5 — new/whosaid_models.py:1054-1055,1066


if __name__ == "__main__":
    unittest.main(verbosity=2)
