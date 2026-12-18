# -*- coding: utf-8 -*-
"""Отдельный процесс WhoSaid: чтобы sherpa-onnx не блокировал окно."""
from __future__ import annotations

from pathlib import Path

import whosaid_core as core


def ping(output_queue) -> None:
    """Короткая проверка, что отдельный процесс запускается в собранном exe."""
    output_queue.put("pong")


def run_job(source: str, model: str, language: str | None,
            speaker_count: int, device: str, output_queue) -> None:
    try:
        result = core.transcribe_file(
            Path(source), model_name=model, language=language,
            num_speakers=speaker_count, device=device,
            progress=lambda message, fraction: output_queue.put(
                ("progress", message, fraction)),
        )
        output_queue.put(("done", result))
    except Exception as exc:                      # noqa: BLE001
        output_queue.put(("error", str(exc)))
