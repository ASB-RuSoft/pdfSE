"""Ядро pdfSE: чистые функции «путь/bytes → путь/bytes».

core/ не импортирует PySide6; UI вызывает только публичные функции core/.
Ошибки библиотек оборачиваются в PdfStudioError(message, file=...).
"""

from typing import Optional


class PdfStudioError(Exception):
    """Ошибка приложения: человекочитаемая причина + путь файла (если есть).

    UI показывает ``e.message`` как есть.
    """

    def __init__(self, message: str, file: Optional[str] = None) -> None:
        self.message = message
        self.file = file
        super().__init__(message)


__all__ = ["PdfStudioError"]
