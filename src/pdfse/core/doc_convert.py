"""Конвертация документов в PDF через LibreOffice headless (soffice).

LibreOffice — опциональная зависимость (``Suggests:`` в RPM):
если не установлен — PdfStudioError с подсказкой установки, приложение не падает.

Механика:
- поиск бинарника: ``soffice`` → ``libreoffice`` (shutil.which);
- конвертация в отдельном temp-dir: ``soffice --headless --convert-to pdf``;
- собственный профиль (``-env:UserInstallation``) на каждый запуск — без конфликтов
  с пользовательским профилем LibreOffice и его stale-lock'ов;
- lock-файл в tempdir (flock, неблокирующий опрос) — один инстанс конвертации
  за раз; ожидание с таймаутом и проверкой отмены (UI не подвешивается);
- таймаут самой конвертации (по умолчанию 120 с) через subprocess.run(timeout=...).

Форматы: doc/docx/xls/xlsx/pptx/odt/ods/odp/txt/html/htm/rtf. Бинарные .doc/.xls
(MS Word/Excel 97) конвертируются тем же ``--convert-to pdf``. EPUB намеренно не
в списке: LibreOffice 7.x (AlterOS) не имеет импортного фильтра EPUB —
``--convert-to pdf`` завершается с rc=0, но выходного файла нет (молча).
"""

import fcntl
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, FrozenSet, Optional, Union

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]

SUPPORTED_EXTENSIONS: FrozenSet[str] = frozenset(
    {".doc", ".docx", ".xls", ".xlsx", ".pptx", ".odt", ".ods", ".odp",
     ".txt", ".html", ".htm", ".rtf"}
)

DEFAULT_TIMEOUT = 120.0
_LOCK_NAME = "pdfse-libreoffice.lock"


def find_soffice() -> Optional[str]:
    """Путь к бинарнику LibreOffice (soffice или libreoffice); None — не установлен."""
    return shutil.which("soffice") or shutil.which("libreoffice")


def libreoffice_available() -> bool:
    """Установлен ли LibreOffice (опциональная зависимость)."""
    return find_soffice() is not None


def is_document(path: PathLike) -> bool:
    """Является ли файл поддерживаемым документом (по расширению, без чтения)."""
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS


class _LibreOfficeLock:
    """Один инстанс LibreOffice-конвертации за раз.

    flock на lock-файле в tempdir; неблокирующий опрос с таймаутом ожидания и
    проверкой cancel_event, чтобы не подвешивать вызывающий поток/поток UI.
    """

    def __init__(
        self,
        wait_timeout: float = DEFAULT_TIMEOUT,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        self._wait_timeout = wait_timeout
        self._cancel_event = cancel_event
        self._fd: Optional[int] = None

    def acquire(self) -> None:
        fd = os.open(
            str(Path(tempfile.gettempdir()) / _LOCK_NAME), os.O_CREAT | os.O_RDWR, 0o644
        )
        deadline = time.monotonic() + self._wait_timeout
        while True:
            if self._cancel_event is not None and self._cancel_event.is_set():
                os.close(fd)
                raise PdfStudioError("Операция отменена")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise PdfStudioError(
                        "Не удалось начать конвертацию: LibreOffice занят другой операцией"
                    )
                time.sleep(0.2)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def convert_to_pdf(
    src: PathLike,
    out: Optional[PathLike] = None,
    timeout: float = DEFAULT_TIMEOUT,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Конвертация документа в PDF через LibreOffice headless.

    ``out`` — путь результата; если None — рядом с исходником с расширением .pdf.
    Ошибки (PdfStudioError): файл не найден, уже PDF, неподдерживаемый формат,
    LibreOffice не установлен, отмена, таймаут, сбой LibreOffice, сбой записи.
    Лог start/finish/duration.
    """
    p = Path(src)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        raise PdfStudioError("Файл уже в формате PDF — конвертация не нужна", file=str(p))
    if suffix not in SUPPORTED_EXTENSIONS:
        raise PdfStudioError(
            "Неподдерживаемый формат документа: {} (поддерживаются: {})".format(
                suffix, ", ".join(sorted(SUPPORTED_EXTENSIONS))
            ),
            file=str(p),
        )
    soffice = find_soffice()
    if soffice is None:
        raise PdfStudioError(
            "LibreOffice не установлен — нельзя сконвертировать документ в PDF. "
            "Установка: dnf install -y libreoffice-writer"
        )

    out_p = Path(out) if out is not None else p.with_suffix(".pdf")
    log.info("start: doc_convert %s -> %s", p.name, out_p.name)
    t0 = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix="pdfse-lo-"))
    lock = _LibreOfficeLock(wait_timeout=timeout, cancel_event=cancel_event)
    try:
        lock.acquire()
        if cancel_event is not None and cancel_event.is_set():
            raise PdfStudioError("Операция отменена")
        profile = workdir / "profile"
        cmd = [
            soffice,
            "--headless",
            "--norestore",
            "-env:UserInstallation={}".format(profile.resolve().as_uri()),
            "--convert-to",
            "pdf",
            "--outdir",
            str(workdir),
            str(p),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise PdfStudioError(
                "Таймаут конвертации ({} с): LibreOffice не успел обработать документ".format(
                    int(timeout)
                ),
                file=str(p),
            ) from exc
        except Exception as exc:
            raise PdfStudioError(
                "Не удалось запустить LibreOffice: {}".format(exc), file=str(p)
            ) from exc
        produced = workdir / (p.stem + ".pdf")
        if proc.returncode != 0 or not produced.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise PdfStudioError(
                "LibreOffice не смог сконвертировать документ: {}".format(
                    detail[-1] if detail else "неизвестная ошибка"
                ),
                file=str(p),
            )
        try:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(produced), str(out_p))
        except Exception as exc:
            raise PdfStudioError(
                "Не удалось записать результирующий PDF: {}".format(exc), file=str(out_p)
            ) from exc
    finally:
        lock.release()
        shutil.rmtree(workdir, ignore_errors=True)
    if on_progress is not None:
        on_progress(1, 1)
    log.info("finish: doc_convert %s (%.3f s)", p.name, time.monotonic() - t0)
    return out_p


CONVERTIBLE_FORMATS: FrozenSet[str] = frozenset({"doc", "docx", "odt"})


def convert_format(
    src: PathLike,
    out: PathLike,
    target: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> Path:
    """Файл → документ формата ``target`` (doc/docx/odt) через LibreOffice headless.

    Для OCR-плитки — распознанный текст (.txt) в Word/OpenDocument.
    Ошибки (PdfStudioError): файл не найден, неизвестный формат, LibreOffice не
    установлен, таймаут, сбой LibreOffice, сбой записи.
    """
    target = target.lstrip(".").lower()
    if target not in CONVERTIBLE_FORMATS:
        raise PdfStudioError(
            "Неподдерживаемый формат результата: {} (поддерживаются: {})".format(
                target, ", ".join(sorted(CONVERTIBLE_FORMATS))
            )
        )
    p = Path(src)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    soffice = find_soffice()
    if soffice is None:
        raise PdfStudioError(
            "LibreOffice не установлен — нельзя сохранить в формате .{}".format(target) +
            ". Установка: dnf install -y libreoffice-writer"
        )

    out_p = Path(out)
    log.info("start: convert_format %s -> %s (%s)", p.name, out_p.name, target)
    t0 = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix="pdfse-lo-"))
    lock = _LibreOfficeLock(wait_timeout=timeout)
    try:
        lock.acquire()
        profile = workdir / "profile"
        cmd = [
            soffice,
            "--headless",
            "--norestore",
            "-env:UserInstallation={}".format(profile.resolve().as_uri()),
            "--convert-to",
            target,
            "--outdir",
            str(workdir),
            str(p),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise PdfStudioError(
                "Таймаут конвертации ({} с): LibreOffice не успел обработать файл".format(
                    int(timeout)
                ),
                file=str(p),
            ) from exc
        except Exception as exc:
            raise PdfStudioError(
                "Не удалось запустить LibreOffice: {}".format(exc), file=str(p)
            ) from exc
        produced = workdir / (p.stem + "." + target)
        if proc.returncode != 0 or not produced.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise PdfStudioError(
                "LibreOffice не смог сконвертировать файл: {}".format(
                    detail[-1] if detail else "неизвестная ошибка"
                ),
                file=str(p),
            )
        try:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(produced), str(out_p))
        except Exception as exc:
            raise PdfStudioError(
                "Не удалось записать результат: {}".format(exc), file=str(out_p)
            ) from exc
    finally:
        lock.release()
        shutil.rmtree(workdir, ignore_errors=True)
    log.info("finish: convert_format %s (%.3f s)", p.name, time.monotonic() - t0)
    return out_p


__all__ = [
    "SUPPORTED_EXTENSIONS",
    "CONVERTIBLE_FORMATS",
    "DEFAULT_TIMEOUT",
    "convert_to_pdf",
    "convert_format",
    "find_soffice",
    "is_document",
    "libreoffice_available",
]
