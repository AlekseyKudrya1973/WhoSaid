# -*- coding: utf-8 -*-
"""Проверки ИИ-вычитки, разбора статьи и DOCX без обращения к Ollama."""
from __future__ import annotations

import tempfile
import unittest
import urllib.error
import io
from pathlib import Path
from unittest import mock

import whosaid_ai as ai
import whosaid_article as article
import whosaid_subtitles as subs

ARTICLE = """# Нобелевская премия
## Комментарий Бориса Штерна
_Выправленная дословная версия расшифровки. Проверка._
### Вступление
**А. Кудря.** Вопрос с термином[1].

**Б. Штерн.** Ответ на вопрос.

Продолжение ответа.
### Примечания
1. Термин — пояснение.
"""

from docx import Document

_R6_HEADER = "# Тема\n## Беседа\n_Вступление_"
_R6_FIRST = _R6_HEADER + "\nПервый текст."


def _article(*replies):
    src = "Текст" if len(replies) == 1 else "а" * 6500 + "\n" + "б" * 6500
    with mock.patch.object(ai.providers, "chat", side_effect=replies):
        return ai.process_text(src, "verbatim", "m", provider_settings={})


def _empty_continuation(case, reply):
    with case.assertRaises(ai.PartialResult) as caught:
        _article(_R6_FIRST, reply)
    exc = caught.exception
    case.assertEqual((exc.done, exc.total), (1, 2))
    case.assertIn("пуст", str(exc))
    case.assertIn("Первый текст.", exc.markdown)


class AiHelpersTests(unittest.TestCase):
    def test_labels_and_renaming(self):
        text = ("Участник 1 [00:11]: Здравствуйте.\n"
                "Участник 2 [00:20]: Как дела?\n"
                "продолжение реплики")
        self.assertEqual(ai.transcript_labels(text), ["Участник 1", "Участник 2"])
        renamed = ai.apply_names(text, {"Участник 1": "А. Кудря",
                                        "Участник 2": "Б. Штерн"})
        self.assertIn("А. Кудря: Здравствуйте.", renamed)
        self.assertIn("Б. Штерн: Как дела? продолжение реплики", renamed)
        self.assertNotIn("00:11", renamed)
        without_time = ai.apply_names(text, {})
        self.assertIn("Участник 1: Здравствуйте.", without_time)
        self.assertNotIn("00:11", without_time)
        self.assertEqual(ai.apply_names("просто текст", {}), "просто текст")

    def test_timed_cues_and_chapter_format(self):
        text = ("Участник 1 [00:11]: Здравствуйте.\n"
                "Участник 2 [00:20]: Как дела?\n"
                "продолжение реплики")
        cues = ai.parse_timed_cues(text)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0].start, 11.0)
        self.assertEqual(cues[0].speaker, "Участник 1")
        self.assertEqual(cues[1].text, "Как дела? продолжение реплики")
        self.assertEqual(ai.parse_timed_cues("просто текст"), [])
        self.assertEqual(ai.parse_clock("1:02:03"), 3723.0)
        self.assertEqual(ai.parse_clock("00:11"), 11.0)
        self.assertEqual(ai.chapter_clock(168), "0:02:48")
        lines = ai.cues_to_text(cues, names={"Участник 1": "А. Кудря"},
                                with_time=True)
        self.assertIn("[0:00:11] А. Кудря: Здравствуйте.", lines)
        self.assertIn("[0:00:20] Участник 2: Как дела?", lines)

    def test_parse_chapter_lines(self):
        chapters = ai.parse_chapter_lines(
            "0:00:00 Вступление\n"
            "0:02:48 - Подготовка к 30 января\n"
            "**0:07:23** Мини-лекция\n"
            "Мусор без времени\n")
        self.assertEqual(chapters, [
            (0.0, "Вступление"),
            (168.0, "Подготовка к 30 января"),
            (443.0, "Мини-лекция"),
        ])

    def test_chapters_cover_chunks_and_start_at_zero(self):
        cues = [
            subs.Cue(0.0, 60.0, "Вступление", "А. Кудря"),
            subs.Cue(60.0, 180.0, "Тема", "Б. Штерн"),
            subs.Cue(180.0, 300.0, "Ещё тема", "Б. Штерн"),
        ]
        with mock.patch.object(ai, "chat", return_value="0:01:30 Тема"):
            result = ai.generate_chapters(cues, "test-model")
        lines = result.strip().splitlines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(lines[0], "0:00:00 Вступление")
        self.assertIn("0:01:30 Тема", lines)

        with mock.patch.object(ai, "chat",
                               return_value="0:00:11 Вступление\n0:01:00 Тема"):
            result = ai.generate_chapters(cues, "test-model")
        lines = result.strip().splitlines()
        self.assertEqual(lines[0], "0:00:00 Вступление")
        self.assertEqual(sum("Вступление" in line for line in lines), 1)

    def test_probe_models_removes_failures(self):
        def probe(model, timeout):
            if model == "bad":
                raise ai.OllamaError("нет ответа")

        with mock.patch.object(ai, "_probe_one", side_effect=probe):
            working, failed = ai.probe_models(["good", "bad", "good2"])
        self.assertEqual(working, ["good", "good2"])
        self.assertEqual([item[0] for item in failed], ["bad"])

    def test_probe_cache_avoids_repeated_check(self):
        with mock.patch.object(ai, "probe_models",
                               return_value=(["good"], [])) as probe:
            with mock.patch.object(ai, "_PROBE_CACHE", None):
                first = ai.probe_models_cached(force=True)
                second = ai.probe_models_cached()
        self.assertEqual(first[0], ["good"])
        self.assertEqual(second[0], ["good"])
        self.assertEqual(probe.call_count, 1)

    def test_chunks_keep_all_lines(self):
        text = "\n".join(f"Иван: реплика номер {i}." for i in range(500))
        chunks = ai.split_chunks(text, 1000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1000 for chunk in chunks))
        joined = "\n".join(chunks)
        for i in (0, 100, 499):
            self.assertIn(f"реплика номер {i}.", joined)

    def test_prompt_modes(self):
        verbatim = ai.build_prompt("Иван: Привет", "verbatim", notes=False)
        literary = ai.build_prompt("Иван: Привет", "literary", notes=True,
                                   context="Иван — ведущий")
        self.assertIn("Дословная вычитка", verbatim)
        self.assertIn("Литературная редакция", literary)
        self.assertIn("добавь раздел", literary)
        self.assertIn("Иван — ведущий", literary)
        self.assertNotIn("добавь раздел", verbatim)
        self.assertIn("Примечания, сноски и пояснения не добавляй", verbatim)
        timed = ai.build_prompt("Иван: Привет", "verbatim",
                                with_time=True)
        self.assertIn("Сохраняй время", timed)
        self.assertNotIn("Не добавляй метки времени", timed)

    def test_align_cues(self):
        cues = [subs.Cue(0.0, 4.0, "Первая"), subs.Cue(4.0, 8.0, "Вторая"),
                subs.Cue(8.0, 10.0, "Третья")]
        diarization = [
            {"start": 0.0, "end": 4.0, "speaker": 7},
            {"start": 4.0, "end": 10.0, "speaker": 3},
        ]
        turns = ai.align_cues(cues, diarization)
        self.assertEqual(turns, [("Участник 1", "Первая"),
                                 ("Участник 2", "Вторая Третья")])

    def test_finalize_makes_header(self):
        raw = ("# Название\n## Литературная редакция комментария\n"
               "### Раздел\n**Иван.** Текст.")
        result = ai.finalize(raw, "verbatim", "Файл")
        lines = result.splitlines()
        self.assertEqual(lines[0], "# Название")
        self.assertTrue(lines[1].lower().startswith("## дословная"))
        self.assertTrue(lines[2].startswith("_"))
        self.assertIn("### Раздел", result)
        broken = ai.finalize("### Раздел\nТекст.", "literary", "Файл")
        self.assertTrue(broken.startswith("# Файл\n## Литературная редакция"))

    def test_process_text_uses_chunks_and_passes_names(self):
        long_text = "\n".join("Иван: " + "слово " * 80 for _ in range(40))
        calls = {"n": 0}

        def fake_chat(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return ("# Заголовок\n## Комментарий Ивана\n_Вступление._\n"
                        "### Часть\nТекст.")
            return "### Ещё одна часть\nТекст продолжения."

        with mock.patch.object(ai, "chat", side_effect=fake_chat) as chat:
            result = ai.process_text(long_text, "verbatim", "test-model",
                                     notes=True, title="Файл")
        self.assertGreater(chat.call_count, 1)
        self.assertEqual(chat.call_count,
                         len(ai.split_chunks(long_text, ai.CHUNK_CHARS)))
        self.assertIn("# Заголовок", result)
        self.assertIn("### Ещё одна часть", result)
        self.assertIn("Текст продолжения.", result)

    def test_chat_error_is_clear(self):
        with mock.patch.object(ai, "_request",
                               side_effect=ai.OllamaError("нет связи")):
            with self.assertRaises(ai.OllamaError):
                ai.list_models()

    def test_continuation_roles(self):
        first = "# Тема\n## Беседа\n_Вступление_\n### А\n*Да!*\nТекст"

        for line in ("*Да?*", "## Тема", "# Другая глава"):
            answer = line + "\nХвост"
            with self.subTest(line=line):
                self.assertEqual(
                    ai._strip_repeated_header(answer, first), answer)

        service = "Конечно, вот продолжение:\n"
        header = "# Тема\n## Беседа\n_Вступление_\n"
        self.assertEqual(
            ai._strip_repeated_header(service + header + "Хвост", first),
            "Хвост")
        self.assertEqual(
            ai._strip_repeated_header(service + "Хвост", first),
            service + "Хвост")

    def test_spoken_preamble(self):
        for lead in (
            "Трое вернулись.\nЧетвёртый сказал:",
            "Конечно, операция длилась два часа.",
        ):
            with self.subTest(lead=lead):
                result = ai.finalize(
                    lead + "\n# Глава\nТекст", "literary", "Файл")
                self.assertIn(lead, result)

        self.assertTrue(ai.finalize(
            "Вот статья:\n# Глава\nТекст", "literary", "Файл"
        ).startswith("# Глава\n"))

    def test_header_only_is_partial(self):
        h = "# Тема\n## Беседа\n_Вступление_"
        src = "а" * 6500 + "\n" + "б" * 6500

        with mock.patch.object(
                ai, "chat", side_effect=[h + "\n### А\nТело", h]), \
                self.assertRaises(ai.PartialResult) as cm:
            ai.process_text(src, "literary", "m")

        e = cm.exception
        self.assertEqual((e.done, e.total), (1, 2))
        self.assertIn("Тело", e.markdown)
        self.assertIn("пустой ответ", str(e))

    def test_second_chapter_chunk_required(self):
        cues = [
            subs.Cue(0, 30, "в" * 6400),
            subs.Cue(60, 90, "г" * 6400),
        ]
        for bad in ("   ", "Нет глав"):
            with self.subTest(bad=bad), mock.patch.object(
                    ai, "chat",
                    side_effect=["0:00:00 Начало", bad]) as chat:
                with self.assertRaisesRegex(
                        ai.OllamaError, "часть 2 из 2"):
                    ai.generate_chapters(cues, "m")
                self.assertEqual(chat.call_count, 2)
    def test_preserve_meaningful_header_differences(self):
        cases = [
            ("# Тема\n## Цена: 1,5\nТело",
             "## Цена: 1–5\nХвост"),
            ("# Тема\n## Беседа\n_План_\nТело",
             "* **План**\n* **Отчёт**"),
            ("# Тема\n## Беседа\n*Да!*\nПродолжение",
             "*Да?*\nХвост"),
        ]
        for first, continuation in cases:
            with self.subTest(continuation=continuation):
                self.assertEqual(
                    ai._strip_repeated_header(continuation, first),
                    continuation)

    def test_preserve_spoken_vot(self):
        for lead in (
            "Вот что он сказал:",
            "Ниже приведены показания свидетеля:",
        ):
            with self.subTest(lead=lead):
                result = ai.finalize(
                    lead + "\n# Глава\nТекст", "literary", "Файл")
                self.assertIn(lead, result)

    def test_timestamp_without_title_is_invalid(self):
        self.assertEqual(ai.parse_chapter_lines("0:01:00"), [])

    def test_literal_fences_through_ai_cleanup(self):
        for raw, expected in (
            ("```Hello world```", "Hello world"),
            ("```hello```", "hello"),
            ("```python\n# комментарий\n    __init__\n```",
             "# комментарий\n    __init__"),
            ('# Тема\n```python\nprint("**x:**")\n```',
             'print("**x:**")'),
        ):
            with self.subTest(raw=raw), mock.patch.object(
                    ai.providers, "chat", return_value=raw):
                result = ai.process_text(
                    "Исходник", "literary", "m", provider_settings={})
                self.assertIn(expected, article.markdown_to_plain(result))
    def test_service_lines_and_continuations(self):
        for lead in (
            "Вот вычитанный текст:", "Вот отредактированный вариант текста:",
            "Вот текст в формате Markdown:", "Вот продолжение вычитанного текста:",
            "Ниже представлен отредактированный текст:",
            "Here is the edited text in Markdown:", "Вот продолжение:",
            "Продолжение вычитки:", "Окончание расшифровки:",
        ):
            with self.subTest(lead=lead):
                md = ai.finalize(lead + "\n" + _R6_FIRST, "verbatim", "Файл")
                self.assertTrue(md.startswith("# Тема\n"))
                _empty_continuation(self, lead)
                _empty_continuation(self, lead + "\n\n" + _R6_HEADER)
                md = _article(_R6_FIRST, lead + "\n" + _R6_HEADER + "\nХвост.")
                self.assertEqual(md.count("# Тема"), 1)
                self.assertNotIn(lead, md)
                self.assertTrue(md.endswith("Хвост.\n"))
    # ROLLBACK: r4 — new/whosaid_ai.py:786-815,888-894,1063-1069

    def test_header_footnote(self):
        first = "# Тема\n## Условия\nТело"
        line = "## Условия*\nХвост"
        self.assertEqual(ai._strip_repeated_header(line, first), line)
        self.assertEqual(ai._strip_repeated_header("## **Условия**\nХвост", first),
                         "Хвост")
    # ROLLBACK: r4 — new/whosaid_ai.py:764-769

    def test_spoken_colon_before_repeated_header(self):
        for lead in ("[0:03:25] **Анна.** Он записал буквально:",
                     "Вот что я думаю:", "Четвёртый сказал:",
                     "**Анна.** Я прочту заголовок:", "### Пример:"):
            with self.subTest(lead=lead):
                tail = lead + "\n\n# Тема\nКонец."
                self.assertIn(tail, _article(_R6_FIRST, tail))
    # ROLLBACK: r5 — new/whosaid_ai.py:888-894

    def test_multiple_service_lines_before_header(self):
        pre = "Вот продолжение:\nНиже — текст:\n"
        _empty_continuation(self, pre + _R6_HEADER)
        md = _article(_R6_FIRST, pre + "Окончание текста:\n" + _R6_HEADER + "\nХвост.")
        self.assertEqual(md.count("# Тема"), 1)
        self.assertNotIn("Вот продолжение:", md)
        self.assertTrue(md.endswith("Хвост.\n"))
    # ROLLBACK: r5 — new/whosaid_ai.py:804-805,888-894

    def test_fence_pipeline(self):
        prefix = "<think>тайна</think>\n```md\n" + _R6_HEADER + "\n```\n\n"
        with tempfile.TemporaryDirectory() as folder:
            for opening, body, closing in (
                ("```python\n", "# ком\n    __init__", "\n```"),
                ("   ```python\n", '    print("**x:**")', "\n   ```"),
                ("````python\n", 'print("**y:**")', "\n````"),
                ("```", 'print("**z:**")', "```"),
                ("```python\n", 'print("<think>тест</think>")', "\n```"),
            ):
                with self.subTest(body=body):
                    literal = opening + body + closing
                    md = _article(prefix + literal)
                    self.assertTrue(md.startswith("# Тема\n"))
                    self.assertNotIn("тайна", md)
                    self.assertIn(literal, md)
                    blocks, _ = article.parse_blocks(md)
                    self.assertIn({"type": "code", "text": body}, blocks)
                    self.assertIn(body, article.markdown_to_plain(md))
                    path = article.save_docx(Path(folder) / "тест.docx", md)
                    matches = [p for p in Document(str(path)).paragraphs
                               if p.text == body]
                    self.assertEqual(len(matches), 1)
                    self.assertEqual(matches[0].runs[0].font.name, "Consolas")
    # ROLLBACK: r4 — new/whosaid_ai.py:283-288,943-946 and new/whosaid_article.py:63-85

    def test_fence_rewrite_only_in_prose(self):
        line = 'print("**x:**")'
        raw = "\n".join([_R6_HEADER, "**Анна:** Да.",
                         "   ```python", line, "   ```",
                         "````python", line, "````", "```" + line + "```"])
        md = ai.finalize(raw, "verbatim", "Файл")
        self.assertIn("**Анна.** Да.", md)
        self.assertEqual(md.count(line), 3)
        self.assertEqual(article.markdown_to_plain(md).count(line), 3)
    # ROLLBACK: r4 — new/whosaid_ai.py:943-946

    def test_empty_wrapper(self):
        for raw in ("```\n```", "```txt\n\n```"):
            with self.subTest(raw=raw), self.assertRaisesRegex(
                    ai.providers.ProviderError, "пуст"):
                _article(raw)
    # ROLLBACK: r4 — new/whosaid_ai.py:288,1063-1069

    def test_export_uses_shared_fence_rule(self):
        raw = "```txt\n**Да**\n```\n```python\n# ком\n    __init__\n```"
        with mock.patch.object(article, "classify_lines",
                               wraps=getattr(article, "classify_lines", None),
                               create=True) as spy:
            self.assertEqual(article.markdown_to_plain(raw),
                             "Да\n\n# ком\n    __init__\n")
            spy.assert_any_call(raw)
    # ROLLBACK: r4 — new/whosaid_article.py:101-110

    def test_empty_labelled_block(self):
        _empty_continuation(self, "```python\n```")
        with self.assertRaisesRegex(ai.providers.ProviderError, "пуст"):
            _article("```python\n  \n```")
        for raw in ("```python\nВот продолжение:\n```", "```Вот продолжение:```"):
            self.assertIn(raw, _article(_R6_FIRST, raw))
    # ROLLBACK: r5 — new/whosaid_ai.py:824-831,1063

    def test_longer_closing_fence(self):
        body = '# ком\nprint("**x:**")\n    __init__'
        raw = "```python\n" + body + "\n````"
        md = _article(_R6_HEADER + "\n" + raw)
        self.assertIn(raw, md)
        self.assertIn(body, article.markdown_to_plain(md))
    # ROLLBACK: r5 — new/whosaid_article.py:56-65,79

    def test_literal_trailing_spaces(self):
        body = "s = '''а  \nб'''"
        md = _article("```python\n" + body + "\n```")
        self.assertIn(body, md)
        self.assertIn(body, article.markdown_to_plain(md))
    # ROLLBACK: r5 — new/whosaid_ai.py:943-946 and new/whosaid_article.py:104-106

    def test_chapter_colon(self):
        self.assertEqual(ai.parse_chapter_lines("0:01:00: Вторая глава"),
                         [(60.0, "Вторая глава")])
        for raw in ("0:01:00", "0:01:00:", "0:01:00:01 Ошибка"):
            self.assertEqual(ai.parse_chapter_lines(raw), [])
    # ROLLBACK: r4 — new/whosaid_ai.py:1101-1105

    def test_unique_displayed_chapter_clocks(self):
        cues = [subs.Cue(t, t + 1, "Да") for t in (0, 60.55, 61.40)]
        with mock.patch.object(ai, "chat", return_value="0:01:00 Один\n0:01:01 Два"):
            out = ai.generate_chapters(cues, "m")
        self.assertEqual(out, "0:00:00 Вступление\n0:01:01 Один\n")
    # ROLLBACK: r5 — new/whosaid_ai.py:1292-1294


class ZaiTests(unittest.TestCase):
    def test_zai_request_uses_bearer_and_endpoint(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"choices":[{"message":{"content":"ok"}}]}'

        with mock.patch.object(ai.urllib.request, "urlopen",
                               return_value=FakeResponse()) as opened:
            result = ai._zai_request(
                "/chat/completions", {"model": "glm-4.7-flash"}, "sk-test")
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url,
                         ai.ZAI_BASE_URL + "/chat/completions")
        headers = {key.lower(): value
                   for key, value in request.header_items()}
        self.assertEqual(headers.get("authorization"), "Bearer sk-test")
        self.assertEqual(result["choices"][0]["message"]["content"], "ok")

    def test_zai_request_401_is_clear(self):
        error = urllib.error.HTTPError(
            ai.ZAI_BASE_URL + "/chat/completions", 401, "Unauthorized",
            {}, io.BytesIO(b'{"error":"bad key"}'))
        with mock.patch.object(ai.urllib.request, "urlopen",
                               side_effect=error):
            with self.assertRaises(ai.ZaiError) as caught:
                ai._zai_request("/chat/completions", {}, "bad")
        self.assertIn("не принял ключ", str(caught.exception))
        self.assertNotIn("bad", str(caught.exception))

    def test_chat_dispatches_to_zai(self):
        with mock.patch.object(
            ai, "_zai_request",
            return_value={"choices": [{"message": {"content": "Ответ"}}]},
        ) as request:
            result = ai.chat(
                "glm-4.7-flash", "Привет", provider=ai.PROVIDER_ZAI,
                api_key="secret")
        self.assertEqual(result, "Ответ")
        path, payload, key, _timeout = request.call_args.args
        self.assertEqual(path, "/chat/completions")
        self.assertEqual(payload["model"], "glm-4.7-flash")
        self.assertEqual(payload["messages"][1]["content"], "Привет")
        self.assertNotIn("top_p", payload)
        self.assertEqual(payload["max_tokens"], 8192)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(key, "secret")

    def test_probe_zai_model(self):
        with mock.patch.object(ai, "_zai_chat", return_value="ок") as chat:
            ai.probe_zai_model("glm-4.7-flash", "secret")
        self.assertEqual(chat.call_args.args[0], "glm-4.7-flash")
        self.assertIn("Ответь одним словом", chat.call_args.args[1][0]["content"])

    def test_zai_requires_key(self):
        with self.assertRaises(ai.ZaiError):
            ai._zai_request("/chat/completions", {}, "")

    def test_process_text_passes_provider(self):
        with mock.patch.object(
                ai, "chat",
                return_value="# Тест\n## Дословная редакция\n"
                             "_Вступление._\n### Раздел\nТекст.") as chat:
            ai.process_text("Иван: Привет.", "verbatim", "glm-4.7-flash",
                            provider=ai.PROVIDER_ZAI, api_key="key")
        self.assertEqual(chat.call_args.kwargs["provider"], ai.PROVIDER_ZAI)
        self.assertEqual(chat.call_args.kwargs["api_key"], "key")

    def test_generate_chapters_passes_provider(self):
        cues = [subs.Cue(0.0, 1.0, "Привет", "Иван")]
        with mock.patch.object(ai, "chat",
                               return_value="0:00:00 Вступление") as chat:
            ai.generate_chapters(cues, "glm-4.7-flash",
                                 provider=ai.PROVIDER_ZAI, api_key="key")
        self.assertEqual(chat.call_args.kwargs["provider"], ai.PROVIDER_ZAI)
        self.assertEqual(chat.call_args.kwargs["api_key"], "key")


class ArticleTests(unittest.TestCase):
    def test_parse_and_plain(self):
        blocks, numbers = article.parse_blocks(ARTICLE)
        self.assertEqual(blocks[0]["type"], "title")
        self.assertEqual(blocks[1]["type"], "subtitle")
        self.assertEqual(blocks[2]["type"], "intro")
        self.assertIn("Примечания", [b["text"] for b in blocks if b["type"] == "heading"])
        self.assertEqual(numbers, {1})
        plain = article.markdown_to_plain(ARTICLE)
        self.assertIn("А. Кудря. Вопрос с термином[1].", plain)
        self.assertIn("1. Термин — пояснение.", plain)
        self.assertNotIn("**", plain)

    def test_docx_styles(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest("python-docx не установлен")
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "article.docx"
            article.save_article(target, "docx", ARTICLE)
            document = Document(target)
            styles = [p.style.name for p in document.paragraphs]
            self.assertEqual(styles[0], "Title")
            self.assertEqual(styles[1], "Heading 1")
            self.assertEqual(styles[2], "Normal")
            self.assertTrue(document.paragraphs[2].runs[0].italic)
            speaker = next(p for p in document.paragraphs
                           if p.text.startswith("А. Кудря."))
            self.assertTrue(speaker.runs[0].bold)
            note = next(p for p in document.paragraphs
                        if "пояснение" in p.text)
            self.assertTrue(note.runs[0].bold)
            # Номер [1] в теле — надстрочный.
            body = next(p for p in document.paragraphs if "термином" in p.text)
            self.assertTrue(any(run.font.superscript and run.text == "1"
                                for run in body.runs))
            self.assertEqual(document.paragraphs[0].text, "Нобелевская премия")
            self.assertEqual(document.styles["Normal"].font.name, "Cambria")

    def test_txt_and_md_export(self):
        with tempfile.TemporaryDirectory() as folder:
            md = Path(folder) / "article.md"
            txt = Path(folder) / "article.txt"
            article.save_article(md, "md", ARTICLE)
            article.save_article(txt, "txt", ARTICLE)
            text = txt.read_text("utf-8-sig")
            self.assertIn("Нобелевская премия", text)
            self.assertNotIn("**", text)
            self.assertIn("Ответ на вопрос.", text)

    def test_timecodes_stay_plain_text(self):
        markdown = (
            "# Тема\n## Комментарий\n_Вступление._\n### Раздел\n"
            "[0:00:11] **А. Кудря.** Первая реплика.\n"
            "[0:00:20] **Б. Штерн.** Вторая реплика.\n"
        )
        blocks, _numbers = article.parse_blocks(markdown)
        body = [block for block in blocks if block["type"] == "paragraph"]
        self.assertEqual(len(body), 2)
        self.assertTrue(body[0]["text"].startswith("[0:00:11] **А. Кудря.**"))
        plain = article.markdown_to_plain(markdown)
        self.assertIn("[0:00:11] А. Кудря. Первая реплика.", plain)
        self.assertNotIn("**", plain)

    def test_emphasized_star_items(self):
        src = "* **Молоко**\n* *Вода*"
        blocks, _ = article.parse_blocks(src)
        self.assertEqual(
            [b["type"] for b in blocks], ["list_item", "list_item"])
        self.assertEqual(
            article.markdown_to_plain(src), "- Молоко\n- Вода\n")
        self.assertEqual(
            article.parse_blocks("_ Текст_")[0][0]["type"], "paragraph")

    def test_literal_and_article_fences(self):
        code = "def __init__(self):\n    # комментарий\n    pass"
        src = (
            "До.\n```Важное слово```\n\n```python\n" + code +
            "\n```\nПосле.\n```md\n### Тема\n**Да**\n```\n"
            "```\n*Хвост*"
        )
        self.assertEqual(
            article.markdown_to_plain(src),
            "До.\n\nВажное слово\n\n" + code +
            "\n\nПосле.\n\nТема\n\nДа\n\nХвост\n")

    def test_docx_code_and_lists(self):
        from docx import Document

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.docx"
            code = "    # тест\n    __init__"
            article.save_article(
                p, "docx",
                "* **Молоко**\n* *Вода*\n```python\n" + code + "\n```")
            a, b, c = Document(p).paragraphs
            self.assertEqual(
                [a.text, b.text], ["•\u00a0Молоко", "•\u00a0Вода"])
            self.assertTrue(a.runs[-1].bold)
            self.assertTrue(b.runs[-1].italic)
            self.assertEqual(c.text, code)
            self.assertEqual(c.runs[0].font.name, "Consolas")

if __name__ == "__main__":
    unittest.main(verbosity=2)
