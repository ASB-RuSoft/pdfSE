"""Встраиваемый выбор цвета — сетка пресетов-swatches.

Замена вложенного модального QColorDialog: на части X11-WM диалог цвета,
открытый внутри другого модального диалога (exec), не поднимается на передний
план — окно существует, но не видно, а клики «проходят» в него вслепую.
Встраиваемые swatches этого лишены: они всегда видимы внутри диалога и не
создают вложенного модального цикла.
"""
from typing import List, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QGridLayout, QPushButton, QWidget

COLOR_PRESETS: List[Tuple[int, int, int]] = [
    (0, 0, 0), (80, 80, 80), (140, 140, 140), (200, 200, 200), (255, 255, 255),
    (139, 0, 0), (204, 0, 0), (230, 120, 0), (204, 160, 0),
    (0, 110, 0), (0, 130, 130), (0, 0, 170), (70, 130, 180), (90, 0, 150),
]

_HIGHLIGHT = "#3b6ea5"


class ColorSwatchBar(QWidget):
    """Сетка цветовых swatches; выбор — сигнал `color_chosen((r, g, b))`.

    Выбранный swatch подсвечен рамкой. `set_color` задаёт выбор БЕЗ эмита
    (начальное значение / восстановление состояния) — чтобы программная
    установка не плодила изменений.
    """

    color_chosen = Signal(tuple)

    _COLS = 7
    _SWATCH = 26

    def __init__(self, current: Tuple[int, int, int] = (0, 0, 0),
                 parent=None) -> None:
        super().__init__(parent)
        self._current = tuple(current)
        self._buttons = {}
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        for i, c in enumerate(COLOR_PRESETS):
            btn = QPushButton(self)
            btn.setFixedSize(self._SWATCH, self._SWATCH)
            btn.setIcon(QIcon(self._pixmap(c)))
            btn.setIconSize(QSize(self._SWATCH - 8, self._SWATCH - 8))
            btn.setFlat(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip("rgb({}, {}, {})".format(*c))
            btn.clicked.connect(lambda _=False, col=c: self._pick(col))
            grid.addWidget(btn, i // self._COLS, i % self._COLS)
            self._buttons[tuple(c)] = btn
        self._highlight()

    @staticmethod
    def _pixmap(c: Tuple[int, int, int]) -> QPixmap:
        s = ColorSwatchBar._SWATCH - 8
        pm = QPixmap(s, s)
        pm.fill(QColor(*c))
        p = QPainter(pm)
        p.setPen(QColor(120, 120, 120))
        p.drawRect(0, 0, s - 1, s - 1)
        p.end()
        return pm

    def _pick(self, c: Tuple[int, int, int]) -> None:
        self._current = tuple(c)
        self._highlight()
        self.color_chosen.emit(self._current)

    def set_color(self, c: Tuple[int, int, int]) -> None:
        self._current = tuple(c)
        self._highlight()

    def color(self) -> Tuple[int, int, int]:
        return self._current

    def _highlight(self) -> None:
        for c, btn in self._buttons.items():
            btn.setStyleSheet(
                "border: 2px solid %s; border-radius: 3px;" % _HIGHLIGHT
                if c == self._current else "border: 1px solid transparent;")