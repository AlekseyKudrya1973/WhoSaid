# -*- coding: utf-8 -*-
"""Быстрые проверки ядра WhoSaid без загрузки моделей."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import whosaid_core as core


class CoreTests(unittest.TestCase):
    def test_format_time(self):
        self.assertEqual(core.format_time(0), "00:00")
        self.assertEqual(core.format_time(61), "01:01")
        self.assertEqual(core.format_time(3661), "1:01:01")

    def test_words_are_split_by_speaker(self):
        words = [
            NS(word="Привет ", start=0.0, end=1.0),
            NS(word="мир", start=1.0, end=2.0),
            NS(word="Как ", start=2.0, end=3.0),
            NS(word="дела", start=3.0, end=4.0),
        ]
        segment = NS(start=0.0, end=4.0, text="Привет мир Как дела", words=words)
        diarization = [
            {"start": 0.0, "end": 2.0, "speaker": 7},
            {"start": 2.0, "end": 4.0, "speaker": 3},
        ]
        turns = core.build_turns([segment], diarization)
        self.assertEqual([t.speaker for t in turns], ["Участник 1", "Участник 2"])
        self.assertEqual([t.text for t in turns], ["Привет мир", "Как дела"])
        self.assertAlmostEqual(turns[0].start, 0.0)
        self.assertAlmostEqual(turns[1].end, 4.0)

    def test_output_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Запись.mp4"
            source.write_bytes(b"")
            first = core.output_path(source)
            self.assertEqual(first.name, "Запись (расшифровка).txt")
            first.write_text("x", encoding="utf-8")
            second = core.output_path(source)
            self.assertEqual(second.name, "Запись (расшифровка) (1).txt")

    def test_cleanup_stale_temp_removes_old_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "whosaid-old"
            new = root / "whosaid-new"
            other = root / "other"
            old.mkdir()
            new.mkdir()
            other.mkdir()
            (old / "x").write_text("x", encoding="utf-8")
            old_time = time.time() - 7200
            os.utime(old, (old_time, old_time))
            removed = core.cleanup_stale_temp(root, 3600)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(other.exists())

    def test_models_ready_requires_whisper_and_diarization(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"LOCALAPPDATA": folder}
        ):
            self.assertFalse(core.models_ready())
            models = Path(folder) / core.APP_NAME / "models"
            whisper_model = (models / "whisper" /
                             "models--test" / "model.bin")
            whisper_model.parent.mkdir(parents=True)
            whisper_model.write_bytes(b"x")
            self.assertFalse(core.models_ready())
            segmentation = (models /
                            core.SEGMENTATION_DIR_NAME / "model.onnx")
            segmentation.parent.mkdir(parents=True)
            segmentation.write_bytes(b"x")
            embedding = models / core.EMBEDDING_FILE_NAME
            embedding.write_bytes(b"x")
            self.assertTrue(core.models_ready())

    def test_combining_marks(self):
        words = [
            NS(word=" «е\u0308»,", probability=.49, start=1),
            NS(word=" है!", probability=.1, start=2),
            NS(word=" да", probability=.5, start=3),
        ]
        text, marks = core._join_words(words)
        self.assertEqual(
            [(text[i:j], t) for i, j, t in marks],
            [("е\u0308", 1), ("है", 2)])
        self.assertEqual(
            core.mark_doubts(text, marks),
            "«е\u0308[?]», है[?]! да")

    def test_selftest_preserves_real_key(self):
        import whosaid_ai as ai
        import whosaid_models as models
        import whosaid_selftest as diag

        class EndProbe(BaseException):
            pass

        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
                "APPDATA": d,
                "WHOSAID_ZAI_KEY_FILE": "",
                "WHOSAID_MODEL_SETTINGS_FILE": "",
                "WHOSAID_CREDENTIALS_FILE": "",
        }):
            p = Path(d) / "WhoSaid" / "zai_key.txt"
            p.parent.mkdir()
            p.write_text("only", "utf-8")

            with patch.object(
                    core, "find_ffmpeg", side_effect=FileNotFoundError), \
                    patch.object(ai, "list_models", side_effect=EndProbe), \
                    patch.object(
                        models, "ModelStore", wraps=models.ModelStore
                    ) as ctor, \
                    self.assertRaises(EndProbe):
                diag.run_selftest()

            ctor.assert_called_once()
            self.assertIs(
                ctor.call_args.kwargs.get("migrate_profile"), False)
            self.assertEqual(p.read_text("utf-8"), "only")
            self.assertEqual(
                models.ModelStore().api_key("zai"), ("only", "stored"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
