"""Определение формата файла по СОДЕРЖИМОМУ (magic-байты) — для файлов без
расширения или с ненадёжным расширением.

Сканеры и скан-сервисы часто выдают файлы без расширения (длинное opaque-имя);
распознавание одного расширения такое отбраковывает. Здесь — сигнатуры первых
байтов распространённых форматов скана/изображения/PDF. HEIC/HEIF здесь НЕ
определяем (у него уточнённый брендовый детект в heif.is_heif)."""
from pathlib import Path
from typing import Optional

IMAGE_FORMATS = frozenset({"jpeg", "png", "tiff", "gif", "bmp", "webp"})


def detect(path) -> Optional[str]:
    """Формат по сигнатуре содержимого: 'pdf'/'jpeg'/'png'/'tiff'/'gif'/'bmp'/
    'webp' или None, если ни одна известная сигнатура не совпала.

    Читает первые 16 байт (дешево, файл целиком не загружается). Ошибки
    чтения (нет файла/прав) — None (вызывающий решает судьбу файла)."""
    try:
        with open(Path(path), "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head.startswith(b"BM"):
        return "bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


__all__ = ["detect", "IMAGE_FORMATS"]