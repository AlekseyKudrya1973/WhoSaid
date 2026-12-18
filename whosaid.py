# -*- coding: utf-8 -*-
"""WhoSaid — локальная расшифровка аудио/видео по участникам (консоль)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import whosaid_core as core


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="whosaid",
        description="Аудио/видео → текст, разбитый по участникам (локально).",
    )
    parser.add_argument("source", help="аудио- или видеофайл")
    parser.add_argument("-o", "--output", help="куда сохранить TXT (по умолчанию рядом с исходником)")
    parser.add_argument("--model", default=core.DEFAULT_MODEL,
                        help=f"модель Whisper (по умолчанию {core.DEFAULT_MODEL})")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto",
                        help="где считать речь (по умолчанию auto)")
    parser.add_argument("--language", default="",
                        help="код языка (ru, en, …); пусто — определить самому")
    parser.add_argument("--speakers", type=int, default=0,
                        help="известное число участников; 0 — определить самому")
    parser.add_argument("--threshold", type=float, default=core.DEFAULT_THRESHOLD,
                        help="порог кластеризации: меньше — больше участников")
    parser.add_argument("--no-time", action="store_true",
                        help="не добавлять метки времени к репликам")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = make_parser().parse_args(argv)
    language = args.language.strip() or None
    last = {"message": "", "percent": -1}

    def progress(message: str, fraction: float) -> None:
        percent = int(round(fraction * 100))
        if message != last["message"] or percent != last["percent"]:
            print(f"[{percent:3d}%] {message}", flush=True)
            last["message"] = message
            last["percent"] = percent

    try:
        result = core.transcribe_file(
            args.source, model_name=args.model, language=language,
            device=args.device, num_speakers=args.speakers,
            threshold=args.threshold, progress=progress,
        )
        text = core.transcript_text(result.turns, with_time=not args.no_time)
        target = Path(args.output) if args.output else core.output_path(args.source)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((text + "\n") if text else "Речь не распознана.\n",
                          encoding="utf-8-sig")
    except Exception as exc:                          # noqa: BLE001
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    print(f"Язык: {result.language or '—'} "
          f"({result.language_probability:.0%}), "
          f"участников: {result.speaker_count}, "
          f"длительность: {core.format_time(result.duration)}")
    print(f"Сохранено: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
