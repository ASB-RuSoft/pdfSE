"""Визуальная подпись: обработка изображения подписи и вставка в страницы PDF.

Подпись — изображение (скан/фото рукописной подписи на светлой бумаге):
светлый фон → альфа-канал, «чернила» одного цвета, общая прозрачность.
Вставка — PyMuPDF insert_image (overlay) в прямоугольник страницы: текст
страницы остаётся векторным и не растрируется.

Сохранённые подписи хранятся в <data_dir>/signatures/ оригинальными файлами
(повторное перекрашивание в другой цвет/прозрачность возможно без повторной
загрузки).
"""

import hashlib
import logging
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import fitz
from PIL import Image, ImageOps

from .. import data_dir
from . import PdfStudioError
from .image_ops import load_image

log = logging.getLogger(__name__)

_INK_STRENGTH = 1.7
_INK_CUTOFF = 30


def signatures_dir() -> Path:
    d = Path(data_dir()) / "signatures"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_signatures() -> List[Path]:
    """Сохранённые подписи, новые выше."""
    try:
        files = [p for p in signatures_dir().iterdir() if p.is_file()]
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def signature_hash(path) -> str:
    """SHA-256 содержимого файла (для дедупликации при повторной загрузке)."""
    h = hashlib.sha256()
    with open(Path(path), "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def find_signature_by_hash(digest: str) -> Optional[Path]:
    """Сохранённая подпись с таким же содержимым (None — нет)."""
    for p in list_signatures():
        try:
            if signature_hash(p) == digest:
                return p
        except OSError:
            continue
    return None


def save_signature(src) -> Path:
    """Копирует изображение в хранилище подписей; возвращает сохранённый путь.

    Файл сначала проверяется (должен открываться как изображение) — иначе он
    станет «мёртвым грузом» в списке. Коллизия имён — суффикс -N.
    """
    src_p = Path(src)
    load_image(src_p)
    d = signatures_dir()
    dest = d / src_p.name
    i = 1
    while dest.exists():
        dest = d / "{}-{}{}".format(src_p.stem, i, src_p.suffix)
        i += 1
    shutil.copy2(str(src_p), str(dest))
    log.info("signature saved: %s", dest.name)
    return dest


def delete_signature(path) -> None:
    """Удаляет подпись из хранилища (только файлы внутри каталога подписей)."""
    p = Path(path).resolve()
    if p.parent != signatures_dir().resolve() or not p.is_file():
        raise PdfStudioError("Файл не найден в хранилище подписей", file=str(p))
    p.unlink()
    log.info("signature deleted: %s", p.name)


def prepare_signature(path, color: Optional[Tuple[int, int, int]] = None,
                      opacity: float = 1.0) -> Image.Image:
    """Изображение подписи → RGBA со светлым фоном, вырезанным в прозрачность.

    color=None — исходный цвет «чернил» скана (меняется только альфа);
    кортеж (r, g, b) — тонировка чернил в этот цвет. opacity — общая
    прозрачность (0..1).
    """
    img = load_image(path)
    gray = img.convert("L")
    alpha = ImageOps.invert(gray)
    alpha = alpha.point(
        lambda v: 0 if v < _INK_CUTOFF else min(255, int(v * _INK_STRENGTH))
    )
    opacity = max(0.0, min(1.0, float(opacity)))
    alpha = alpha.point(lambda v: int(v * opacity))
    if color is None:
        out = img.convert("RGBA")
    else:
        out = Image.new(
            "RGBA", img.size, (int(color[0]), int(color[1]), int(color[2]), 0))
    out.putalpha(alpha)
    return out


def apply_signatures(pdf_in, pdf_out, signatures: Dict[int, List[dict]], workdir) -> None:
    """Вставляет подписи в страницы готового документа (финальный шаг сохранения).

    signatures: {позиция в финальном документе (1-based): [спеки]}; спека —
    {"image", "color" — (r, g, b) или None (исходный цвет скана), "opacity",
    "x0", "y0", "w"}; x0/y0/w — доли ширины/высоты страницы (левый верхний угол
    и ширина подписи). На одной странице может быть несколько подписей.
    workdir — каталог для промежуточных PNG.
    """
    in_p, out_p = Path(pdf_in), Path(pdf_out)
    if not signatures:
        return
    log.info("signatures: %d page(s) -> %s", len(signatures), in_p.name)
    try:
        doc = fitz.open(str(in_p))
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть документ для подписи: {}".format(exc), file=str(in_p)
        ) from exc
    try:
        n_pages = len(doc)
        for pos in sorted(signatures):
            if not 1 <= pos <= n_pages:
                raise PdfStudioError(
                    "Подпись: страница {} отсутствует в документе (всего {})".format(
                        pos, n_pages), file=str(in_p))
            page = doc[pos - 1]
            pw, ph = page.rect.width, page.rect.height
            for i, spec in enumerate(signatures[pos]):
                img = prepare_signature(spec["image"], spec.get("color"),
                                        spec.get("opacity", 1.0))
                aspect = img.height / max(1, img.width)
                w_pt = max(1.0, min(float(spec["w"]) * pw, pw * 0.98))
                h_pt = w_pt * aspect
                x0 = min(max(0.0, float(spec["x0"])) * pw, max(0.0, pw - w_pt))
                y0 = min(max(0.0, float(spec["y0"])) * ph, max(0.0, ph - h_pt))
                rect = fitz.Rect(x0, y0, x0 + w_pt, y0 + h_pt)
                tmp_png = Path(workdir) / "sig-{}-{}.png".format(pos, i)
                img.save(str(tmp_png), format="PNG")
                try:
                    page.insert_image(rect, filename=str(tmp_png), overlay=True)
                finally:
                    tmp_png.unlink()
        doc.save(str(out_p))
    except PdfStudioError:
        raise
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось вставить подпись: {}".format(exc), file=str(in_p)
        ) from exc
    finally:
        doc.close()
