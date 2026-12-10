"""Тема оформления: системная / светлая / dark палитра QApplication.

Режим берётся из config ("theme": system|light|dark). Стиль (QStyle) НЕ
меняется — нативный сохраняет геометрию виджетов; меняется только палитра
(app.setPalette): тёмные тона подобраны так, что яркость Window < 128 —
порог common.is_dark_palette, на который завязаны стили плиток и изометрии.

Для system сохраняется эталонная палитра, снятая ДО первого setPalette:
Qt не даёт штатного способа «вернуть системную палитру», а повторный запуск
приложения подхватывает её от системы заново (снимок живёт только в рамках
процесса).
"""

import logging
from typing import Dict, Optional

from PySide6.QtGui import QColor, QPalette

from ..core import config as core_config

log = logging.getLogger(__name__)

__all__ = ["apply_theme", "current_mode"]

MODES = ("system", "light", "dark")

_DARK_COLORS: Dict[str, str] = {
    "Window": "#2b2f36",
    "Button": "#3a3f47",
    "Text": "#eceff4",
    "WindowText": "#eceff4",
    "Base": "#23272d",
    "AlternateBase": "#32373e",
    "ToolTipBase": "#2b2f36",
    "ToolTipText": "#eceff4",
    "PlaceholderText": "#8a919c",
    "Highlight": "#3b6ea5",
    "HighlightedText": "#ffffff",
    "ButtonText": "#eceff4",
    "Link": "#74a9e0",
}

_LIGHT_COLORS: Dict[str, str] = {
    "Window": "#f0f0f0",
    "Button": "#f0f0f0",
    "Text": "#1c1e22",
    "WindowText": "#1c1e22",
    "Base": "#ffffff",
    "AlternateBase": "#eef0f3",
    "ToolTipBase": "#fffde5",
    "ToolTipText": "#1c1e22",
    "PlaceholderText": "#7a8089",
    "Highlight": "#308cc6",
    "HighlightedText": "#ffffff",
    "ButtonText": "#1c1e22",
    "Link": "#1a6fbf",
}

_original_palette: Optional[QPalette] = None


def _build(base: QPalette, colors: Dict[str, str], disabled_hex: str) -> QPalette:
    """Палитра из базовой с перезаписью известных ролей.

    Disabled-группа задаётся явно: наследование от системной базы даёт там
    тёмный текст (напр. Text=#000000), нечитаемый на тёмной палитре.
    BrightText/NightText в Qt6 не используются — не трогаем."""
    pal = QPalette(base)
    for role_name, hex_value in colors.items():
        pal.setColor(getattr(QPalette.ColorRole, role_name), QColor(hex_value))
    dis = QColor(disabled_hex)
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText,
                 QPalette.ColorRole.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, dis)
    return pal


def apply_theme(app, mode: str) -> None:
    """Применить тему к приложению: system — вернуть снятую ранее системную
    палитру, light/dark — setPalette эталонной.

    Вызывается до создания MainWindow (окно и плитки строятся по палитре) и
    при смене темы на лету (вместе с пересозданием окна). Неизвестный режим —
    system. app=None (приложения ещё нет) — тихо."""
    global _original_palette
    if app is None or mode not in MODES:
        mode = "system"
    if _original_palette is None:
        _original_palette = QPalette(app.palette())
    if mode == "system":
        app.setPalette(_original_palette)
    elif mode == "dark":
        app.setPalette(_build(_original_palette, _DARK_COLORS, "#7d8590"))
    else:
        app.setPalette(_build(_original_palette, _LIGHT_COLORS, "#9aa0a6"))
    log.info("theme applied: %s", mode)


def current_mode() -> str:
    """Режим темы из config; неизвестное значение — system."""
    mode = core_config.get_setting("theme", "system")
    return mode if mode in MODES else "system"
