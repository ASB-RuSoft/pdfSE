"""Безрастровые наложения поверх готового PDF: водяные знаки и нумерация страниц.

Оба вида — НАЛОЖЕНИЕ (insert_text / insert_image с overlay=True): исходный
текст страницы остаётся векторным, выделяемым и копируемым; страницы НЕ
растрируются.

Прозрачность:
- текст — fill_opacity в page.insert_text;
- изображение — у insert_image НЕТ параметра opacity, поэтому альфа
  подмешивается в PNG заранее (через PIL) и вставляется готовый RGBA-файл;
  PyMuPDF переносит альфу в SMask объекта изображения.

Наклон текста под произвольным углом — morph=(центр, fitz.Matrix(угол)):
Matrix(deg) в координатах PDF (y вверх) крутит против часовой, а get_text /
прямоугольники работают в координатах страницы (y вниз), поэтому для
«положительный угол = наклон вверх» передаём Matrix(-angle).
"""

import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import fitz
from PIL import Image

from . import PdfStudioError

log = logging.getLogger(__name__)

_NUMBER_POSITIONS = {
    "bottom-left", "bottom-center", "bottom-right",
    "top-left", "top-center", "top-right",
}


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _open_doc(path: Path, what: str) -> fitz.Document:
    try:
        return fitz.open(str(path))
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть документ для {}: {}".format(what, exc),
            file=str(path)) from exc


def _resolve_pages(pages: Optional[Sequence[int]], n_pages: int,
                   in_p: Path) -> list:
    """pages (1-based) → отсортированные индексы страниц (0-based)."""
    if pages is None:
        return list(range(n_pages))
    try:
        uniq = sorted({int(p) for p in pages})
    except (TypeError, ValueError) as exc:
        raise PdfStudioError(
            "Некорректный список страниц: {}".format(exc), file=str(in_p)) from exc
    if not uniq:
        raise PdfStudioError("Список страниц пуст", file=str(in_p))
    for p in uniq:
        if not 1 <= p <= n_pages:
            raise PdfStudioError(
                "Страница {} отсутствует в документе (всего {})".format(p, n_pages),
                file=str(in_p))
    return [p - 1 for p in uniq]


def _as_float(value: Any, default: float, name: str, in_p: Path) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise PdfStudioError(
            "Параметр «{}» должен быть числом".format(name), file=str(in_p)) from exc


def _as_color(color: Any, default: Tuple[float, float, float],
              in_p: Path) -> Tuple[float, float, float]:
    """Цвет (r, g, b): компоненты 0..255 или 0..1 → кортеж fitz (0..1)."""
    if color is None:
        return default
    try:
        vals = [float(c) for c in color]
    except (TypeError, ValueError) as exc:
        raise PdfStudioError(
            "Цвет должен быть тройкой чисел (r, g, b)", file=str(in_p)) from exc
    if len(vals) != 3:
        raise PdfStudioError(
            "Цвет должен быть тройкой чисел (r, g, b)", file=str(in_p))
    if any(v > 1.0 for v in vals):
        vals = [v / 255.0 for v in vals]
    return (max(0.0, min(1.0, vals[0])),
            max(0.0, min(1.0, vals[1])),
            max(0.0, min(1.0, vals[2])))


def _save_png_with_opacity(src: str, opacity: float, workdir: Path) -> Path:
    """PNG/JPG знака → RGBA-PNG с глобальной альфой = opacity.

    У insert_image нет параметра прозрачности, а PyMuPDF при вставке PNG
    переносит его альфа-канал в SMask — поэтому модифицируем альфу заранее.
    Существующая альфа (например, у знака с прозрачным фоном) умножается на
    opacity, а не затирается.
    """
    out_p = workdir / "overlay-wm.png"
    img = Image.open(src).convert("RGBA")
    alpha = img.getchannel("A").point(lambda v: int(v * opacity))
    img.putalpha(alpha)
    img.save(str(out_p), format="PNG")
    return out_p


def _place_in_rect(img_w: float, img_h: float, rect: fitz.Rect,
                   image_scale: float) -> fitz.Rect:
    """Прямоугольник под изображение с учётом image_scale (доля ширины
    страницы) и сохранения пропорций; центрируется в rect."""
    target_w = max(1.0, min(rect.width * image_scale, rect.width))
    aspect = img_h / max(1.0, img_w)
    w = target_w
    h = w * aspect
    if h > rect.height:
        h = rect.height
        w = h / max(aspect, 1e-9)
    cx, cy = (rect.x0 + rect.x1) / 2.0, (rect.y0 + rect.y1) / 2.0
    return fitz.Rect(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)


def _watermark_rect(page: fitz.Page, wm: Dict[str, Any], position: str,
                    in_p: Path) -> fitz.Rect:
    """Целевая область знака: явный rect или center/tile по размеру страницы."""
    raw = wm.get("rect")
    if raw is not None:
        try:
            vals = [float(v) for v in raw]
        except (TypeError, ValueError) as exc:
            raise PdfStudioError(
                "rect должен быть (x0, y0, x1, y1)", file=str(in_p)) from exc
        if len(vals) != 4:
            raise PdfStudioError(
                "rect должен быть (x0, y0, x1, y1)", file=str(in_p))
        r = fitz.Rect(vals)
        if r.is_empty or r.is_infinite:
            raise PdfStudioError("rect пустой или бесконечный", file=str(in_p))
        return r & page.rect if not (r <= page.rect) else r
    pr = page.rect
    if position == "center":
        inset = fitz.Rect(pr.width * 0.1, pr.height * 0.1,
                          pr.width * 0.9, pr.height * 0.9)
        return inset
    return fitz.Rect(pr)


def _font_metrics(text: str, font_size: float, fontname: str,
                  fontfile: Optional[str], in_p: Path) -> float:
    """Ширина строки в пунктах.

    Подвох PyMuPDF: fitz.get_text_length знает только base-14 шрифты; для
    пользовательского TTF (fontfile) ширину считаем через fitz.Font(fontfile=…).
    """
    try:
        if fontfile is not None:
            return fitz.Font(fontfile=fontfile).text_length(text,
                                                            fontsize=font_size)
        return fitz.get_text_length(text, fontname=fontname,
                                    fontsize=font_size)
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось измерить текст (шрифт {!r}): {}".format(
                fontfile or fontname, exc), file=str(in_p)) from exc


def _resolve_font(font: Any, in_p: Path) -> Tuple[str, Optional[str]]:
    """Ключ «font» спецификации → (fontname, fontfile) для fitz.

    base-14 имя (helv/tiro/…) идёт в fontname; путь к TTF/OTF — в fontfile с
    НЕ-base14 именем-алиасом: PyMuPDF при fontfile= подставляет Base-14 имя из
    Base14_fontdict и молча игнорирует TTF (текст — знаками заглушек), поэтому
    файлу нужно отдельное имя. Общий для водяного знака и нумерации (кириллица
    в обоих требует TTF; base-14 helv кириллицу не рисует)."""
    fontname, fontfile = "helv", None
    if font:
        if isinstance(font, str) and (font.lower().endswith((".ttf", ".otf"))
                                      or "/" in font):
            if not Path(font).is_file():
                raise PdfStudioError("Файл шрифта не найден", file=str(font))
            fontname = "PdfseTtf"
            fontfile = str(font)
        else:
            fontname = str(font)
    return fontname, fontfile


def _insert_text_rotated(page: fitz.Page, point: Tuple[float, float],
                         text: str, font_size: float, angle: float,
                         color: Tuple[float, float, float],
                         fill_opacity: float, fontname: str,
                         fontfile: Optional[str]) -> None:
    """Вставка текста с поворотом на angle градусов вокруг центра страницы.

    Подвох PyMuPDF: morph принимает Matrix в системе PDF (y вверх), а точка —
    в системе страницы (y вниз); знак «-angle» даёт визуальный наклон вверх
    (против часовой на экране). Точка point — базовая линия начала строки;
    морф крутит всю конструкцию вокруг pivot, поэтому для центрирования
    point уже должен быть посчитан с учётом ширины/высоты строки.
    """
    morph = None
    if abs(angle) > 1e-6:
        pivot = fitz.Point(page.rect.width / 2.0, page.rect.height / 2.0)
        morph = (pivot, fitz.Matrix(-angle))
    page.insert_text(fitz.Point(point[0], point[1]), text,
                     fontsize=font_size, fontname=fontname, fontfile=fontfile,
                     color=color, fill_opacity=fill_opacity, morph=morph,
                     overlay=True)


def _text_anchor(page: fitz.Page, text: str, font_size: float, angle: float,
                 rect: fitz.Rect, tw: float) -> Tuple[float, float]:
    """Точка вставки текста (базовая линия), чтобы он был центрирован в rect.

    Для angle=0 — обычный сдвиг на половину ширины/высоты строки. При
    повороте вокруг центра страницы считаем центр текстового блока так,
    чтобы после морфа он попал в центр rect: разворот матрицы применяется к
    вектору (центр rect − pivot).
    """
    th = font_size
    cx, cy = (rect.x0 + rect.x1) / 2.0, (rect.y0 + rect.y1) / 2.0
    if abs(angle) <= 1e-6:
        return (cx - tw / 2.0, cy + th / 2.0 * 0.7)
    pivot = fitz.Point(page.rect.width / 2.0, page.rect.height / 2.0)
    m = fitz.Matrix(angle)
    vec = (fitz.Point(cx, cy) - pivot) * m
    anchor_center = pivot + vec
    return (anchor_center.x - tw / 2.0, anchor_center.y + th / 2.0 * 0.7)


def _derotate(page: fitz.Page) -> None:
    """Запечь поворот страницы в контент ПЕРЕД наложением оверлеев.

    Ловушка fitz: insert_text/insert_image пишут в координатах mediabox
    (неповёрточной системы), а /Rotate — атрибут ОТОБРАжения. На странице с
    /Rotate (типичный способ записать ландшафт: портретный mediabox + поворот
    90/270) оверлей, спозиционированный по page.rect (отображаемый), уезжает
    и наклоняется боком. remove_rotation() запакает поворот в контент
    (mediabox := отображаемый, /Rotate := 0) — координаты вставки совпадают с
    отображаемыми, оверлей встаёт корректно. Визуально страница не меняется.
    Нет поворота — no-op."""
    if page.rotation:
        page.remove_rotation()


def add_watermark(pdf_in, pdf_out, watermark: Dict[str, Any],
                  pages: Optional[Sequence[int]] = None) -> None:
    """Водяной знак (текст и/или изображение) поверх страниц — без растра.

    pdf_in/pdf_out — пути; страницы применения: `pages` (1-based), None = все.

    Ключи словаря `watermark` (все опциональны, но хотя бы один из
    text/image обязателен):
      text: Optional[str] — текст знака (None/"" — текста нет).
      image: Optional[str] — путь к файлу-изображению знака.
      opacity: float = 0.30 — прозрачность (0..1); для текста — fill_opacity,
        для изображения — альфа, подмешанная в PNG через PIL.
      color: Optional[Tuple[int,int,int]] = (128,128,128) — цвет текста
        (компоненты 0..255 или 0..1). На изображение не влияет.
      font_size: float = 48.0 — кегль текста.
      angle: float = 45.0 — наклон текста в градусах (0 = горизонтально),
        поворот вокруг центра страницы через morph.
      position: str = "center" | "tile" — центр страницы или сетка по всей
        странице; игнорируется при заданном rect. На изображение не влияет
        (изображение всегда в rect/центре).
      rect: Optional[Tuple[float,float,float,float]] — явная область
        (x0, y0, x1, y1) в пунктах.
      image_scale: float = 1.0 — ширина изображения как доля ширины области
        (0.5 = половина), пропорции сохраняются.
      font: Optional[str] — шрифт текста: имя base-14 fitz ("helv" по
        умолчанию) или путь к TTF/OTF. Кириллица требует TTF (в base-14
        helv её нет); передавайте, например, "/usr/share/fonts/…/NotoSans-
        Regular.ttf".

    Ошибки (открыть/битый PDF, пустой watermark, нет файла изображения,
    выход pages за диапазон) — PdfStudioError.
    """
    in_p, out_p = Path(pdf_in), Path(pdf_out)
    if not isinstance(watermark, dict) or not watermark:
        raise PdfStudioError("Водяной знак не задан", file=str(in_p))
    text = watermark.get("text")
    image = watermark.get("image")
    if not (text or image):
        raise PdfStudioError(
            "Водяной знак пуст: укажите текст или изображение", file=str(in_p))
    opacity = _as_float(watermark.get("opacity"), 0.30, "opacity", in_p)
    opacity = max(0.0, min(1.0, opacity))
    color = _as_color(watermark.get("color"), (0.5, 0.5, 0.5), in_p)
    font_size = _as_float(watermark.get("font_size"), 48.0, "font_size", in_p)
    angle = _as_float(watermark.get("angle"), 45.0, "angle", in_p)
    position = watermark.get("position") or "center"
    if position not in ("center", "tile"):
        raise PdfStudioError(
            "Неизвестная позиция водяного знака: {!r} (ожидается center или "
            "tile)".format(position), file=str(in_p))
    image_scale = _as_float(watermark.get("image_scale"), 1.0, "image_scale", in_p)
    fontname, fontfile = _resolve_font(watermark.get("font"), in_p)

    img_path: Optional[Path] = None
    doc = _open_doc(in_p, "водяной знак")
    try:
        targets = _resolve_pages(pages, len(doc), in_p)
        for idx in targets:
            _derotate(doc[idx])
        if image:
            src = Path(image)
            if not src.is_file():
                raise PdfStudioError(
                    "Файл изображения водяного знака не найден", file=str(src))
            workdir = Path(tempfile.mkdtemp(prefix="pdfse-overlay-"))
            try:
                img_path = _save_png_with_opacity(str(src), opacity, workdir)
                with Image.open(str(img_path)) as im:
                    img_w, img_h = im.size
                for idx in targets:
                    page = doc[idx]
                    rect = _watermark_rect(page, watermark, position, in_p)
                    target = _place_in_rect(img_w, img_h, rect, image_scale)
                    try:
                        page.insert_image(target, filename=str(img_path),
                                          overlay=True)
                    except Exception as exc:
                        raise PdfStudioError(
                            "Не удалось вставить изображение водяного знака: "
                            "{}".format(exc), file=str(in_p)) from exc
            finally:
                if img_path is not None and img_path.exists():
                    img_path.unlink()
                try:
                    workdir.rmdir()
                except OSError:
                    pass
        if text:
            text = str(text)
            tw = _font_metrics(text, font_size, fontname, fontfile, in_p)
            for idx in targets:
                page = doc[idx]
                rect = _watermark_rect(page, watermark, position, in_p)
                if position == "tile" and watermark.get("rect") is None:
                    step_x = max(tw * 1.3, page.rect.width / 2.0)
                    step_y = max(font_size * 4.0, page.rect.height / 3.0)
                    y = step_y / 2.0
                    while y < page.rect.height:
                        x = step_x / 2.0
                        row_off = step_x / 2.0 if int(y / step_y) % 2 else 0.0
                        while x - row_off < page.rect.width:
                            cell = fitz.Rect(x - row_off, y - font_size,
                                             x - row_off + tw, y + font_size)
                            anchor = _text_anchor(page, text, font_size, angle,
                                                  cell, tw)
                            _insert_text_rotated(page, anchor, text, font_size,
                                                 angle, color, opacity,
                                                 fontname, fontfile)
                            x += step_x
                        y += step_y
                else:
                    anchor = _text_anchor(page, text, font_size, angle, rect, tw)
                    _insert_text_rotated(page, anchor, text, font_size, angle,
                                         color, opacity, fontname, fontfile)
        _ensure_parent(out_p)
        doc.save(str(out_p))
    except PdfStudioError:
        raise
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось наложить водяной знак: {}".format(exc),
            file=str(in_p)) from exc
    finally:
        doc.close()
    log.info("watermark: %d page(s) -> %s", len(targets), out_p.name)


def _number_position(page: fitz.Page, text: str, position: str, margin: float,
                     font_size: float, fontname: str,
                     fontfile: Optional[str], in_p: Path) -> Tuple[float, float]:
    """Точка вставки номера (базовая линия) по position + margin.

    Ширину строки меряем через _font_metrics (TTF-осведомлённый): fitz.
    get_text_length знает только base-14, путь к файлу шрифта дал бы ошибку."""
    pr = page.rect
    tw = _font_metrics(text, font_size, fontname, fontfile, in_p)
    vert, horiz = position.split("-")
    if horiz == "left":
        x = margin
    elif horiz == "right":
        x = pr.width - margin - tw
    else:
        x = (pr.width - tw) / 2.0
    if vert == "top":
        y = margin + font_size
    else:
        y = pr.height - margin
    return (x, y)


def add_page_numbers(pdf_in, pdf_out, spec: Dict[str, Any],
                     pages: Optional[Sequence[int]] = None) -> None:
    """Нумерация страниц поверх готового PDF — без растра (insert_text).

    pdf_in/pdf_out — пути; страницы применения: `pages` (1-based), None = все.

    Ключи словаря `spec`:
      format: str = "{page}" — шаблон с токенами {page} и {total};
        буквальный текст сохраняется.
      position: str = "bottom-center" — bottom/top-left/center/right.
      start: int = 1 — номер на первой нумеруемой странице физически;
        фактический номер = physical_1based + (start - 1) (сдвиг всей
        нумерации, даже если задан pages).
      font_size: float = 11.0.
      color: Optional[Tuple[int,int,int]] = (0,0,0) — чёрный (0..255 или 0..1).
      margin: float = 36.0 — отступ от края страницы, пункты.
      font: Optional[str] = "helv" — шрифт fitz. ВНИМАНИЕ: кириллица в
        стандартном helv не поддерживается (нужен fontname с кириллической
        кодировкой/встроенным TTF); латиница и цифры работают всегда.

    Ошибки (открыть/битый PDF, невалидный position/format/pages, выход за
    диапазон страниц) — PdfStudioError.
    """
    in_p, out_p = Path(pdf_in), Path(pdf_out)
    if not isinstance(spec, dict):
        raise PdfStudioError("Некорректная спецификация нумерации", file=str(in_p))
    fmt = spec.get("format")
    if fmt is None:
        fmt = "{page}"
    try:
        probe = str(fmt).format(**{"page": 0, "total": 1})
    except (KeyError, IndexError, ValueError) as exc:
        raise PdfStudioError(
            "Некорректный шаблон нумерации {!r}: поддерживаются {{page}} и "
            "{{total}}".format(spec.get("format")), file=str(in_p)) from exc
    if not probe.strip():
        raise PdfStudioError("Шаблон нумерации пуст", file=str(in_p))
    fmt = str(fmt)
    position = spec.get("position") or "bottom-center"
    if position not in _NUMBER_POSITIONS:
        raise PdfStudioError(
            "Неизвестная позиция нумерации: {!r} (ожидается одна из: {})".format(
                position, ", ".join(sorted(_NUMBER_POSITIONS))), file=str(in_p))
    try:
        start = int(spec.get("start", 1))
    except (TypeError, ValueError) as exc:
        raise PdfStudioError(
            "Параметр «start» должен быть целым числом", file=str(in_p)) from exc
    font_size = _as_float(spec.get("font_size"), 11.0, "font_size", in_p)
    color = _as_color(spec.get("color"), (0.0, 0.0, 0.0), in_p)
    margin = _as_float(spec.get("margin"), 36.0, "margin", in_p)
    fontname, fontfile = _resolve_font(spec.get("font"), in_p)

    doc = _open_doc(in_p, "нумерация")
    try:
        n_pages = len(doc)
        targets = _resolve_pages(pages, n_pages, in_p)
        for idx in targets:
            page = doc[idx]
            _derotate(page)
            number = (idx + 1) + (start - 1)
            text = fmt.replace("{page}", str(number)).replace(
                "{total}", str(n_pages))
            x, y = _number_position(page, text, position, margin, font_size,
                                    fontname, fontfile, in_p)
            try:
                page.insert_text(fitz.Point(x, y), text, fontsize=font_size,
                                 fontname=fontname, fontfile=fontfile,
                                 color=color, overlay=True)
            except Exception as exc:
                raise PdfStudioError(
                    "Не удалось вставить номер страницы: {}".format(exc),
                    file=str(in_p)) from exc
        _ensure_parent(out_p)
        doc.save(str(out_p))
    except PdfStudioError:
        raise
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось пронумеровать страницы: {}".format(exc),
            file=str(in_p)) from exc
    finally:
        doc.close()
    log.info("page numbers: %d page(s) -> %s", len(targets), out_p.name)




def apply_watermark_to_page(page: fitz.Page, watermark: Dict[str, Any],
                            in_p: Path) -> None:
    """Наложить водяной знак на открытую страницу (in-memory, без сохранения).

    Ключи `watermark` — те же, что у add_watermark. Меняет страницу в открытом
    документе; результат не пишется на диск (рендерит вызывающий)."""
    _derotate(page)
    if not isinstance(watermark, dict) or not watermark:
        raise PdfStudioError("Водяной знак не задан", file=str(in_p))
    text = watermark.get("text")
    image = watermark.get("image")
    if not (text or image):
        raise PdfStudioError(
            "Водяной знак пуст: укажите текст или изображение", file=str(in_p))
    opacity = max(0.0, min(1.0,
                 _as_float(watermark.get("opacity"), 0.30, "opacity", in_p)))
    color = _as_color(watermark.get("color"), (0.5, 0.5, 0.5), in_p)
    font_size = _as_float(watermark.get("font_size"), 48.0, "font_size", in_p)
    angle = _as_float(watermark.get("angle"), 45.0, "angle", in_p)
    position = watermark.get("position") or "center"
    if position not in ("center", "tile"):
        raise PdfStudioError(
            "Неизвестная позиция водяного знака: {!r}".format(position),
            file=str(in_p))
    image_scale = _as_float(watermark.get("image_scale"), 1.0,
                            "image_scale", in_p)
    fontname, fontfile = _resolve_font(watermark.get("font"), in_p)

    workdir: Optional[Path] = None
    img_path: Optional[Path] = None
    try:
        if image:
            src = Path(image)
            if not src.is_file():
                raise PdfStudioError(
                    "Файл изображения водяного знака не найден", file=str(src))
            workdir = Path(tempfile.mkdtemp(prefix="pdfse-overlay-"))
            img_path = _save_png_with_opacity(str(src), opacity, workdir)
            with Image.open(str(img_path)) as im:
                img_w, img_h = im.size
            rect = _watermark_rect(page, watermark, position, in_p)
            target = _place_in_rect(img_w, img_h, rect, image_scale)
            page.insert_image(target, filename=str(img_path), overlay=True)
        if text:
            text = str(text)
            tw = _font_metrics(text, font_size, fontname, fontfile, in_p)
            rect = _watermark_rect(page, watermark, position, in_p)
            if position == "tile" and watermark.get("rect") is None:
                step_x = max(tw * 1.3, page.rect.width / 2.0)
                step_y = max(font_size * 4.0, page.rect.height / 3.0)
                y = step_y / 2.0
                while y < page.rect.height:
                    x = step_x / 2.0
                    row_off = step_x / 2.0 if int(y / step_y) % 2 else 0.0
                    while x - row_off < page.rect.width:
                        cell = fitz.Rect(x - row_off, y - font_size,
                                         x - row_off + tw, y + font_size)
                        anchor = _text_anchor(page, text, font_size, angle,
                                              cell, tw)
                        _insert_text_rotated(page, anchor, text, font_size,
                                             angle, color, opacity, fontname,
                                             fontfile)
                        x += step_x
                    y += step_y
            else:
                anchor = _text_anchor(page, text, font_size, angle, rect, tw)
                _insert_text_rotated(page, anchor, text, font_size, angle,
                                     color, opacity, fontname, fontfile)
    except PdfStudioError:
        raise
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось наложить водяной знак: {}".format(exc),
            file=str(in_p)) from exc
    finally:
        if img_path is not None and img_path.exists():
            img_path.unlink()
        if workdir is not None:
            try:
                workdir.rmdir()
            except OSError:
                pass


def apply_page_number_to_page(page: fitz.Page, spec: Dict[str, Any],
                              number: int, total: int, in_p: Path) -> None:
    """Вставить номер страницы на открытую страницу (in-memory, без сохранения).

    `number`/`total` — ГЛОБАЛЬНЫЕ номер и общее число страниц для подстановки
    {page}/{total}: превью рендерит страницу одного источника, а нумерация при
    сохранении применяется к слитому документу, поэтому вызывающий передаёт
    позицию страницы в итоговом порядке. Ключи `spec` — как у add_page_numbers
    (кроме вычисления номера из индекса — номер задан явно)."""
    _derotate(page)
    if not isinstance(spec, dict):
        raise PdfStudioError("Некорректная спецификация нумерации",
                             file=str(in_p))
    fmt = spec.get("format")
    if fmt is None:
        fmt = "{page}"
    try:
        probe = str(fmt).format(**{"page": 0, "total": 1})
    except (KeyError, IndexError, ValueError) as exc:
        raise PdfStudioError(
            "Некорректный шаблон нумерации {!r}".format(spec.get("format")),
            file=str(in_p)) from exc
    if not probe.strip():
        raise PdfStudioError("Шаблон нумерации пуст", file=str(in_p))
    fmt = str(fmt)
    position = spec.get("position") or "bottom-center"
    if position not in _NUMBER_POSITIONS:
        raise PdfStudioError(
            "Неизвестная позиция нумерации: {!r}".format(position),
            file=str(in_p))
    font_size = _as_float(spec.get("font_size"), 11.0, "font_size", in_p)
    color = _as_color(spec.get("color"), (0.0, 0.0, 0.0), in_p)
    margin = _as_float(spec.get("margin"), 36.0, "margin", in_p)
    fontname, fontfile = _resolve_font(spec.get("font"), in_p)
    text = fmt.replace("{page}", str(number)).replace("{total}", str(total))
    x, y = _number_position(page, text, position, margin, font_size, fontname,
                            fontfile, in_p)
    try:
        page.insert_text(fitz.Point(x, y), text, fontsize=font_size,
                         fontname=fontname, fontfile=fontfile, color=color,
                         overlay=True)
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось вставить номер страницы: {}".format(exc),
            file=str(in_p)) from exc
