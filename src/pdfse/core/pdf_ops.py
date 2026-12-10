"""PDF-операции на pypdf (чистый Python): merge/split/rotate/reorder/пароль/метаданные.

Чистые функции «путь → путь» без импорта GUI. Все ошибки библиотек
оборачиваются в PdfStudioError(message, file=...). Логирование
start/finish/duration.

Нумерация страниц везде с 1 (как видит пользователь).
Зашифрованные PDF: пароль берётся из аргумента ``password`` либо запрашивается
колбэком ``ask_password(file_path) -> str`` (в GUI — диалог).
"""

import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from pypdf import PdfReader, PdfWriter

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]
PasswordPrompt = Callable[[str], str]

_METADATA_KEYS: Dict[str, str] = {
    "title": "/Title",
    "author": "/Author",
    "subject": "/Subject",
    "keywords": "/Keywords",
    "creator": "/Creator",
    "producer": "/Producer",
}

_ROTATE_ANGLES = (90, 180, 270)


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _open_reader(
    path: PathLike,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> PdfReader:
    """Открывает PDF (strict=False); зашифрованный — с паролем/колбэком."""
    p = Path(path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    try:
        reader = PdfReader(str(p), strict=False)
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть PDF (файл повреждён или это не PDF): {}".format(exc),
            file=str(p),
        ) from exc
    if reader.is_encrypted:
        pwd = password
        if pwd is None and ask_password is not None:
            try:
                pwd = ask_password(str(p))
            except Exception as exc:
                raise PdfStudioError("Не удалось запросить пароль: {}".format(exc), file=str(p)) from exc
        try:
            status = reader.decrypt(pwd or "")
        except Exception as exc:
            raise PdfStudioError("Не удалось расшифровать PDF: {}".format(exc), file=str(p)) from exc
        if status == 0:
            raise PdfStudioError("Неверный пароль для зашифрованного PDF", file=str(p))
    return reader


def _write(writer: PdfWriter, out: PathLike) -> Path:
    out_p = Path(out)
    try:
        _ensure_parent(out_p)
        with out_p.open("wb") as fh:
            writer.write(fh)
    except Exception as exc:
        raise PdfStudioError("Не удалось записать результирующий файл: {}".format(exc), file=str(out_p)) from exc
    return out_p


def _timed(name: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Лог start/finish/duration каждой операции."""
    log.info("start: %s", name)
    t0 = time.monotonic()
    try:
        result = func(*args, **kwargs)
    except Exception:
        log.exception("failed: %s (%.3f s)", name, time.monotonic() - t0)
        raise
    log.info("finish: %s (%.3f s)", name, time.monotonic() - t0)
    return result


def page_count(
    path: PathLike,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> int:
    """Количество страниц в PDF."""

    def _op() -> int:
        return len(_open_reader(path, password, ask_password).pages)

    return _timed("page_count", _op)


def needs_password(path: PathLike) -> bool:
    """Требует ли PDF пароль (для GUI: спросить до запуска операции)."""
    p = Path(path)
    if not p.is_file():
        raise PdfStudioError("Файл не найден", file=str(p))
    try:
        return PdfReader(str(p), strict=False).is_encrypted
    except Exception as exc:
        raise PdfStudioError(
            "Не удалось открыть PDF (файл повреждён или это не PDF): {}".format(exc),
            file=str(p),
        ) from exc


def get_metadata(
    path: PathLike,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> Dict[str, str]:
    """Метаданные (title/author/subject/keywords/creator/producer), если есть."""

    def _op() -> Dict[str, str]:
        reader = _open_reader(path, password, ask_password)
        meta = reader.metadata or {}
        result: Dict[str, str] = {}
        for plain, key in _METADATA_KEYS.items():
            value = meta.get(key)
            if value is not None:
                result[plain] = str(value).strip()
        return result

    return _timed("get_metadata", _op)


def merge(
    files: Sequence[PathLike],
    out: PathLike,
    ask_password: Optional[PasswordPrompt] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Склеивает несколько PDF в один (в заданном порядке).

    on_progress(done_files, total_files) — вызывается после обработки каждого файла.
    """

    def _op() -> Path:
        file_list = list(files)
        if not file_list:
            raise PdfStudioError("Список файлов для склейки пуст")
        writer = PdfWriter()
        for i, f in enumerate(file_list):
            reader = _open_reader(f, ask_password=ask_password)
            for page in reader.pages:
                writer.add_page(page)
            if on_progress is not None:
                on_progress(i + 1, len(file_list))
        return _write(writer, out)

    return _timed("merge ({} файлов)".format(len(list(files))), _op)


def split(
    in_file: PathLike,
    ranges: Sequence[Tuple[int, int]],
    out_dir: PathLike,
    prefix: str = "part",
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> List[Path]:
    """Вырезает диапазоны страниц (1-based, включительно) в отдельные файлы.

    ranges=[(1, 2), (3, 5)] -> <out_dir>/<prefix>-01.pdf, <prefix>-02.pdf.
    on_progress(done_parts, total_parts).
    """

    def _op() -> List[Path]:
        reader = _open_reader(in_file, password, ask_password)
        n = len(reader.pages)
        range_list = list(ranges)
        if not range_list:
            raise PdfStudioError("Не указаны диапазоны страниц для разрезания", file=str(in_file))
        out_dir_p = Path(out_dir)
        _ensure_parent(out_dir_p / (prefix + ".tmp"))
        results: List[Path] = []
        for i, (start, end) in enumerate(range_list, start=1):
            if not isinstance(start, int) or not isinstance(end, int):
                raise PdfStudioError(
                    "Некорректный диапазон страниц: ({}, {})".format(start, end), file=str(in_file)
                )
            if start < 1 or end > n or start > end:
                raise PdfStudioError(
                    "Диапазон ({}, {}) вне документа (страниц: {})".format(start, end, n),
                    file=str(in_file),
                )
            writer = PdfWriter()
            for idx in range(start - 1, end):
                writer.add_page(reader.pages[idx])
            results.append(_write(writer, out_dir_p / "{}-{:02d}.pdf".format(prefix, i)))
            if on_progress is not None:
                on_progress(i, len(range_list))
        return results

    return _timed("split", _op)


def rotate(
    in_file: PathLike,
    pages_map: Dict[int, int],
    out: PathLike,
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Поворот страниц: {номер (1-based): угол}, углы 90/180/270 (относительно текущего)."""

    def _op() -> Path:
        reader = _open_reader(in_file, ask_password=ask_password)
        n = len(reader.pages)
        for num in pages_map:
            if not isinstance(num, int) or num < 1 or num > n:
                raise PdfStudioError(
                    "Номер страницы {} вне документа (страниц: {})".format(num, n), file=str(in_file)
                )
        writer = PdfWriter()
        for i, page in enumerate(reader.pages, start=1):
            if i in pages_map:
                angle = pages_map[i]
                if angle not in _ROTATE_ANGLES:
                    raise PdfStudioError(
                        "Недопустимый угол поворота страницы {}: {} (допускаются 90/180/270)".format(
                            i, angle
                        ),
                        file=str(in_file),
                    )
                page.rotate(angle)
            writer.add_page(page)
        return _write(writer, out)

    return _timed("rotate", _op)


def reorder(
    in_file: PathLike,
    order: Sequence[int],
    out: PathLike,
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Изменение порядка страниц: order — перестановка чисел 1..N (1-based)."""

    def _op() -> Path:
        reader = _open_reader(in_file, ask_password=ask_password)
        n = len(reader.pages)
        order_list = list(order)
        if sorted(order_list) != list(range(1, n + 1)):
            raise PdfStudioError(
                "Некорректный порядок страниц: ожидается перестановка 1..{}, получено {}".format(
                    n, order_list
                ),
                file=str(in_file),
            )
        writer = PdfWriter()
        for num in order_list:
            writer.add_page(reader.pages[num - 1])
        return _write(writer, out)

    return _timed("reorder", _op)


def select_pages(
    in_file: PathLike,
    pages: Sequence[int],
    out: PathLike,
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Выбор и порядок страниц: pages — номера 1-based в нужном порядке (можно подмножество).

    В отличие от reorder допускает удаление страниц (подмножество вместо перестановки).
    """

    def _op() -> Path:
        reader = _open_reader(in_file, ask_password=ask_password)
        n = len(reader.pages)
        page_list = list(pages)
        if not page_list:
            raise PdfStudioError("Список страниц пуст", file=str(in_file))
        seen = set()
        for num in page_list:
            if not isinstance(num, int) or num < 1 or num > n:
                raise PdfStudioError(
                    "Некорректный номер страницы: {} (страниц: {})".format(num, n),
                    file=str(in_file),
                )
            if num in seen:
                raise PdfStudioError("Дубликат страницы {}".format(num), file=str(in_file))
            seen.add(num)
        writer = PdfWriter()
        for num in page_list:
            writer.add_page(reader.pages[num - 1])
        return _write(writer, out)

    return _timed("select_pages", _op)


def set_password(
    in_file: PathLike,
    out: PathLike,
    user_password: Optional[str] = None,
    owner_password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Установка пароля: user — для открытия, owner — для печати/редактирования."""

    def _op() -> Path:
        if not user_password and not owner_password:
            raise PdfStudioError("Не задан пароль (user_password или owner_password)")
        reader = _open_reader(in_file, ask_password=ask_password)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        meta = {}
        src_meta = reader.metadata or {}
        for plain, key in _METADATA_KEYS.items():
            value = src_meta.get(key)
            if value is not None:
                meta[key] = str(value)
        if meta:
            writer.add_metadata(meta)
        writer.encrypt(user_password=user_password or "", owner_password=owner_password)
        return _write(writer, out)

    return _timed("set_password", _op)


def unlock(
    in_file: PathLike,
    out: PathLike,
    password: Optional[str] = None,
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Снятие пароля при известном пароле (для нешифрованного — копия)."""

    def _op() -> Path:
        reader = _open_reader(in_file, password, ask_password)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        return _write(writer, out)

    return _timed("unlock", _op)


def set_metadata(
    in_file: PathLike,
    out: PathLike,
    metadata: Dict[str, str],
    ask_password: Optional[PasswordPrompt] = None,
) -> Path:
    """Редактирование метаданных (title/author/subject/keywords/creator/producer)."""

    def _op() -> Path:
        reader = _open_reader(in_file, ask_password=ask_password)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        clean: Dict[str, str] = {}
        for key, value in (metadata or {}).items():
            pdf_key = _METADATA_KEYS.get(str(key).lower())
            if pdf_key is None:
                raise PdfStudioError(
                    "Неизвестное поле метаданных: {} (допустимы: {})".format(
                        key, ", ".join(sorted(_METADATA_KEYS))
                    )
                )
            clean[pdf_key] = str(value)
        writer.add_metadata(clean)
        return _write(writer, out)

    return _timed("set_metadata", _op)


__all__ = [
    "merge",
    "split",
    "rotate",
    "reorder",
    "select_pages",
    "set_password",
    "unlock",
    "set_metadata",
    "page_count",
    "get_metadata",
]
