# -*- coding: utf-8 -*-
"""Самопроверка WhoSaid: WhoSaid.exe --selftest."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

import whosaid_core as core


def run_selftest() -> int:
    lines: list[str] = []
    errors: list[str] = []
    checks = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        if not ok:
            errors.append(name)

    # ffmpeg
    try:
        ffmpeg = core.find_ffmpeg()
        completed = subprocess.run(
            [str(ffmpeg), "-version"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        check("ffmpeg", completed.returncode == 0, str(ffmpeg))
    except Exception as exc:                       # noqa: BLE001
        check("ffmpeg", False, str(exc))

    # движки
    try:
        import ctranslate2
        import faster_whisper  # noqa: F401
        check("faster-whisper / CTranslate2", True,
              f"CTranslate2 {ctranslate2.__version__}; "
              f"CUDA-устройств: {ctranslate2.get_cuda_device_count()}; "
              f"GPU-режим приложения: {'да' if core.gpu_available() else 'нет (CPU)'}")
    except Exception as exc:                       # noqa: BLE001
        check("faster-whisper / CTranslate2", False, str(exc))

    try:
        import sherpa_onnx
        check("sherpa-onnx", True, getattr(sherpa_onnx, "__version__", "?"))
    except Exception as exc:                       # noqa: BLE001
        check("sherpa-onnx", False, str(exc))

    try:
        import av
        import sounddevice
        import docx
        check("редактор", True,
              f"av {av.__version__}, sounddevice {sounddevice.__version__}, "
              f"python-docx {docx.__version__}")
    except Exception as exc:                       # noqa: BLE001
        check("редактор", False, str(exc))

    try:
        from whosaid_subtitles import Cue, export_file
        with tempfile.TemporaryDirectory() as folder:
            cues = [Cue(0.0, 1.5, "Проверка"), Cue(2.0, 3.5, "Экспорта")]
            outputs = []
            for extension, kind in ((".srt", "srt"), (".vtt", "vtt")):
                target = Path(folder) / ("selftest" + extension)
                export_file(target, kind, cues)
                outputs.append(target)
            check("экспорт субтитров", all(p.is_file() and p.stat().st_size > 0
                                            for p in outputs),
                  "SRT, VTT")
    except Exception as exc:                       # noqa: BLE001
        check("экспорт редактора", False, str(exc))

    # ИИ-вычитка: запрос, разбор Markdown и DOCX (без обращения к Ollama)
    try:
        from whosaid_ai import build_prompt
        from whosaid_article import save_article
        prompt = build_prompt("Иван: Привет", "verbatim")
        with tempfile.TemporaryDirectory() as folder:
            markdown = (
                "# Проверка\n## Комментарий\n_Вступление._\n"
                "### Раздел\n**Иван.** Реплика.\n### Примечания\n1. Пояснение.\n"
            )
            docx_path = Path(folder) / "article.docx"
            txt_path = Path(folder) / "article.txt"
            save_article(docx_path, "docx", markdown)
            save_article(txt_path, "txt", markdown)
            from docx import Document
            document = Document(docx_path)
            styles = [p.style.name for p in document.paragraphs]
            body = next(p for p in document.paragraphs
                        if p.text.startswith("Иван."))
            ok = ("Title" in styles and "Heading 1" in styles
                  and "Heading 2" in styles and bool(body.runs)
                  and body.runs[0].bold and txt_path.stat().st_size > 0)
        check("ИИ-вычитка: запрос и DOCX",
              "Дословная вычитка" in prompt and "### Название раздела" in prompt
              and ok, "заголовки, жирная подпись, примечания")
    except Exception as exc:                       # noqa: BLE001
        check("ИИ-вычитка: запрос и DOCX", False, str(exc))

    # Тайм-коды: разбор времени и формат глав (без обращения к Ollama)
    try:
        import whosaid_ai as ai
        cues = ai.parse_timed_cues(
            "Участник 1 [00:11]: Привет.\nУчастник 2 [00:20]: Ответ.")
        chapters = ai.parse_chapter_lines(
            "0:00:00 Вступление\n0:02:48 Подготовка к 30 января")
        ok = (len(cues) == 2 and cues[0].speaker == "Участник 1"
              and cues[0].start == 11.0
              and ai.chapter_clock(168) == "0:02:48"
              and chapters == [(0.0, "Вступление"), (168.0, "Подготовка к 30 января")])
        check("тайм-коды: разбор и формат", ok, "0:02:48 Название")
    except Exception as exc:                       # noqa: BLE001
        check("тайм-коды: разбор и формат", False, str(exc))

    # Z.AI: разбор ответа и модель по умолчанию (без обращения к сети)
    try:
        import whosaid_ai as ai
        content = ai._zai_content(
            {"choices": [{"message": {"content": "ок"}}]})
        check("Z.AI: разбор ответа",
              content == "ок" and ai.ZAI_DEFAULT_MODEL in ai.zai_models(),
              ai.ZAI_DEFAULT_MODEL)
    except Exception as exc:                       # noqa: BLE001
        check("Z.AI: разбор ответа", False, str(exc))

    # Каталог провайдеров и хранилище моделей (без сети)
    try:
        import whosaid_models as model_settings
        with tempfile.TemporaryDirectory() as folder:
            store = model_settings.ModelStore(
                settings_path=Path(folder) / "models.json",
                credentials_path=Path(folder) / "credentials.json",
                migrate_profile=False,   # не трогать ключи профиля пользователя
            )
            store.add_catalog_provider("openai")
            count = len(store.effective_models("openai"))
            has_providers = len(store.catalog.get("providers", {})) > 20
        check("каталог провайдеров и модели",
              has_providers and count > 0,
              f"провайдеров: {len(store.catalog.get('providers', {}))}; "
              f"моделей OpenAI: {count}")
    except Exception as exc:                       # noqa: BLE001
        check("каталог провайдеров и модели", False, str(exc))

    # Ollama — необязательная внешняя программа; её отсутствие не ошибка
    # самого WhoSaid, но важно для ИИ-вычитки.
    try:
        import whosaid_ai
        try:
            models = whosaid_ai.list_models()
            check("Ollama", True, f"доступна, моделей: {len(models)}")
        except Exception as exc:                   # noqa: BLE001
            check("Ollama", True,
                  f"не запущена — ИИ-вычитка недоступна ({exc})")
    except Exception as exc:                       # noqa: BLE001
        check("Ollama", False, str(exc))

    # отдельный процесс (нужен, чтобы диаризация не блокировала окно)
    try:
        import multiprocessing
        from whosaid_worker import ping
        context = multiprocessing.get_context("spawn")
        ping_queue = context.Queue()
        ping_process = context.Process(target=ping, args=(ping_queue,), daemon=True)
        ping_process.start()
        answer = ping_queue.get(timeout=60)
        ping_process.join(timeout=10)
        check("отдельный процесс", answer == "pong",
              "spawn / freeze_support работают")
        ping_queue.close()
    except Exception as exc:                       # noqa: BLE001
        check("отдельный процесс", False, str(exc))

    # модели (могут скачаться при первом запуске)
    try:
        if core.segmentation_model().is_file() and core.embedding_model().is_file():
            config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
                segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                    pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                        model=str(core.segmentation_model()))),
                embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(core.embedding_model())),
                clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.6),
            )
            check("модели диаризации", bool(config.validate()),
                  "сегментация и отпечатки на месте")
        else:
            check("модели диаризации", True,
                  "ещё не скачаны — скачаются при первом запуске")
        whisper_models = core.whisper_dir()
        check("модель Whisper", True,
              "есть локально" if whisper_models.is_dir() and any(whisper_models.iterdir())
              else "ещё не скачана — скачается при первом запуске")
    except Exception as exc:                       # noqa: BLE001
        check("модели", False, str(exc))

    # разбиение слов по говорящим — на синтетическом примере
    try:
        words = [NS(word="Привет ", start=0.0, end=1.0),
                 NS(word="мир", start=1.0, end=2.0),
                 NS(word="Как ", start=2.0, end=3.0),
                 NS(word="дела", start=3.0, end=4.0)]
        segment = NS(start=0.0, end=4.0, text="Привет мир Как дела", words=words)
        turns = core.build_turns(
            [segment],
            [{"start": 0.0, "end": 2.0, "speaker": 0},
             {"start": 2.0, "end": 4.0, "speaker": 1}],
        )
        check("разбиение реплик", [t.speaker for t in turns]
              == ["Участник 1", "Участник 2"]
              and [t.text for t in turns] == ["Привет мир", "Как дела"])
    except Exception as exc:                       # noqa: BLE001
        check("разбиение реплик", False, str(exc))

    lines.append(f"WhoSaid {core.APP_VERSION}")
    for name, ok, detail in checks:
        lines.append(f"{'OK ' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    lines.append("")
    lines.append("ИТОГ: " + ("OK" if not errors else "ОШИБКИ: " + ", ".join(errors)))
    report = Path(tempfile.gettempdir()) / "whosaid-selftest.txt"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        print("\n".join(lines))
    except Exception:                              # noqa: BLE001
        pass
    return 0 if not errors else 1
