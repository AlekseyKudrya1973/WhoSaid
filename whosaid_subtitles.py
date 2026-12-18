# -*- coding: utf-8 -*-
"""Субтитры WhoSaid: чтение SRT/VTT/SBV, правка и экспорт в текст/DOCX."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

SUBTITLE_EXTENSIONS = (".srt", ".vtt", ".sbv")
# Слово, в котором Whisper не уверен (вероятность ниже порога ядра), в TXT
# помечается так: «слово[?]». При чтении TXT в текстовый редактор метки
# снимаются, чтобы не уйти в ИИ.
DOUBT_MARK = "[?]"
_TIME = r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?"
_RANGE_RE = re.compile(
    r"^\s*" + _TIME + r"\s*(?:-->|,)\s*" + _TIME + r"(?:\s+.*)?$", re.IGNORECASE
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{\\[^}]+\}")
# Голос в WebVTT: «<v Иван>текст» или «<v.loud Иван>текст</v>».
_VTT_VOICE_TAG_RE = re.compile(r"<v(?:\.[^\s>]*)?\s+[^>]+>")
# Реплика с несколькими голосами по кусочкам: открывающий тег голоса (имя),
# «</v>» или текст между тегами.
_VTT_VOICE_TOKEN_RE = re.compile(
    r"<v(?:\.[^\s>]*)?\s+([^>]+)>|(</v>)|((?:(?!<v[\s.]|</v>).)+)",
    re.DOTALL)
_BLANK_LINES_RE = re.compile(r"\n\s*\n+")
# Код языка в имени субтитра: «Имя.ru.srt», «Имя.en-US.srt», «Имя (ru).srt».
_LANG = r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,4})?"


class SubtitleError(ValueError):
    """Не удалось понять файл субтитров."""


@dataclass
class Cue:
    start: float
    end: float
    text: str
    # Имя говорящего (из расшифровки WhoSaid); у обычных SRT/VTT/SBV пусто.
    speaker: str = ""
    # Сомнительные слова: (начало, конец в text, время слова в секундах).
    # Только у свежей расшифровки WhoSaid; после правки реплики очищаются.
    doubts: list = field(default_factory=list)


def mark_doubts(text: str, doubts) -> str:
    """Вставить «[?]» после каждого сомнительного слова."""
    result = text or ""
    for start, end, *_rest in sorted(doubts or [], key=lambda d: d[0], reverse=True):
        if 0 <= start < end <= len(result):
            result = result[:end] + DOUBT_MARK + result[end:]
    return result


def strip_doubt_marks(text: str | None) -> str | None:
    """Снять метки «[?]», поставленные WhoSaid в TXT."""
    if text is None:
        return None
    return text.replace(DOUBT_MARK, "")


def _seconds(hours: str | None, minutes: str, seconds: str,
             fraction: str | None) -> float:
    value = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    if fraction:
        value += int(fraction.ljust(3, "0")[:3]) / 1000.0
    return float(value)


def _range_from_line(line: str) -> tuple[float, float] | None:
    match = _RANGE_RE.match(line)
    if not match:
        return None
    groups = match.groups()
    start = _seconds(groups[0], groups[1], groups[2], groups[3])
    end = _seconds(groups[4], groups[5], groups[6], groups[7])
    if end < start:
        start, end = end, start
    return start, end


def _decode(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def parse_subtitles(path: str | Path) -> list[Cue]:
    """Прочитать SRT/VTT/SBV. Порядок реплик — по времени начала."""
    path = Path(path)
    lines = _decode(path).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[Cue] = []
    index = 0
    while index < len(lines):
        span = _range_from_line(lines[index])
        if span is None:
            index += 1
            continue
        start, end = span
        index += 1
        text_lines: list[str] = []
        while index < len(lines) and lines[index].strip():
            if _range_from_line(lines[index]) is not None:
                break
            text_lines.append(lines[index].strip())
            index += 1
        text = "\n".join(text_lines).strip()
        speaker = ""
        if _VTT_VOICE_TAG_RE.search(text):
            # Голос действует до «</v>» или до следующего голоса; текст после
            # «</v>» — без имени («<v Анна></v>Ремарка» — ремарка не Анны).
            # Каждый кусок между тегами — отдельная часть: соседние «<v Анна>»
            # не склеиваются в одно слово.
            parts: list[tuple[str, str]] = []
            current = ""
            for match in _VTT_VOICE_TOKEN_RE.finditer(text):
                name, close, words = match.group(1), match.group(2), match.group(3)
                if name is not None:
                    current = name.strip()
                elif close:
                    current = ""
                elif words and words.strip():
                    parts.append((current, words.strip()))
            if len(parts) == 1 and parts[0][0]:
                # Вся реплика — один голос: имя идёт в поле говорящего.
                speaker, text = parts[0]
            else:
                # Несколько голосов или голос с ремаркой: имя одного не
                # приписываем всем — каждая часть строкой «Имя: текст».
                text = "\n".join(f"{who}: {words}" if who else words
                                 for who, words in parts)
        if text:
            cues.append(Cue(start, end, text, speaker))
    if not cues:
        raise SubtitleError(
            "В файле не найдены субтитры с временем (нужен SRT, VTT или SBV).")
    cues.sort(key=lambda cue: cue.start)
    return cues


def _clean(text: str) -> str:
    text = _HTML_TAG_RE.sub("", text)
    text = _ASS_TAG_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def format_clock(seconds: float) -> str:
    total = max(0, int(round(float(seconds))))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _vtt_time(seconds: float) -> str:
    return _srt_time(seconds).replace(",", ".")


def _cue_text(cue: Cue) -> str:
    """Текст реплики для файла субтитров.

    Пустая строка в SRT/VTT/SBV — конец блока: плееры обрывают реплику, а
    при повторном чтении теряется её хвост. Поэтому пустые строки внутри
    реплики схлопываются в один перенос.
    """
    text = (cue.text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return _BLANK_LINES_RE.sub("\n", text)


def format_srt(cues: list[Cue], with_speakers: bool = False) -> str:
    """SRT; с with_speakers имя говорящего пишется префиксом «Имя: »."""
    blocks = []
    for number, cue in enumerate(cues, 1):
        text = _cue_text(cue)
        if with_speakers and cue.speaker:
            text = f"{cue.speaker}: {text}"
        blocks.append(
            f"{number}\n{_srt_time(cue.start)} --> {_srt_time(cue.end)}\n{text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def format_vtt(cues: list[Cue]) -> str:
    """WebVTT; имя говорящего — стандартным тегом голоса <v Имя>."""
    blocks = ["WEBVTT"]
    for cue in cues:
        text = _cue_text(cue)
        speaker = re.sub(r"[<>\n]", " ", cue.speaker or "").strip()
        if speaker:
            text = f"<v {speaker}>{text}</v>"
        blocks.append(f"{_vtt_time(cue.start)} --> {_vtt_time(cue.end)}\n{text}")
    return "\n\n".join(blocks) + "\n"


def format_sbv(cues: list[Cue]) -> str:
    blocks = []
    for cue in cues:
        start = _srt_time(cue.start).replace(",", ".")
        end = _srt_time(cue.end).replace(",", ".")
        blocks.append(f"{start},{end}\n{_cue_text(cue)}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def text_blocks(cues: list[Cue], with_time: bool = False) -> list[str]:
    blocks = []
    for cue in cues:
        text = _clean(cue.text)
        if not text:
            continue
        blocks.append(f"[{format_clock(cue.start)}] {text}" if with_time else text)
    return blocks


def export_file(path: str | Path, format_name: str, cues: list[Cue],
                with_time: bool = False, title: str | None = None) -> Path:
    """Сохранить результат: txt, md, docx, srt, vtt или sbv."""
    path = Path(path)
    suffix = path.suffix.lower()
    kind = format_name.lower()
    with_speakers = kind == "srt-names"
    if kind == "srt-names":
        kind = "srt"
    # Расширение, введённое пользователем, главнее выбранного формата
    # (так же, как при сохранении статьи).
    if suffix in {".srt", ".vtt", ".sbv"}:
        kind = suffix[1:]
    if kind in {"srt", "vtt", "sbv"}:
        if kind == "vtt":
            path.write_text(format_vtt(cues), encoding="utf-8")
        elif kind == "sbv":
            path.write_text(format_sbv(cues), encoding="utf-8-sig")
        else:
            path.write_text(format_srt(cues, with_speakers=with_speakers),
                            encoding="utf-8-sig")
        return path

    blocks = text_blocks(cues, with_time=with_time)
    if suffix == ".docx" or kind == "docx":
        from docx import Document

        document = Document()
        if title:
            document.add_heading(title, level=1)
        for block in blocks:
            document.add_paragraph(block)
        document.save(str(path))
        return path

    if suffix == ".md" or kind == "md":
        parts = []
        if title:
            parts.append(f"# {title}")
        parts.extend(blocks)
        path.write_text("\n\n".join(parts) + ("\n" if parts else ""), encoding="utf-8")
        return path

    path.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8-sig")
    return path


def find_subtitle_for(media_path: str | Path) -> Path | None:
    """Найти субтитр с тем же именем, что у видео/аудио."""
    media_path = Path(media_path)
    for extension in SUBTITLE_EXTENSIONS:
        for candidate in (media_path.with_suffix(extension),
                          media_path.with_suffix(extension.upper())):
            if candidate.is_file():
                return candidate
    # Только «Имя.ru.srt» и «Имя (ru).srt»: маска «Имя*» подхватывала чужие
    # файлы («Урок 1» → «Урок 10.srt»), а скобки в имени glob читал как
    # класс символов. Имя сравнивается как есть, без шаблонов.
    # «(редакция)» — имя, которое предлагает сам медиа редактор при сохранении.
    stem = re.escape(media_path.stem)
    pattern = re.compile(
        rf"^{stem}(?:\.{_LANG}| \((?:{_LANG}|редакция)\))"
        rf"(?:{'|'.join(re.escape(e) for e in SUBTITLE_EXTENSIONS)})$",
        re.IGNORECASE)
    try:
        names = sorted(entry.name for entry in media_path.parent.iterdir())
    except OSError:
        return None
    for extension in SUBTITLE_EXTENSIONS:          # порядок форматов — как выше
        for name in names:
            if name.lower().endswith(extension) and pattern.match(name):
                candidate = media_path.parent / name
                if candidate.is_file():
                    return candidate
    return None
