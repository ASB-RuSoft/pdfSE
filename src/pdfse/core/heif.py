"""HEIC/HEIF: инициализация pillow-heif, детект по magic-байтам, форматы для диалогов.

Критично: без ``register_heif_opener()`` Pillow не распознаёт HEIC
(UnidentifiedImageError). manylinux-колесо pillow-heif уже несёт libheif —
системная библиотека не нужна.
"""

import logging
from pathlib import Path
from typing import List, Optional

log = logging.getLogger(__name__)

_initialized: Optional[bool] = None

_HEIF_BRANDS = {
    b"heic",
    b"heix",
    b"hevc",
    b"hevx",
    b"mif1",
    b"mif2",
    b"msf1",
    b"hevm",
    b"hevs",
}


def init_heif() -> bool:
    """Регистрирует HEIF-опенер в Pillow. True, если HEIC/HEIF доступны."""
    global _initialized
    if _initialized is not None:
        return _initialized
    try:
        import pillow_heif
    except ImportError:
        log.warning("pillow-heif не установлен: HEIC/HEIF недоступны")
        _initialized = False
        return False
    try:
        pillow_heif.register_heif_opener()
    except Exception as exc:
        log.error("Не удалось инициализировать pillow-heif: %s", exc)
        _initialized = False
        return False
    log.info("HEIC/HEIF доступны (pillow-heif)")
    _initialized = True
    return True


def heif_available() -> bool:
    """Доступны ли HEIC/HEIF (без побочных эффектов)."""
    if _initialized is not None:
        return _initialized
    try:
        import pillow_heif

        return True
    except ImportError:
        return False


def is_heif(path) -> bool:
    """Детект HEIC/HEIF по magic-байтам: b"ftyp" + бренды из _HEIF_BRANDS.

    Без декодирования — быстро и безопасно для битых файлов.
    """
    p = Path(path)
    if not p.is_file():
        return False
    try:
        with p.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return False
    if len(head) < 12 or head[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(head[0:4], "big")
    if box_size < 12:
        return False
    limit = min(box_size, len(head))
    brands = {head[8:12]}
    pos = 12
    while pos + 4 <= limit:
        brands.add(head[pos : pos + 4])
        pos += 4
    return bool(brands & _HEIF_BRANDS)


def supported_image_formats() -> List[str]:
    """Форматы изображений, которые читает приложение (для диалогов)."""
    from PIL import Image

    exts = {e.lstrip(".").upper() for e in Image.registered_extensions()}
    exts.update(("HEIC", "HEIF"))
    return sorted(exts)


__all__ = ["init_heif", "heif_available", "is_heif", "supported_image_formats"]
