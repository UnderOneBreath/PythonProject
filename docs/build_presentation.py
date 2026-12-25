"""Сборка презентации PulseWatch (.pptx) из сценария ``docs/presentation.md``.

Единый источник: заголовки, пункты, картинки, таблицы и заметки докладчика берутся из
markdown-сценария, поэтому текст выступления и слайды не расходятся.

Формат слайда в ``presentation.md``::

    ## Слайд N. Заголовок
    <!-- layout: title | bullets | two-images | image-right | image | table
                 | architecture | closing -->
    <!-- image: docs/screenshots/dashboard.png -->      (пути — от корня проекта)
    <!-- image2: docs/screenshots/status.png -->
    <!-- subtitle: ... -->
    *Время: ~40 с*
    - пункт
    | таблица | ... |
    **Что говорить:** текст заметок ...
    ---

Запуск из корня проекта (нужен ``pip install python-pptx``)::

    python -P docs/build_presentation.py

Результат: ``docs/PulseWatch_presentation.pptx``.
"""

from __future__ import annotations

import re
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

DOCS = Path(__file__).resolve().parent
ROOT = DOCS.parent
SOURCE = DOCS / "presentation.md"
OUTPUT = DOCS / "PulseWatch_presentation.pptx"

# ---------------------------------------------------------------------------
# Оформление (в тон тёмной теме веб-интерфейса PulseWatch)
# ---------------------------------------------------------------------------
FONT = "Segoe UI"
DARK = RGBColor(0x0B, 0x10, 0x20)  # фон титульного и финального слайдов
DARK2 = RGBColor(0x15, 0x1C, 0x36)  # карточки на тёмном фоне
GREEN = RGBColor(0x22, 0xC5, 0x5E)  # «пульс», акцент
INDIGO = RGBColor(0x63, 0x66, 0xF1)  # вторичный акцент (кнопки UI)
INK = RGBColor(0x0F, 0x17, 0x2A)  # основной текст на светлом фоне
MUTED = RGBColor(0x64, 0x74, 0x8B)  # вторичный текст
LIGHT = RGBColor(0xF1, 0xF5, 0xF9)  # светлые плашки
LINE = RGBColor(0xE2, 0xE8, 0xF0)  # рамки
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
SOFT = RGBColor(0xCB, 0xD5, 0xE1)  # текст на тёмном фоне

SLIDE_W, SLIDE_H = Inches(13.333), Inches(7.5)
MARGIN = Inches(0.6)
CONTENT_TOP = Inches(1.45)
FOOTER_TEXT = "PulseWatch · итоговый проект · тема №23"


# ---------------------------------------------------------------------------
# Разбор сценария
# ---------------------------------------------------------------------------
@dataclass
class SlideSpec:
    number: int
    title: str
    layout: str = "bullets"
    meta: dict[str, str] = field(default_factory=dict)
    bullets: list[str] = field(default_factory=list)
    table: list[list[str]] = field(default_factory=list)
    notes: str = ""
    timing: str = ""


_SLIDE_RE = re.compile(r"^## Слайд (\d+)\.\s*(.+)$", re.MULTILINE)
_META_RE = re.compile(r"<!--\s*([\w-]+)\s*:\s*(.*?)\s*-->")
_TABLE_SEP_RE = re.compile(r"^\|[\s:|-]+\|$")
_NOTES_MARK = "**Что говорить:**"


def _clean(text: str) -> str:
    """Убрать markdown-разметку, которой не место на слайде."""
    return text.replace("`", "").replace("**", "").strip()


def parse_slides(markdown: str) -> list[SlideSpec]:
    matches = list(_SLIDE_RE.finditer(markdown))
    if not matches:
        raise ValueError("В сценарии не найдено ни одного заголовка '## Слайд N. ...'")
    slides: list[SlideSpec] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        body = markdown[m.end() : end]
        spec = SlideSpec(number=int(m.group(1)), title=_clean(m.group(2)))
        for key, value in _META_RE.findall(body):
            spec.meta[key] = value
        spec.layout = spec.meta.get("layout", "bullets")

        head, _, notes = body.partition(_NOTES_MARK)
        for raw in head.splitlines():
            line = raw.strip()
            if line.startswith("- "):
                spec.bullets.append(_clean(line[2:]))
            elif line.startswith("|") and not _TABLE_SEP_RE.match(line):
                spec.table.append([_clean(c) for c in line.strip("|").split("|")])
            elif line.startswith("*Время:"):
                spec.timing = line.strip("*").replace("Время:", "").strip()
        notes = notes.split("\n---")[0]
        spec.notes = " ".join(part.strip() for part in notes.splitlines() if part.strip())
        slides.append(spec)
    return slides


# ---------------------------------------------------------------------------
# Утилиты рисования
# ---------------------------------------------------------------------------
def png_size(path: Path) -> tuple[int, int]:
    """Размер PNG без Pillow: ширина и высота лежат в чанке IHDR."""
    with path.open("rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path} — не PNG")
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def set_background(slide, color: RGBColor) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = color


def add_text(
    slide,
    left,
    top,
    width,
    height,
    text: str,
    size: int = 18,
    color: RGBColor = INK,
    bold: bool = False,
    align=PP_ALIGN.LEFT,
    anchor=MSO_ANCHOR.TOP,
):
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = Inches(0.05)
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    font = run.font
    font.name, font.size, font.bold = FONT, Pt(size), bold
    font.color.rgb = color
    return box


def add_bullets(
    slide,
    left,
    top,
    width,
    height,
    items: list[str],
    size: int = 20,
    color: RGBColor = INK,
    marker: RGBColor = GREEN,
    spacing: int = 12,
):
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = True
    for i, item in enumerate(items):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(spacing)
        p.line_spacing = 1.08
        dot = p.add_run()
        dot.text = "●  "
        dot.font.name, dot.font.size = FONT, Pt(size - 6)
        dot.font.color.rgb = marker
        run = p.add_run()
        run.text = item
        run.font.name, run.font.size = FONT, Pt(size)
        run.font.color.rgb = color
    return box


def add_box(
    slide,
    left,
    top,
    width,
    height,
    fill: RGBColor,
    line: RGBColor | None = None,
    shape=MSO_SHAPE.ROUNDED_RECTANGLE,
):
    shp = slide.shapes.add_shape(shape, left, top, width, height)
    shp.fill.solid()
    shp.fill.fore_color.rgb = fill
    if line is None:
        shp.line.fill.background()
    else:
        shp.line.color.rgb = line
        shp.line.width = Pt(1)
    shp.shadow.inherit = False
    if shape == MSO_SHAPE.ROUNDED_RECTANGLE:
        shp.adjustments[0] = 0.12
    return shp


def add_picture_fit(slide, path: Path, left, top, width, height, border: bool = True):
    """Вписать картинку в прямоугольник с сохранением пропорций (по центру)."""
    w_px, h_px = png_size(path)
    scale = min(width / w_px, height / h_px)
    pic_w, pic_h = int(w_px * scale), int(h_px * scale)
    x = left + (width - pic_w) // 2
    y = top + (height - pic_h) // 2
    pic = slide.shapes.add_picture(str(path), Emu(x), Emu(y), Emu(pic_w), Emu(pic_h))
    if border:
        pic.line.color.rgb = LINE
        pic.line.width = Pt(1)
    return pic


def add_pulse_line(slide, left, top, width, height, color: RGBColor = GREEN) -> None:
    """Декоративная «кардиограмма» — фирменный мотив PulseWatch."""
    # Точки в долях ширины/высоты: ровная линия → всплеск → ровная линия.
    shape_pts = [
        (0.00, 0.5), (0.38, 0.5), (0.42, 0.38), (0.45, 0.5), (0.48, 0.5),
        (0.51, 0.0), (0.545, 1.0), (0.575, 0.5), (0.61, 0.5), (0.64, 0.30),
        (0.68, 0.5), (1.00, 0.5),
    ]  # fmt: skip
    pts = [(int(left + x * width), int(top + y * height)) for x, y in shape_pts]
    builder = slide.shapes.build_freeform(pts[0][0], pts[0][1], scale=1.0)
    builder.add_line_segments(pts[1:], close=False)
    shp = builder.convert_to_shape()
    shp.fill.background()
    shp.line.color.rgb = color
    shp.line.width = Pt(3)
    shp.shadow.inherit = False


def add_chrome(slide, spec: SlideSpec, total: int) -> None:
    """Заголовок, акцентная полоса и колонтитул светлого слайда."""
    set_background(slide, WHITE)
    add_box(slide, 0, 0, SLIDE_W, Inches(0.12), DARK, shape=MSO_SHAPE.RECTANGLE)
    add_text(
        slide, MARGIN, Inches(0.35), SLIDE_W - 2 * MARGIN, Inches(0.8), spec.title,
        size=30, bold=True,
    )  # fmt: skip
    add_box(
        slide, MARGIN + Inches(0.05), Inches(1.12), Inches(1.1), Inches(0.06), GREEN,
        shape=MSO_SHAPE.RECTANGLE,
    )  # fmt: skip
    add_text(slide, MARGIN, Inches(7.02), Inches(8), Inches(0.35), FOOTER_TEXT, 11, MUTED)
    add_text(
        slide, SLIDE_W - MARGIN - Inches(2), Inches(7.02), Inches(2), Inches(0.35),
        f"{spec.number} / {total}", 11, MUTED, align=PP_ALIGN.RIGHT,
    )  # fmt: skip


def image_path(spec: SlideSpec, key: str = "image") -> Path:
    rel = spec.meta.get(key)
    if not rel:
        raise ValueError(f"Слайд {spec.number}: не указан <!-- {key}: ... -->")
    path = (ROOT / rel).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Слайд {spec.number}: нет файла {path}")
    return path


# ---------------------------------------------------------------------------
# Макеты слайдов
# ---------------------------------------------------------------------------
def layout_title(slide, spec: SlideSpec, total: int) -> None:
    set_background(slide, DARK)
    # «Светодиод» статуса + название
    dot = add_box(
        slide, MARGIN + Inches(0.1), Inches(1.55), Inches(0.5), Inches(0.5), GREEN,
        shape=MSO_SHAPE.OVAL,
    )  # fmt: skip
    dot.line.color.rgb = RGBColor(0x14, 0x53, 0x2D)
    dot.line.width = Pt(6)
    add_text(
        slide, MARGIN + Inches(0.85), Inches(1.15), Inches(10), Inches(1.3), spec.title,
        size=60, color=WHITE, bold=True, anchor=MSO_ANCHOR.MIDDLE,
    )  # fmt: skip
    add_text(
        slide, MARGIN + Inches(0.1), Inches(2.55), Inches(11.5), Inches(1.0),
        spec.meta.get("subtitle", ""), size=26, color=SOFT,
    )  # fmt: skip
    add_pulse_line(slide, 0, Inches(3.7), SLIDE_W, Inches(1.1))
    add_bullets(
        slide, MARGIN + Inches(0.1), Inches(5.15), Inches(12), Inches(1.8), spec.bullets,
        size=18, color=SOFT, marker=GREEN, spacing=6,
    )  # fmt: skip


def layout_closing(slide, spec: SlideSpec, total: int) -> None:
    set_background(slide, DARK)
    add_text(
        slide, MARGIN, Inches(0.45), Inches(12), Inches(0.9), spec.title,
        size=38, color=WHITE, bold=True,
    )  # fmt: skip
    add_box(
        slide, MARGIN + Inches(0.05), Inches(1.3), Inches(1.1), Inches(0.06), GREEN,
        shape=MSO_SHAPE.RECTANGLE,
    )  # fmt: skip
    *main, last = spec.bullets
    add_bullets(
        slide, MARGIN, Inches(1.7), Inches(12.1), Inches(4.2), main,
        size=21, color=WHITE, marker=GREEN, spacing=14,
    )  # fmt: skip
    add_pulse_line(slide, 0, Inches(5.85), Inches(6.2), Inches(0.8))
    add_text(
        slide, Inches(6.4), Inches(5.8), Inches(6.4), Inches(0.9), last,
        size=28, color=GREEN, bold=True, anchor=MSO_ANCHOR.MIDDLE,
    )  # fmt: skip
    add_text(
        slide, SLIDE_W - MARGIN - Inches(2), Inches(7.02), Inches(2), Inches(0.35),
        f"{spec.number} / {total}", 11, MUTED, align=PP_ALIGN.RIGHT,
    )  # fmt: skip


def layout_bullets(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    add_bullets(
        slide, MARGIN, CONTENT_TOP + Inches(0.15), SLIDE_W - 2 * MARGIN, Inches(5.3),
        spec.bullets, size=23, spacing=18,
    )  # fmt: skip


def layout_two_images(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    gap = Inches(0.4)
    col_w = (SLIDE_W - 2 * MARGIN - gap) // 2
    img_h = Inches(4.55)
    captions = spec.bullets + ["", ""]
    for i, key in enumerate(("image", "image2")):
        left = MARGIN + i * (col_w + gap)
        add_picture_fit(slide, image_path(spec, key), left, CONTENT_TOP, col_w, img_h)
        add_text(
            slide, left, CONTENT_TOP + img_h + Inches(0.15), col_w, Inches(0.8), captions[i],
            size=16, color=MUTED, align=PP_ALIGN.CENTER,
        )  # fmt: skip


def layout_image_right(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    left_w = Inches(5.3)
    add_bullets(
        slide, MARGIN, CONTENT_TOP + Inches(0.3), left_w, Inches(5.0), spec.bullets,
        size=22, spacing=20,
    )  # fmt: skip
    img_left = MARGIN + left_w + Inches(0.4)
    add_picture_fit(
        slide, image_path(spec), img_left, CONTENT_TOP - Inches(0.1),
        SLIDE_W - MARGIN - img_left, Inches(5.45),
    )  # fmt: skip


def layout_image(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    img_h = Inches(4.25)
    add_picture_fit(
        slide, image_path(spec), MARGIN, CONTENT_TOP - Inches(0.05), SLIDE_W - 2 * MARGIN, img_h,
        border=False,
    )  # fmt: skip
    add_bullets(
        slide, MARGIN, CONTENT_TOP + img_h + Inches(0.1), SLIDE_W - 2 * MARGIN, Inches(1.3),
        spec.bullets, size=16, spacing=4,
    )  # fmt: skip


def layout_table(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    left_w = Inches(6.7)
    add_bullets(
        slide, MARGIN, CONTENT_TOP + Inches(0.1), left_w, Inches(5.3), spec.bullets,
        size=19, spacing=14,
    )  # fmt: skip
    rows, cols = len(spec.table), len(spec.table[0])
    tbl_left = MARGIN + left_w + Inches(0.4)
    tbl_w = SLIDE_W - MARGIN - tbl_left
    row_h = Inches(0.55)
    gframe = slide.shapes.add_table(
        rows, cols, tbl_left, CONTENT_TOP + Inches(0.3), tbl_w, row_h * rows
    )
    table = gframe.table
    table.columns[0].width = int(tbl_w * 0.44)
    for c in range(1, cols):
        table.columns[c].width = int(tbl_w * 0.56 / (cols - 1))
    for r, row in enumerate(spec.table):
        highlight = r > 0 and row[0].endswith("-50") and row[0].startswith("asyncio")
        for c, value in enumerate(row):
            cell = table.cell(r, c)
            cell.fill.solid()
            if r == 0:
                cell.fill.fore_color.rgb = DARK
            elif highlight:
                cell.fill.fore_color.rgb = RGBColor(0xDC, 0xFC, 0xE7)
            else:
                cell.fill.fore_color.rgb = LIGHT if r % 2 else WHITE
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            p = cell.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.LEFT if c == 0 else PP_ALIGN.RIGHT
            run = p.add_run()
            run.text = value
            run.font.name, run.font.size = FONT, Pt(17)
            run.font.bold = r == 0 or highlight
            run.font.color.rgb = WHITE if r == 0 else INK
    add_text(
        slide, tbl_left, CONTENT_TOP + Inches(0.4) + row_h * rows, tbl_w, Inches(0.8),
        "Медиана из 3 прогонов; threads не используют asyncio-примитивы httpcore — контроль.",
        size=13, color=MUTED,
    )  # fmt: skip


def layout_architecture(slide, spec: SlideSpec, total: int) -> None:
    add_chrome(slide, spec, total)
    left_w = Inches(5.9)
    add_bullets(
        slide, MARGIN, CONTENT_TOP + Inches(0.1), left_w, Inches(5.3), spec.bullets,
        size=20, spacing=16,
    )  # fmt: skip

    layers = [
        ("api", "routes · deps · middleware", DARK, WHITE),
        ("services", "checker · scheduler · stats · auth · monitor", INDIGO, WHITE),
        ("repositories", "SQL через SQLAlchemy 2.0", RGBColor(0x31, 0x41, 0x55), WHITE),
        ("models / db", "PostgreSQL · SQLite", GREEN, DARK),
    ]
    x = MARGIN + left_w + Inches(0.45)
    w = SLIDE_W - MARGIN - x
    h, gap = Inches(0.75), Inches(0.3)
    y = CONTENT_TOP + Inches(0.05)
    for i, (name, detail, fill, fg) in enumerate(layers):
        box = add_box(slide, x, y, w, h, fill)
        tf = box.text_frame
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        r1 = p.add_run()
        r1.text = name
        r1.font.name, r1.font.size, r1.font.bold = FONT, Pt(19), True
        r1.font.color.rgb = fg
        r2 = p.add_run()
        r2.text = "   " + detail
        r2.font.name, r2.font.size = FONT, Pt(14)
        r2.font.color.rgb = fg
        if i < len(layers) - 1:
            cx = x + w // 2
            arrow = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, cx, y + h, cx, y + h + gap)
            arrow.line.color.rgb = MUTED
            arrow.line.width = Pt(2)
            arrow.line._get_or_add_ln().append(_arrow_head())
        y += h + gap

    # Сквозные модули — нижний ряд
    y += Inches(0.05)
    half = (w - Inches(0.25)) // 2
    for j, (name, detail) in enumerate(
        [("core", "config · security · logging · metrics"), ("schemas", "Pydantic DTO")]
    ):
        box = add_box(slide, x + j * (half + Inches(0.25)), y, half, Inches(0.8), LIGHT, LINE)
        tf = box.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        r1 = p.add_run()
        r1.text = name + "\n"
        r1.font.name, r1.font.size, r1.font.bold = FONT, Pt(16), True
        r1.font.color.rgb = INK
        r2 = p.add_run()
        r2.text = detail
        r2.font.name, r2.font.size = FONT, Pt(12)
        r2.font.color.rgb = MUTED


def _arrow_head():
    """Элемент <a:tailEnd type="triangle"/> — наконечник стрелки у коннектора."""
    from lxml import etree
    from pptx.oxml.ns import qn

    tail = etree.Element(qn("a:tailEnd"))
    tail.set("type", "triangle")
    tail.set("w", "med")
    tail.set("len", "med")
    return tail


LAYOUTS = {
    "title": layout_title,
    "closing": layout_closing,
    "bullets": layout_bullets,
    "two-images": layout_two_images,
    "image-right": layout_image_right,
    "image": layout_image,
    "table": layout_table,
    "architecture": layout_architecture,
}


# ---------------------------------------------------------------------------
# Сборка
# ---------------------------------------------------------------------------
def build(source: Path = SOURCE, output: Path = OUTPUT) -> Path:
    specs = parse_slides(source.read_text(encoding="utf-8"))
    prs = Presentation()
    prs.slide_width, prs.slide_height = SLIDE_W, SLIDE_H
    blank = prs.slide_layouts[6]
    total = len(specs)
    for spec in specs:
        render = LAYOUTS.get(spec.layout)
        if render is None:
            raise ValueError(f"Слайд {spec.number}: неизвестный макет {spec.layout!r}")
        slide = prs.slides.add_slide(blank)
        render(slide, spec, total)
        notes = spec.notes
        if spec.timing:
            notes = f"[{spec.timing}] {notes}"
        slide.notes_slide.notes_text_frame.text = notes
    output.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output))
    return output


def main() -> int:
    out = build()
    print(f"Презентация сохранена: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
