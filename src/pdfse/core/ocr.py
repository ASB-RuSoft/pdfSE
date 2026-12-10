"""Распознавание текста (OCR) через Tesseract.

Tesseract вызывается внешним процессом (subprocess) — новых Python-зависимостей
в wheelhouse нет; RPM требует tesseract + языковые пакеты rus/eng. Страницы PDF
рендерятся в PNG 300 dpi (core.render.pdf_to_images), каждая страница
распознаётся отдельно; изображения распознаются напрямую.

Поисковый PDF (recognize_searchable_pdf) — исходное изображение + НЕВИДИМЫЙ текст
по координатам слов из Tesseract-TSV (этот билд tesseract собран без нативного
PDF-вывода). Кириллице нужен системный TTF с кириллическим охватом (Noto/DejaVu).
"""

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

import fitz
from PIL import Image

from . import PdfStudioError
from .heif import supported_image_formats
from .render import pdf_to_images

log = logging.getLogger(__name__)

PathLike = Union[str, Path]

TESSERACT_TIMEOUT_SEC = 300
OCR_DPI = 300
SUPPORTED_LANGS = ("rus", "eng")
_IMAGE_EXTS = {"." + e.lower() for e in supported_image_formats()}


def tesseract_available() -> bool:
    """Бинарник tesseract есть в PATH."""
    return shutil.which("tesseract") is not None


def ocr_image(
    image_path: PathLike,
    langs: Sequence[str] = SUPPORTED_LANGS,
    timeout: int = TESSERACT_TIMEOUT_SEC,
) -> str:
    """Изображение → текст (Tesseract). Пустая строка — ничего не распознано."""
    p = Path(image_path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    langs_list = list(langs)
    if not langs_list:
        raise PdfStudioError("Не выбран язык распознавания")
    unknown = [l for l in langs_list if l not in SUPPORTED_LANGS]
    if unknown:
        raise PdfStudioError(
            "Неподдерживаемый язык распознавания: {} (допустимы: {})".format(
                ", ".join(unknown), ", ".join(SUPPORTED_LANGS))
        )
    try:
        proc = subprocess.run(
            ["tesseract", str(p), "stdout", "-l", "+".join(langs_list)],
            capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise PdfStudioError(
            "Tesseract не найден (установите пакет tesseract)", file=str(p)
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfStudioError(
            "Распознавание превысило {} с".format(timeout), file=str(p)
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        first = err.splitlines()[0] if err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка Tesseract: {}".format(first), file=str(p))
    return proc.stdout


def _file_page_count(path: Path) -> int:
    """Число страниц: PDF — по документу, изображение — 1."""
    if path.suffix.lower() == ".pdf":
        doc = fitz.open(str(path))
        try:
            n = len(doc)
        finally:
            doc.close()
        if n == 0:
            raise PdfStudioError("В PDF нет страниц", file=str(path))
        return n
    return 1


def recognize(
    paths: Sequence[PathLike],
    langs: Sequence[str] = SUPPORTED_LANGS,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> str:
    """PDF и изображения → текст.

    paths — файлы в порядке списка; PDF рендерятся в PNG 300 dpi. Результат —
    один текст с заголовками «=== <файл> — страница N из M ===» перед каждой
    страницей. on_progress(done_pages, total_pages).
    """
    path_list = [Path(p) for p in paths]
    if not path_list:
        raise PdfStudioError("Список файлов пуст")
    missing = [p for p in path_list if not p.is_file()]
    if missing:
        raise PdfStudioError("Файл не найден", file=str(missing[0]))
    bad = [p for p in path_list
           if p.suffix.lower() != ".pdf" and p.suffix.lower() not in _IMAGE_EXTS]
    if bad:
        raise PdfStudioError(
            "Формат не поддерживается распознаванием (нужны PDF или изображения)",
            file=str(bad[0]))
    counts = [_file_page_count(p) for p in path_list]
    total = sum(counts)

    tmp_dir = Path(tempfile.mkdtemp(prefix="pdfse-ocr-"))
    done = 0
    parts: List[str] = []
    try:
        for p, n in zip(path_list, counts):
            if p.suffix.lower() == ".pdf":
                imgs = pdf_to_images(p, tmp_dir, fmt="png", dpi=OCR_DPI)
            else:
                imgs = [p]
            for num, img in enumerate(imgs, start=1):
                text = ocr_image(img, langs).strip()
                parts.append(
                    "=== {} — страница {} из {} ===\n{}\n".format(p.name, num, n, text)
                )
                done += 1
                if on_progress is not None:
                    on_progress(done, total)
    finally:
        _remove_tree(tmp_dir)
    return "\n".join(parts)



_CANDIDATE_FONTS = (
    "/usr/share/fonts/google-noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)


def _find_cyrillic_font() -> str:
    """Первый существующий системный TTF с кириллицей."""
    for p in _CANDIDATE_FONTS:
        if Path(p).is_file():
            return p
    raise PdfStudioError(
        "Не найден системный шрифт с кириллицей (Noto Sans / DejaVu) — "
        "нужен для поискового PDF. Установка: dnf install -y google-noto-sans-fonts"
    )


def _word_boxes(
    image_path: PathLike,
    langs: Sequence[str] = SUPPORTED_LANGS,
    timeout: int = TESSERACT_TIMEOUT_SEC,
) -> List[Tuple[float, float, float, float, str]]:
    """Слова страницы с координатами: [(left, top, width, height, text), ...].

    Источник — Tesseract-TSV (уровень 5 = слово). Пустой список — текст не найден.
    """
    p = Path(image_path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    langs = [l for l in langs if l in SUPPORTED_LANGS]
    if not langs:
        raise PdfStudioError("Не выбран ни один поддерживаемый язык")
    cmd = ["tesseract", str(p), "stdout", "-l", "+".join(langs), "--dpi", str(OCR_DPI), "tsv"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise PdfStudioError(
            "Tesseract не найден (установите пакет tesseract)", file=str(p)
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfStudioError(
            "Распознавание превысило {} с".format(timeout), file=str(p)
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        first = err.splitlines()[0] if err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка Tesseract: {}".format(first), file=str(p))
    boxes: List[Tuple[float, float, float, float, str]] = []
    for line in proc.stdout.splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12 or f[0] != "5":
            continue
        text = f[11].strip()
        if not text:
            continue
        boxes.append((float(f[6]), float(f[7]), float(f[8]), float(f[9]), text))
    return boxes


def recognize_searchable_pdf(
    paths: Sequence[PathLike],
    langs: Sequence[str] = SUPPORTED_LANGS,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """PDF/изображения → ПОИСКОВЫЙ PDF: страница-изображение + невидимый
    текст в тех же координатах (Tesseract-TSV). Текст выделяется и ищется, виден
    исходный лист. Возвращает путь временного PDF (владеет вызывающий).

    Страницы входных PDF рендерятся 300 dpi — размер страницы результата совпадает
    с исходным; изображения трактуются как сканы 300 dpi.
    """
    path_list = [Path(p) for p in paths]
    if not path_list:
        raise PdfStudioError("Список файлов пуст")
    missing = [p for p in path_list if not p.is_file()]
    if missing:
        raise PdfStudioError("Файл не найден", file=str(missing[0]))
    bad = [p for p in path_list
           if p.suffix.lower() != ".pdf" and p.suffix.lower() not in _IMAGE_EXTS]
    if bad:
        raise PdfStudioError(
            "Формат не поддерживается распознаванием (нужны PDF или изображения)",
            file=str(bad[0]))

    font = _find_cyrillic_font()
    scale = 72.0 / OCR_DPI
    tmp_dir = Path(tempfile.mkdtemp(prefix="pdfse-ocr-pdf-"))
    out = Path(tempfile.mkstemp(prefix="pdfse-ocr-", suffix=".pdf")[1])
    doc = fitz.open()
    done = 0
    total_pages: List[int] = []
    try:
        for p in path_list:
            if p.suffix.lower() == ".pdf":
                imgs = pdf_to_images(p, tmp_dir, fmt="png", dpi=OCR_DPI)
            else:
                imgs = [p]
            total_pages.append(len(imgs))
            for img in imgs:
                with Image.open(str(img)) as pil_img:
                    w_px, h_px = pil_img.size
                w_pt, h_pt = w_px * scale, h_px * scale
                page = doc.new_page(width=w_pt, height=h_pt)
                page.insert_image(page.rect, filename=str(img))
                for left, top, width, height, text in _word_boxes(img, langs):
                    x = left * scale
                    y = (top + height * 0.85) * scale
                    size = max(3.0, height * scale)
                    page.insert_text(
                        (x, y), text, fontname="ocr", fontfile=font,
                        fontsize=size, render_mode=3, color=(1, 1, 1), fill=(1, 1, 1),
                    )
                done += 1
                if on_progress is not None:
                    on_progress(done, sum(total_pages))
        if doc.page_count == 0:
            raise PdfStudioError("Нет страниц для распознавания")
        doc.save(str(out))
        return out
    finally:
        doc.close()
        _remove_tree(tmp_dir)


def _remove_tree(path: Path) -> None:
    """Удалить временный каталог (тихо — это мусор после операции)."""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        log.warning("не удалось удалить временный каталог %s", path)


__all__ = [
    "tesseract_available", "ocr_image", "recognize", "recognize_searchable_pdf",
    "SUPPORTED_LANGS", "OCR_DPI", "TESSERACT_TIMEOUT_SEC",
]
