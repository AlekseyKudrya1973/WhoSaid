# -*- coding: utf-8 -*-
"""Ядро WhoSaid: звук → текст → реплики по участникам.

Речь и участники считаются локально:
- речь в текст — faster-whisper (CTranslate2, модель Whisper);
- участники — диаризация sherpa-onnx (pyannote-сегментация + WeSpeaker).
ИИ-вычитка текста идёт через локальную Ollama или облачный Z.AI по выбору.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from whosaid_subtitles import mark_doubts

import ctranslate2
import sherpa_onnx
import soundfile as sf

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

APP_NAME = "WhoSaid"
APP_VERSION = "0.8.8"
DEFAULT_MODEL = "large-v3-turbo"
DEFAULT_LANGUAGE = None                 # None — определить язык автоматически
DEFAULT_THRESHOLD = 0.6                  # меньше — больше участников
# Слово с вероятностью Whisper ниже порога считается сомнительным: оно
# подсвечивается в медиа редакторе и помечается «[?]» в TXT.
DOUBT_THRESHOLD = 0.5
SEGMENTATION_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
)
EMBEDDING_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx"
)
SEGMENTATION_DIR_NAME = "sherpa-onnx-pyannote-segmentation-3-0"
EMBEDDING_FILE_NAME = "wespeaker_en_voxceleb_resnet34_LM.onnx"

Progress = Callable[[str, float], None]


def cleanup_stale_temp(root: Path | None = None,
                       max_age_seconds: float = 3600.0) -> int:
    """Удалить оставшиеся папки WhoSaid в TEMP старше указанного возраста."""
    base = Path(root) if root is not None else Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_seconds
    removed = 0
    try:
        candidates = list(base.glob("whosaid-*"))
    except OSError:
        return 0
    for path in candidates:
        try:
            if not path.is_dir() or path.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(path)
            removed += 1
        except OSError:
            continue
    return removed


def models_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / APP_NAME / "models"


def whisper_dir() -> Path:
    return models_dir() / "whisper"


def models_ready() -> bool:
    """Есть ли уже Whisper и модели определения участников."""
    whisper = whisper_dir()
    if not whisper.is_dir() or not any(whisper.rglob("model.bin")):
        return False
    return segmentation_model().is_file() and embedding_model().is_file()


def segmentation_model() -> Path:
    return models_dir() / SEGMENTATION_DIR_NAME / "model.onnx"


def embedding_model() -> Path:
    return models_dir() / EMBEDDING_FILE_NAME


@dataclass
class Turn:
    speaker_id: int | None
    speaker: str
    start: float
    end: float
    text: str
    # Сомнительные слова: (начало, конец в text, время начала слова).
    doubts: list = field(default_factory=list)


@dataclass
class TranscriptResult:
    turns: list[Turn]
    language: str
    language_probability: float
    duration: float
    speaker_count: int
    model: str


# ---------------------------------------------------------------------------
# ffmpeg и звук
# ---------------------------------------------------------------------------

def find_ffmpeg() -> Path:
    """ffmpeg ищется рядом с программой, затем в PATH."""
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)))
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    roots.append(Path(__file__).resolve().parent / "bin")
    for root in roots:
        candidate = root / "ffmpeg.exe"
        if candidate.is_file():
            return candidate
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    raise FileNotFoundError(
        "Не найден ffmpeg.exe рядом с программой. Положите его в папку WhoSaid."
    )


def extract_audio(source: str | Path, target: str | Path) -> Path:
    """Достать из аудио/видео моно 16 кГц WAV (без видео)."""
    source = Path(source)
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(find_ffmpeg()), "-hide_banner", "-loglevel", "error", "-y",
        # Первая звуковая дорожка — та же, что слушается в медиа редакторе
        # (whosaid_media.extract_audio). Без -map ffmpeg выбирает «лучшую»
        # дорожку сам, и в файле с несколькими дорожками текст был бы от
        # одной, а звук в редакторе — от другой.
        "-i", str(source), "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le", str(target),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    completed = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", creationflags=flags,
    )
    if completed.returncode != 0 or not target.is_file():
        raise RuntimeError(
            "ffmpeg не смог извлечь звук: "
            + (completed.stderr.strip() or f"код {completed.returncode}")
        )
    return target


# ---------------------------------------------------------------------------
# модели диаризации
# ---------------------------------------------------------------------------

def _human_download(url: str, target: Path, progress: Progress | None = None) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "WhoSaid"})
    with urllib.request.urlopen(request, timeout=120) as response, \
            temporary.open("wb") as output:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
            done += len(chunk)
            if progress and total:
                progress(f"Скачиваю модель: {target.name}",
                         min(1.0, done / total))
    temporary.replace(target)
    return target


def ensure_diarization_models(progress: Progress | None = None) -> None:
    """Скачать модели сегментации и голосовых отпечатков при первом запуске."""
    root = models_dir()
    seg_dir = root / SEGMENTATION_DIR_NAME
    if not segmentation_model().is_file():
        archive = root / "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
        _human_download(SEGMENTATION_URL, archive, progress)
        if progress:
            progress("Распаковываю модель сегментации…", 0.0)
        with tarfile.open(archive) as tar:
            tar.extractall(root)
        archive.unlink(missing_ok=True)
    if not segmentation_model().is_file():
        raise RuntimeError("Модель сегментации не распакована: " + str(seg_dir))

    embedding = embedding_model()
    if not embedding.is_file():
        _human_download(EMBEDDING_URL, embedding, progress)
    if not embedding.is_file():
        raise RuntimeError("Не скачана модель голосовых отпечатков: " + str(embedding))


# ---------------------------------------------------------------------------
# Whisper
# ---------------------------------------------------------------------------

_DLL_HANDLES: list[object] = []
_WHISPER_CACHE: dict[tuple[str, str, str], object] = {}


def _configure_cuda() -> list[Path]:
    """Добавить DLL NVIDIA (cublas/cudnn) из pip-пакетов в PATH."""
    if sys.platform != "win32":
        return []
    roots = [Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"]
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", "")) / "nvidia")
        exe_dir = Path(sys.executable).resolve().parent
        # Если exe лежит в папке проекта, рядом может быть .venv с CUDA.
        roots.append(exe_dir / ".venv" / "Lib" / "site-packages" / "nvidia")
        roots.append(exe_dir / "nvidia")
    dirs: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for part in ("cublas", "cudnn", "cuda_nvrtc"):
            for candidate in (
                root / part / "bin",
                root / part / part / "bin",
            ):
                if candidate.is_dir() and candidate not in dirs:
                    dirs.append(candidate)
    for folder in dirs:
        try:
            os.add_dll_directory(str(folder))
        except (AttributeError, OSError):
            pass
        path = os.environ.get("PATH", "")
        if str(folder) not in path:
            os.environ["PATH"] = str(folder) + os.pathsep + path
    return dirs


def gpu_available() -> bool:
    try:
        if ctranslate2.get_cuda_device_count() <= 0:
            return False
    except Exception:                       # noqa: BLE001
        return False
    # Если NVIDIA-библиотек нет ни в pip, ни в системе, честнее взять CPU.
    if sys.platform == "win32":
        return bool(_configure_cuda())
    return True


def _whisper_model(model_name: str, device: str, compute_type: str):
    key = (model_name, device, compute_type)
    cached = _WHISPER_CACHE.get(key)
    if cached is not None:
        return cached
    from faster_whisper import WhisperModel

    threads = max(1, min(8, os.cpu_count() or 4))
    model = WhisperModel(
        model_name,
        device=device,
        compute_type=compute_type,
        download_root=str(whisper_dir()),
        cpu_threads=threads,
    )
    _WHISPER_CACHE[key] = model
    return model


def _load_whisper(model_name: str, prefer_device: str = "auto"):
    device = (prefer_device or "auto").lower()
    if device == "cuda" or (device == "auto" and gpu_available()):
        _configure_cuda()
        try:
            return _whisper_model(model_name, "cuda", "float16"), "cuda"
        except Exception:                   # noqa: BLE001
            if device == "cuda":
                # Пользователь просил GPU, но CUDA не завелась — работаем,
                # чтобы файл не потерялся.
                pass
    return _whisper_model(model_name, "cpu", "int8"), "cpu"


def transcribe(wav_path: str | Path, model_name: str = DEFAULT_MODEL,
               language: str | None = DEFAULT_LANGUAGE,
               device: str = "auto", progress: Progress | None = None):
    """Вернуть (segments, info) faster-whisper с пословными метками времени."""
    wav_path = Path(wav_path)
    if progress:
        progress("Загружаю модель распознавания речи…", 0.0)
    model, used_device = _load_whisper(model_name, device)
    if progress:
        progress(f"Распознаю речь ({'GPU' if used_device == 'cuda' else 'CPU'})…", 0.0)
    segments_iter, info = model.transcribe(
        str(wav_path),
        language=language or None,
        vad_filter=True,
        beam_size=5,
        word_timestamps=True,
    )
    segments = []
    total = max(float(getattr(info, "duration", 0.0) or 0.0), 0.001)
    for segment in segments_iter:
        segments.append(segment)
        if progress:
            progress("Распознаю речь…", min(1.0, float(segment.end) / total))
    return segments, info


# ---------------------------------------------------------------------------
# Диаризация
# ---------------------------------------------------------------------------

def _resample_audio(audio, source_rate: int, target_rate: int):
    if source_rate == target_rate:
        return audio
    # Редкий случай: WAV пришёл не 16 кГц (обычно сюда попадает только
    # результат extract_audio). Линейная интерполяция без новых зависимостей.
    import numpy as np

    seconds = len(audio) / source_rate
    target_count = int(round(seconds * target_rate))
    if target_count <= 0:
        return audio
    source_x = np.linspace(0.0, seconds, num=len(audio), endpoint=False)
    target_x = np.linspace(0.0, seconds, num=target_count, endpoint=False)
    return np.interp(target_x, source_x, audio).astype("float32")


def diarize(wav_path: str | Path, num_speakers: int = 0,
            threshold: float = DEFAULT_THRESHOLD,
            progress: Progress | None = None) -> list[dict]:
    """Вернуть отрезки [{start, end, speaker}] без привязки к тексту."""
    ensure_diarization_models(progress)
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(segmentation_model()),
                window_shift_ratio=0.1,
            ),
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(embedding_model()),
        ),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=int(num_speakers) if int(num_speakers or 0) > 0 else -1,
            threshold=float(threshold),
        ),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not config.validate():
        raise RuntimeError("Модели диаризации не найдены или повреждены")
    diarizer = sherpa_onnx.OfflineSpeakerDiarization(config)

    audio, sample_rate = sf.read(str(wav_path), dtype="float32", always_2d=True)
    audio = audio[:, 0]
    target_rate = int(getattr(diarizer, "sample_rate", 16000) or 16000)
    audio = _resample_audio(audio, sample_rate, target_rate)

    def callback(done: int, total: int) -> int:
        if progress and total:
            progress("Определяю участников…", min(1.0, done / total))
        return 0

    result = diarizer.process(audio, callback=callback).sort_by_start_time()
    return [
        {"start": float(item.start), "end": float(item.end),
         "speaker": int(item.speaker)}
        for item in result
    ]


# ---------------------------------------------------------------------------
# Склейка
# ---------------------------------------------------------------------------

def _nearest_speaker(start: float, end: float, diarization: list[dict]):
    middle = (start + end) / 2.0
    if not diarization:
        return None
    best = min(
        diarization,
        key=lambda item: abs((item["start"] + item["end"]) / 2.0 - middle),
    )
    return best["speaker"]


def _speaker_for_word(start: float, end: float, diarization: list[dict]):
    if not diarization:
        return None
    best_speaker = None
    best_overlap = 0.0
    for item in diarization:
        overlap = min(end, item["end"]) - max(start, item["start"])
        if overlap > best_overlap:
            best_overlap = overlap
            best_speaker = item["speaker"]
    if best_speaker is not None:
        return best_speaker
    return _nearest_speaker(start, end, diarization)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _word_char(char: str) -> bool:
    """Буква, цифра или комбинируемый знак (часть буквы)."""
    return char.isalnum() or unicodedata.category(char).startswith("M")


def _join_words(words, threshold: float = DOUBT_THRESHOLD
                ) -> tuple[str, list[tuple[int, int, float]]]:
    """Собрать текст из слов Whisper и найти в нём сомнительные слова.

    Текст получается тот же, что _clean_text("".join(слова)): пробелы
    схлопываются, края обрезаются. Для каждого слова с вероятностью ниже
    порога запоминается его место в этом тексте (без знаков препинания по
    краям) и время начала.
    """
    out: list[str] = []
    length = 0
    pending_space = False
    doubts: list[tuple[int, int, float]] = []
    for word in words:
        piece = getattr(word, "word", "") or ""
        first = None
        for char in piece:
            if char.isspace():
                pending_space = length > 0
                continue
            if pending_space:
                out.append(" ")
                length += 1
                pending_space = False
            if first is None:
                first = length
            out.append(char)
            length += 1
        probability = getattr(word, "probability", None)
        if first is None or probability is None:
            continue
        try:
            doubtful = float(probability) < threshold
        except (TypeError, ValueError):
            continue
        if not doubtful:
            continue
        text_so_far = "".join(out)
        start, end = first, length
        # Знаки препинания по краям не подсвечиваются; комбинируемые знаки
        # (ё как е + U+0308, огласовки деванагари) — часть слова.
        while start < end and not _word_char(text_so_far[start]):
            start += 1
        while end > start and not _word_char(text_so_far[end - 1]):
            end -= 1
        if start < end:
            doubts.append((start, end, float(getattr(word, "start", 0.0) or 0.0)))
    return "".join(out), doubts


def build_turns(segments, diarization: list[dict]) -> list[Turn]:
    """Распределить слова Whisper по участникам и собрать реплики."""
    raw: list[Turn] = []
    for segment in segments:
        words = list(getattr(segment, "words", None) or [])
        words = [w for w in words if (getattr(w, "word", "") or "").strip()]
        if not words:
            text = _clean_text(getattr(segment, "text", ""))
            if not text:
                continue
            speaker = _nearest_speaker(segment.start, segment.end, diarization)
            raw.append(Turn(speaker, "", segment.start, segment.end, text))
            continue

        run: list = []
        run_speaker = None
        run_start = None
        run_end = None

        def flush():
            nonlocal run, run_speaker, run_start, run_end
            if not run:
                return
            text, doubts = _join_words(run)
            if text:
                raw.append(Turn(run_speaker, "", run_start, run_end, text,
                                doubts))
            run = []
            run_speaker = None
            run_start = None
            run_end = None

        for word in words:
            start = float(getattr(word, "start", segment.start))
            end = float(getattr(word, "end", segment.end))
            if end < start:
                start, end = end, start
            speaker = _speaker_for_word(start, end, diarization)
            if run and speaker != run_speaker:
                flush()
            if not run:
                run_speaker = speaker
                run_start = start
            run.append(word)
            run_end = end
        flush()

    labels: dict[int | None, str] = {}
    turns: list[Turn] = []
    for item in raw:
        if item.speaker_id not in labels:
            labels[item.speaker_id] = (
                f"Участник {len(labels) + 1}"
                if item.speaker_id is not None
                else "Не определён"
            )
        item.speaker = labels[item.speaker_id]
        turns.append(item)
    return turns


def format_time(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def transcript_text(turns: list[Turn], with_time: bool = True,
                    mark_doubtful: bool = True) -> str:
    """Текст расшифровки; сомнительные слова — с меткой «[?]»."""
    lines = []
    for turn in turns:
        stamp = f" [{format_time(turn.start)}]" if with_time else ""
        text = (mark_doubts(turn.text, getattr(turn, "doubts", None))
                if mark_doubtful else turn.text)
        lines.append(f"{turn.speaker}{stamp}: {text}")
    return "\n".join(lines)


def doubt_count(turns: list[Turn]) -> int:
    return sum(len(getattr(turn, "doubts", None) or []) for turn in turns)


def transcribe_file(source: str | Path, model_name: str = DEFAULT_MODEL,
                    language: str | None = DEFAULT_LANGUAGE,
                    device: str = "auto", num_speakers: int = 0,
                    threshold: float = DEFAULT_THRESHOLD,
                    progress: Progress | None = None) -> TranscriptResult:
    """Полный проход: файл → WAV → Whisper → диаризация → реплики."""
    source = Path(source)
    if not source.is_file():
        raise FileNotFoundError(str(source))

    def stage(message: str, fraction: float) -> None:
        if progress:
            progress(message, fraction)

    with tempfile.TemporaryDirectory(prefix="whosaid-") as temporary:
        wav_path = extract_audio(source, Path(temporary) / "audio.wav")
        stage("Звук извлечён", 0.05)
        segments, info = transcribe(
            wav_path, model_name=model_name, language=language,
            device=device, progress=lambda m, f: stage(m, 0.05 + 0.60 * f),
        )
        diar = diarize(
            wav_path, num_speakers=num_speakers, threshold=threshold,
            progress=lambda m, f: stage(m, 0.65 + 0.30 * f),
        )
        turns = build_turns(segments, diar)
        stage("Собираю реплики…", 0.98)
        speakers = {t.speaker_id for t in turns if t.speaker_id is not None}
        stage("Готово", 1.0)
        return TranscriptResult(
            turns=turns,
            language=str(getattr(info, "language", "") or ""),
            language_probability=float(getattr(info, "language_probability", 0.0) or 0.0),
            duration=float(getattr(info, "duration", 0.0) or 0.0),
            speaker_count=len(speakers),
            model=model_name,
        )


def output_path(source: str | Path) -> Path:
    """Рядом с исходником: «Имя (расшифровка).txt», без перезаписи."""
    source = Path(source)
    base = source.with_name(f"{source.stem} (расшифровка).txt")
    if not base.exists():
        return base
    for index in range(1, 1000):
        candidate = source.with_name(f"{source.stem} (расшифровка) ({index}).txt")
        if not candidate.exists():
            return candidate
    raise RuntimeError("Слишком много файлов с одинаковым именем рядом с исходником")
