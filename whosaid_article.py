# -*- coding: utf-8 -*-
"""Статья из Markdown-ответа ИИ: разбор, DOCX/TXT/MD-сохранение.

Word-файл оформляется как в принятых текстах: Cambria, заголовок Title,
подзаголовок Heading 1, разделы Heading 2, курсивное вступление, абзацы по
ширине, подписи говорящих жирным, номера примечаний — надстрочными.
"""
from __future__ import annotations

import re
from pathlib import Path

_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_NOTE_START = re.compile(r"^\s*(?:\[(\d+)\]|(\d+)[.)])\s+(.*)$")
# Группы: 2 — номер примечания, 3 — курсив *…*, 4 — курсив _…_.
# Курсив — только одиночные звёздочки/подчёркивания на границе слова:
# «2 * 3 * 4» и snake_case курсивом не становятся.
_INLINE = re.compile(
    r"(\*\*.+?\*\*|__.+?__|`[^`]+`|\[(\d+)\]"
    r"|(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])"
    r"|(?<![\w_])_(?![\s_])(.+?)(?<![\s_])_(?![\w_]))")
_TIME_LEAD = re.compile(r"^\s*\[\d{1,3}:\d{2}(?::\d{2})?\]\s+")
# Пункт списка: «- », «* », «+ », «• » или «1. » / «1) ».
_LIST_ITEM = re.compile(r"^(?:([-*+•])|(\d{1,3})[.)])\s+(.*\S)\s*$")


_FENCE = re.compile(r"^\s*(`{3,})\s*([\w+#.-]*)\s*$")
_ONE_LINE_FENCE = re.compile(r"^\s*(`{3,})(.*?\S.*?)\1\s*$")
# Ограды без метки или с такой меткой — обёртка самой статьи: это разметка.
_MARKUP_FENCE_LANGS = {"", "markdown", "md", "text", "txt"}


def classify_lines(markdown: str) -> list[tuple[str, str]]:
    """Строки ответа и их род — одно правило оград для всей программы.

    Род строки:
    - "text" — обычный текст статьи;
    - "code" — строка внутри блока кода (```python … ```, в том числе с
      отступом и с четырьмя обратными кавычками): идёт буквально, без
      разбора «#», «__», подписей говорящих и прочей разметки;
    - "fence" — открывающая или закрывающая ограда блока кода;
    - "markup" — ограда без метки или с меткой markdown/md/text, а также
      незакрытая ограда: обёртка части статьи, сама строка выбрасывается, а
      то, что внутри, разбирается как статья;
    - "inline" — «```текст```» в одну строку: буквальный текст.
    Блок кода внутри обёртки ```md закрывается своей оградой, а не оградой
    обёртки. Этим же правилом пользуются очистка ответа модели
    (whosaid_ai._clean_answer), сборка статьи (whosaid_ai.finalize) и
    экспорт (_lines).
    """
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = text.split("\n")
    result: list[tuple[str, str]] = []
    code_ticks = ""          # ограда открытого блока кода

    def closes_block(candidate: str, ticks: str) -> bool:
        # Как в CommonMark: закрывающая ограда — одни «`», не короче
        # открывающей (```` закрывает ```).
        stripped = candidate.strip()
        return (len(stripped) >= len(ticks)
                and stripped == "`" * len(stripped))

    for index, line in enumerate(raw):
        if code_ticks:
            if closes_block(line, code_ticks):
                code_ticks = ""
                result.append((line, "fence"))
            else:
                result.append((line, "code"))
            continue
        if _ONE_LINE_FENCE.match(line):
            result.append((line, "inline"))
            continue
        fence = _FENCE.match(line)
        if not fence:
            result.append((line, "text"))
            continue
        ticks, lang = fence.group(1), fence.group(2).lower()
        closes = any(closes_block(later, ticks) for later in raw[index + 1:])
        if lang not in _MARKUP_FENCE_LANGS and closes:
            code_ticks = ticks
            result.append((line, "fence"))
        else:
            result.append((line, "markup"))
    return result


def strip_markup_fences(markdown: str) -> str:
    """Убрать ограды-обёртки (```md, ``` без метки), не трогая блоки кода."""
    return "\n".join(line for line, kind in classify_lines(markdown)
                     if kind != "markup")


def _lines(markdown: str) -> list[tuple[str, bool]]:
    """Строки статьи и признак «буквальный текст» (содержимое блока кода).

    Правило оград — classify_lines(): строки оград выбрасываются, блок кода
    и «```текст```» идут буквально, остальное разбирается как статья.
    """
    result: list[tuple[str, bool]] = []
    for line, kind in classify_lines(markdown):
        if kind == "text":
            result.append((line.rstrip(), False))
        elif kind == "code":
            # Пробелы в конце строки кода — часть кода (многострочные строки).
            result.append((line, True))
        elif kind == "inline":
            match = _ONE_LINE_FENCE.match(line)
            result.append((match.group(2).strip() if match else line.strip(),
                           True))
    return result


def _note_numbers(lines: list[tuple[str, bool]]) -> set[int]:
    numbers: set[int] = set()
    in_notes = False
    for line, literal in lines:
        if literal:
            continue
        match = _HEADING.match(line.strip())
        if match:
            in_notes = "примечани" in match.group(2).strip().lower()
            continue
        if in_notes:
            note = _NOTE_START.match(line)
            if note:
                numbers.add(int(note.group(1) or note.group(2)))
    return numbers


def parse_blocks(markdown: str) -> tuple[list[dict], set[int]]:
    """Вернуть блоки статьи и множество номеров примечаний."""
    lines = _lines(markdown)
    note_numbers = _note_numbers(lines)
    blocks: list[dict] = []
    title_seen = False
    subtitle_seen = False
    body_started = False
    in_notes = False
    current: list[str] = []
    current_type = "paragraph"
    current_number: str | None = None

    def flush() -> None:
        nonlocal current, current_type, current_number
        if not current:
            return
        text = " ".join(part.strip() for part in current if part.strip()).strip()
        if text:
            if current_type == "note":
                blocks.append({"type": "note", "number": current_number,
                               "text": text})
            elif current_type == "intro":
                blocks.append({"type": "intro", "text": text})
            elif current_type == "list":
                blocks.append({"type": "list_item", "number": current_number,
                               "text": text})
            elif current_type == "code":
                # Буквальный текст: строки и отступы как в исходнике.
                blocks.append({"type": "code",
                               "text": "\n".join(current).strip("\n")})
            else:
                blocks.append({"type": "paragraph", "text": text})
        current = []
        current_type = "paragraph"
        current_number = None

    for raw, literal in lines:
        if literal:
            if current_type != "code":
                flush()
                current_type = "code"
            current.append(raw)
            continue
        if current_type == "code":
            flush()
        line = raw.strip()
        if not line:
            flush()
            continue
        heading = _HEADING.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            text = heading.group(2).strip()
            if level == 1 and not title_seen:
                blocks.append({"type": "title", "text": text})
                title_seen = True
            elif (level == 2 and title_seen and not subtitle_seen
                  and not body_started):
                blocks.append({"type": "subtitle", "text": text})
                subtitle_seen = True
            else:
                blocks.append({"type": "heading", "text": text})
                body_started = True
                in_notes = "примечани" in text.lower()
            continue
        if in_notes:
            note = _NOTE_START.match(line)
            if note:
                flush()
                current = [note.group(3).strip()]
                current_type = "note"
                current_number = note.group(1) or note.group(2)
            else:
                current.append(line)
            continue
        # «* *Вода*» — пункт списка, а не курсивное вступление: курсив не
        # начинается со звёздочки и пробела.
        if ((line.startswith("_") and line.endswith("_") and len(line) > 2
             and not line.startswith("_ "))
                or (line.startswith("*") and line.endswith("*")
                    and not line.startswith(("**", "* ")) and len(line) > 2)):
            flush()
            blocks.append({"type": "intro", "text": line[1:-1].strip()})
            body_started = True
            continue
        item = _LIST_ITEM.match(line)
        if item and not line.startswith("**"):
            # Каждый пункт — свой блок, иначе список сливается в абзац.
            flush()
            current = [item.group(3)]
            current_type = "list"
            current_number = item.group(2)   # None у маркированного пункта
            body_started = True
            continue
        if current_type == "list" and current and raw[:1].isspace():
            current.append(line)              # продолжение пункта с отступом
            continue
        if (_TIME_LEAD.match(line) or line.startswith("**")) and current:
            flush()
        if current and current_type != "paragraph":
            flush()
        if not current:
            current = [line]
            current_type = "paragraph"
        else:
            current.append(line)
        body_started = True
    flush()
    return blocks, note_numbers


def inline_runs(text: str, note_numbers: set[int]):
    """Разбить строку на (текст, жирный, курсив, надстрочный)."""
    position = 0
    for match in _INLINE.finditer(text):
        if match.start() > position:
            yield text[position:match.start()], False, False, False
        token = match.group(0)
        if token.startswith("**") or token.startswith("__"):
            yield token[2:-2], True, False, False
        elif token.startswith("`"):
            yield token[1:-1], False, False, False
        elif match.group(2):
            number = int(match.group(2))
            if number in note_numbers:
                yield str(number), False, False, True
            else:
                yield token, False, False, False
        else:
            yield (match.group(3) or match.group(4) or ""), False, True, False
        position = match.end()
    if position < len(text):
        yield text[position:], False, False, False


def _plain_inline(text: str, note_numbers: set[int]) -> str:
    parts = []
    for chunk, bold, italic, superscript in inline_runs(text, note_numbers):
        if superscript:
            parts.append(f"[{chunk}]")
        else:
            parts.append(chunk)
    return "".join(parts)


def markdown_to_plain(markdown: str) -> str:
    blocks, note_numbers = parse_blocks(markdown)
    out = ""
    previous = ""
    for block in blocks:
        kind = block["type"]
        text = (block["text"] if kind == "code"
                else _plain_inline(block["text"], note_numbers))
        if kind == "note":
            text = f"{block['number']}. " + text
        elif kind == "list_item":
            text = (f"{block['number']}. " if block.get("number") else "- ") + text
        if not text:
            continue
        # Пункты одного списка — построчно, остальные блоки — через пустую строку.
        if out:
            out += "\n" if kind == previous == "list_item" else "\n\n"
        out += text
        previous = kind
    return out.rstrip() + "\n"


def _set_style_font(style, name: str, size: float, *, bold: bool | None = None,
                    color: str | None = None) -> None:
    from docx.shared import Pt, RGBColor
    from docx.oxml.ns import qn

    style.font.name = name
    style.font.size = Pt(size)
    if bold is not None:
        style.font.bold = bold
    if color:
        style.font.color.rgb = RGBColor.from_string(color)
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), name)
    rfonts.set(qn("w:hAnsi"), name)
    rfonts.set(qn("w:eastAsia"), name)


def _add_border(paragraph, side: str, *, size: int, color: str,
                space: int) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = paragraph._p.get_or_add_pPr()
    ppr_border = ppr.find(qn("w:pBdr"))
    if ppr_border is None:
        ppr_border = OxmlElement("w:pBdr")
        ppr.append(ppr_border)
    border = OxmlElement(f"w:{side}")
    border.set(qn("w:val"), "single")
    border.set(qn("w:sz"), str(size))
    border.set(qn("w:space"), str(space))
    border.set(qn("w:color"), color)
    ppr_border.append(border)


def save_docx(path: str | Path, markdown: str) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    path = Path(path)
    blocks, note_numbers = parse_blocks(markdown)
    document = Document()
    section = document.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(2.5)
    section.right_margin = Cm(2.0)
    section.top_margin = Cm(2.2)
    section.bottom_margin = Cm(2.2)

    styles = document.styles
    _set_style_font(styles["Normal"], "Cambria", 12)
    _set_style_font(styles["Title"], "Cambria", 22, bold=True, color="000000")
    styles["Title"].paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _set_style_font(styles["Heading 1"], "Cambria", 16, bold=True, color="000000")
    _set_style_font(styles["Heading 2"], "Cambria", 13, bold=True, color="282828")

    def add_runs(paragraph, text: str, *, italic_all: bool = False) -> None:
        for chunk, bold, italic, superscript in inline_runs(text, note_numbers):
            run = paragraph.add_run(chunk)
            if bold:
                run.bold = True
            if italic or italic_all:
                run.italic = True
            if superscript:
                run.font.superscript = True

    def add_rule() -> None:
        rule = document.add_paragraph()
        rule.paragraph_format.space_before = Pt(6)
        rule.paragraph_format.space_after = Pt(6)
        _add_border(rule, "bottom", size=6, color="C8C8C8", space=1)

    last_kind = ""
    for block in blocks:
        kind = block["type"]
        if kind == "title":
            document.add_paragraph(_plain_inline(block["text"], note_numbers),
                                   style="Title")
        elif kind == "subtitle":
            document.add_paragraph(_plain_inline(block["text"], note_numbers),
                                   style="Heading 1")
        elif kind == "heading":
            if last_kind not in {"title", "subtitle", ""}:
                add_rule()
            document.add_paragraph(_plain_inline(block["text"], note_numbers),
                                   style="Heading 2")
        elif kind == "intro":
            paragraph = document.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            paragraph.paragraph_format.left_indent = Cm(1.0)
            paragraph.paragraph_format.right_indent = Cm(0.5)
            _add_border(paragraph, "left", size=18, color="B0B0B0", space=10)
            add_runs(paragraph, block["text"], italic_all=True)
        elif kind == "note":
            paragraph = document.add_paragraph()
            paragraph.add_run(f"{block['number']}. ").bold = True
            add_runs(paragraph, block["text"])
        elif kind == "list_item":
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.left_indent = Cm(1.0)
            paragraph.paragraph_format.first_line_indent = Cm(-0.5)
            paragraph.paragraph_format.space_after = Pt(2)
            # Номер — как в тексте модели (стиль «List Number» Word
            # продолжил бы нумерацию между разными списками).
            paragraph.add_run(f"{block['number']}. " if block.get("number")
                              else "• ")
            add_runs(paragraph, block["text"])
        elif kind == "code":
            # Буквальный текст: без разбора разметки, строки сохраняются.
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.left_indent = Cm(0.5)
            run = paragraph.add_run(block["text"])
            run.font.name = "Consolas"
            run.font.size = Pt(10)
        else:
            paragraph = document.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            add_runs(paragraph, block["text"])
        last_kind = kind

    properties = document.core_properties
    title = next((b["text"] for b in blocks if b["type"] == "title"), "")
    if title:
        properties.title = title
    document.save(str(path))
    return path


def save_article(path: str | Path, format_name: str, markdown: str) -> Path:
    """Сохранить статью: docx, md или txt."""
    path = Path(path)
    suffix = path.suffix.lower()
    # Расширение, которое ввёл пользователь, главнее выбранного в списке
    # формата: «статья.txt» при выбранном Word — это текст, а не DOCX.
    by_suffix = {".docx": "docx", ".md": "md", ".markdown": "md", ".txt": "txt"}
    by_name = {"docx": "docx", "word": "docx", "md": "md", "markdown": "md"}
    kind = by_suffix.get(suffix) or by_name.get((format_name or "").lower(), "txt")
    if kind == "docx":
        return save_docx(path, markdown)
    if kind == "md":
        path.write_text((markdown or "").rstrip() + "\n", encoding="utf-8")
        return path
    path.write_text(markdown_to_plain(markdown), encoding="utf-8-sig")
    return path
