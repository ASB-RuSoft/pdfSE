"""Сжатие PDF: «быстрый» (перерисовка страниц) и «глубокий» (Ghostscript, опц.).

«Быстрый»: страницы рендерятся в JPEG заданного DPI/качества — сильно уменьшает
сканы. «Глубокий»: Ghostscript -dPDFSETTINGS=/ebook; если gs не установлен —
PdfStudioError с подсказкой — приложение не падает.
"""

import io
import logging
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional, Union

import fitz
from PIL import Image

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]


def ghostscript_available() -> bool:
    """Установлен ли Ghostscript (опциональная зависимость)."""
    return shutil.which("gs") is not None


def _check_cancel(event: Optional[threading.Event]) -> None:
    if event is not None and event.is_set():
        raise PdfStudioError("Операция отменена")


def compress_fast(
    src: PathLike,
    out: PathLike,
    dpi: int = 150,
    jpeg_quality: int = 80,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """«Быстрое» сжатие: перерисовка страниц в JPEG (DPI/качество настраиваются).

    on_progress(done_pages, total_pages).
    """
    p = Path(src)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    out_p = Path(out)
    try:
        doc = fitz.open(str(p))
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть PDF (файл повреждён или это не PDF): {}".format(exc),
            file=str(p),
        ) from exc
    result = fitz.open()
    try:
        matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        total = len(doc)
        for i in range(total):
            _check_cancel(cancel_event)
            page = doc[i]
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=jpeg_quality)
            new_page = result.new_page(width=page.rect.width, height=page.rect.height)
            new_page.insert_image(new_page.rect, stream=buf.getvalue())
            if on_progress is not None:
                on_progress(i + 1, total)
    finally:
        doc.close()
    try:
        out_p.parent.mkdir(parents=True, exist_ok=True)
        result.save(str(out_p))
    except Exception as exc:
        raise PdfStudioError("Не удалось записать PDF: {}".format(exc), file=str(out_p)) from exc
    finally:
        result.close()
    return out_p


_EBOOK_PARAMS = [
    "-dColorImageResolution=150",
    "-dGrayImageResolution=150",
    "-dMonoImageResolution=300",
    "-dDownsampleColorImages=true",
    "-dDownsampleGrayImages=true",
    "-dDownsampleMonoImages=true",
    "-dColorImageDownsampleThreshold=1.0",
    "-dGrayImageDownsampleThreshold=1.0",
    "-dMonoImageDownsampleThreshold=1.0",
]


def compress_deep(
    src: PathLike,
    out: PathLike,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """«Глубокое» сжатие через Ghostscript (pdfwrite + параметры /ebook)."""
    if not ghostscript_available():
        raise PdfStudioError(
            "Ghostscript не установлен. Установите пакет ghostscript (dnf install -y ghostscript)"
        )
    p = Path(src)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    out_p = Path(out)
    _check_cancel(cancel_event)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "gs",
        "-dNOPAUSE",
        "-dBATCH",
        "-dQUIET",
        "-sDEVICE=pdfwrite",
        "-sOutputFile={}".format(out_p),
    ] + _EBOOK_PARAMS + [str(p)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as exc:
        raise PdfStudioError("Не удалось запустить Ghostscript: {}".format(exc), file=str(p)) from exc
    if proc.returncode != 0 or not out_p.is_file():
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise PdfStudioError(
            "Ghostscript завершился с ошибкой: {}".format(detail[-1] if detail else "неизвестно"),
            file=str(p),
        )
    return out_p


def compress(
    src: PathLike,
    out: PathLike,
    mode: str = "fast",
    dpi: int = 150,
    jpeg_quality: int = 80,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Сжатие PDF: mode «fast» (перерисовка) или «deep» (Ghostscript)."""
    log.info("start: compress (%s)", mode)
    try:
        if mode == "fast":
            result = compress_fast(
                src, out, dpi=dpi, jpeg_quality=jpeg_quality,
                cancel_event=cancel_event, on_progress=on_progress,
            )
        elif mode == "deep":
            result = compress_deep(src, out, cancel_event=cancel_event)
        else:
            raise PdfStudioError("Неизвестный режим сжатия: {} (допустимы fast, deep)".format(mode))
    except Exception:
        log.exception("failed: compress (%s)", mode)
        raise
    log.info("finish: compress (%s) -> %s", mode, result)
    return result


__all__ = ["compress", "compress_fast", "compress_deep", "ghostscript_available"]
