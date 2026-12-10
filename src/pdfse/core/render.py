"""Рендер PDF (PyMuPDF): страница → pixmap (live-превью), PDF → PNG/JPEG.

Возвращает объекты PyMuPDF/пути — без импорта GUI; конвертация
pixmap → QImage происходит в ui/.
"""

import logging
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Union

import fitz

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]
PasswordPrompt = Callable[[str], str]


def _open_doc(
    path: PathLike,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
):
    """Открывает PDF (fitz); зашифрованный — с паролем/колбэком."""
    p = Path(path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    try:
        doc = fitz.open(str(p))
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть PDF (файл повреждён или это не PDF): {}".format(exc),
            file=str(p),
        ) from exc
    if doc.needs_pass:
        pwd = password
        if pwd is None and ask_password is not None:
            try:
                pwd = ask_password(str(p))
            except Exception as exc:
                doc.close()
                raise PdfStudioError("Не удалось запросить пароль: {}".format(exc), file=str(p)) from exc
        if doc.authenticate(pwd or "") == 0:
            doc.close()
            raise PdfStudioError("Неверный пароль для зашифрованного PDF", file=str(p))
    return doc


def pdf_page_count(path: PathLike, password: Optional[str] = None) -> int:
    """Число страниц PDF (быстро — без рендера; для списков/просмотра в GUI)."""
    doc = _open_doc(path, password)
    try:
        return len(doc)
    finally:
        doc.close()


def page_to_pixmap(
    path: PathLike,
    page_num: int = 1,
    dpi: int = 100,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> "fitz.Pixmap":
    """Рендер страницы (1-based) в pixmap с заданным разрешением (live-превью)."""
    doc = _open_doc(path, password, ask_password)
    try:
        if page_num < 1 or page_num > len(doc):
            raise PdfStudioError(
                "Страница {} вне документа (страниц: {})".format(page_num, len(doc)),
                file=str(path),
            )
        page = doc[page_num - 1]
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        return page.get_pixmap(matrix=matrix, alpha=False)
    finally:
        doc.close()


def page_to_pixmap_overlay(
    path: PathLike,
    page_num: int = 1,
    dpi: int = 100,
    watermark: Optional[dict] = None,
    numbering: Optional[dict] = None,
    number: Optional[int] = None,
    total: Optional[int] = None,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
    rotation: int = 0,
) -> "fitz.Pixmap":
    """Рендер страницы С водяным знаком / нумерацией, наложенными in-memory
    (live-превью). Файл не меняется: наложения вносятся в страницу открытого
    документа (те же хелперы core.overlay, что и при сохранении), результат не
    пишется на диск.

    `number`/`total` — ГЛОБАЛЬНЫЕ номер и число страниц для {page}/{total}
    нумерации: превью рендерит страницу одного источника, а при сохранении
    нумерция применяется к слитому документу, поэтому вызывающий (PagesPage)
    передаёт позицию страницы в итоговом порядке. None — номер/всего берутся из
    позиции страницы в этом документе. Без watermark и numbering — как
    page_to_pixmap. Ошибки — PdfStudioError.

    `rotation` — поворот страницы, заданный в РЕДАКТОРЕ (угол из _angles,
    градусы, кратно 90). Прикладывается к текущему /Rotate страницы ДО наложений
    (аддитивно, как pypdf page.rotate в save-пайплайне), а apply_*_to_page
    запекает его через remove_rotation — оверлей ложится в ИТОГОВОЙ ориентации
    страницы, как при сохранении (иначе превью вращало бы уже запечённый оверлей
    display-поворотом и тот уезжал бы на 90°).
    """
    from . import overlay

    doc = _open_doc(path, password, ask_password)
    try:
        if page_num < 1 or page_num > len(doc):
            raise PdfStudioError(
                "Страница {} вне документа (страниц: {})".format(page_num, len(doc)),
                file=str(path),
            )
        page = doc[page_num - 1]
        p = Path(path)
        if rotation:
            page.set_rotation((page.rotation + rotation) % 360)
        if watermark:
            overlay.apply_watermark_to_page(page, watermark, p)
        if numbering:
            num = number if number is not None else page_num
            tot = total if total is not None else len(doc)
            overlay.apply_page_number_to_page(page, numbering, num, tot, p)
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        return page.get_pixmap(matrix=matrix, alpha=False)
    finally:
        doc.close()


def image_to_pixmap_overlay(
    path: PathLike,
    dpi: int = 100,
    watermark: Optional[dict] = None,
    numbering: Optional[dict] = None,
    number: Optional[int] = None,
    total: Optional[int] = None,
    rotation: int = 0,
) -> "fitz.Pixmap":
    """Рендер ИЗОБРАЖЕНИЯ как страницы PDF с водяным знаком / нумерацией
    (live-превью источника-картинки).

    Согласовано с сохранением: изображение → страница PDF (размер по DPI
    метаданных изображения, тот же вывод width_pt = px/dpi*72, что в
    image_ops.images_to_pdf) → fitz-наложения (те же хелперы, что у
    add_*/apply_*) → pixmap. HEIC и прочие форматы декодирует image_ops.
    load_image. Требует заданным хотя бы один оверлей (для чистого рендера
    картинки — image_ops.load_image напрямую).

    `number`/`total` — глобальные номер страницы и всего страниц для нумерации
    (позиция страницы картинки в итоговом порядке; None — 1). Ошибки —
    PdfStudioError.

    `rotation` — поворот страницы, заданный в редакторе (угол из _angles);
    ставится на созданную страницу ДО наложений (запекаются remove_rotation-ом
    внутри apply_*), оверлей ложится в итоговой ориентации — как при сохранении.
    """
    import io

    from . import image_ops, overlay

    img = image_ops.load_image(path)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    stream = buf.getvalue()
    dpi_info = img.info.get("dpi")
    img_dpi = float(dpi_info[0]) if dpi_info and dpi_info[0] else 72.0
    w_pt = max(1.0, img.width / img_dpi * 72.0)
    h_pt = max(1.0, img.height / img_dpi * 72.0)
    p = Path(path)
    doc = fitz.open()
    try:
        page = doc.new_page(width=w_pt, height=h_pt)
        page.insert_image(page.rect, stream=stream)
        if rotation:
            page.set_rotation(rotation % 360)
        if watermark:
            overlay.apply_watermark_to_page(page, watermark, p)
        if numbering:
            overlay.apply_page_number_to_page(
                page, numbering,
                number if number is not None else 1,
                total if total is not None else 1, p)
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        return page.get_pixmap(matrix=matrix, alpha=False)
    finally:
        doc.close()


def page_pictures(
    path: PathLike,
    dpi: int = 50,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> List["fitz.Pixmap"]:
    """Миниатюры всех страниц (один проход по документу) — для списков страниц в GUI."""
    doc = _open_doc(path, password, ask_password)
    try:
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        return [page.get_pixmap(matrix=matrix, alpha=False) for page in doc]
    finally:
        doc.close()


def pdf_to_images(
    path: PathLike,
    out_dir: PathLike,
    fmt: str = "png",
    pages: Optional[Sequence[int]] = None,
    dpi: int = 150,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> List[Path]:
    """PDF → изображения (PNG/JPEG).

    pages — список номеров (1-based); None — все страницы.
    Имена: <stem>-p<номер:03d>.<png|jpeg>.
    on_progress(done_pages, total_pages).
    """
    fmt = fmt.lower().lstrip(".")
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("png", "jpeg"):
        raise PdfStudioError("Неподдерживаемый формат изображения: {} (допустимы png, jpeg)".format(fmt))
    doc = _open_doc(path, password, ask_password)
    out_dir_p = Path(out_dir)
    try:
        if pages is None:
            page_nums = list(range(1, len(doc) + 1))
        else:
            page_nums = list(pages)
            for num in page_nums:
                if num < 1 or num > len(doc):
                    raise PdfStudioError(
                        "Страница {} вне документа (страниц: {})".format(num, len(doc)),
                        file=str(path),
                    )
        out_dir_p.mkdir(parents=True, exist_ok=True)
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        results: List[Path] = []
        stem = Path(path).stem
        for num in page_nums:
            pix = doc[num - 1].get_pixmap(matrix=matrix, alpha=False)
            target = out_dir_p / "{}-p{:03d}.{}".format(stem, num, fmt)
            try:
                pix.save(str(target))
            except Exception as exc:
                raise PdfStudioError("Не удалось сохранить изображение: {}".format(exc), file=str(target)) from exc
            results.append(target)
            if on_progress is not None:
                on_progress(len(results), len(page_nums))
        return results
    finally:
        doc.close()


__all__ = ["page_to_pixmap", "page_pictures", "pdf_page_count", "pdf_to_images"]
