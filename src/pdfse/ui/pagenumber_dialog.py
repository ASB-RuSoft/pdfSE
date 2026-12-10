"""Диалог нумерации страниц: формат (пресеты + свой шаблон), положение,
начальный номер, кегль, цвет, отступ от края.

Результат — result_state(): dict ключей core.overlay.add_page_numbers при
«Наложить», None при отмене. Формат — шаблон с токенами {page}/{total};
валидация непустого формата на кнопке «Наложить» (окно не закрывается).

Кириллица в формате требует TTF — шрифт подбирает common.font_for_text.
"""

from typing import Dict, Optional, Tuple

from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel,
                                QLineEdit, QPushButton, QSpinBox, QVBoxLayout)

from ..i18n import tr
from .color_swatch import ColorSwatchBar
from .common import font_for_text, show_error

_FORMAT_PRESETS = [
    ("pagenumber.fmt.page", "{page}"),
    ("pagenumber.fmt.page_total", "{page} / {total}"),
    ("pagenumber.fmt.str_page_of", "Стр. {page} из {total}"),
    ("pagenumber.fmt.dashes", "-{page}-"),
]

_POSITIONS = [
    ("pagenumber.pos.bottom-left", "bottom-left"),
    ("pagenumber.pos.bottom-center", "bottom-center"),
    ("pagenumber.pos.bottom-right", "bottom-right"),
    ("pagenumber.pos.top-left", "top-left"),
    ("pagenumber.pos.top-center", "top-center"),
    ("pagenumber.pos.top-right", "top-right"),
]


class PageNumberDialog(QDialog):
    """Параметры нумерации; result_state() — после accept()."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("pagenumber.dialog.title"))
        self.setMinimumWidth(420)
        self._color: Tuple[int, int, int] = (0, 0, 0)

        root = QVBoxLayout(self)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel(tr("pagenumber.format")))
        self._fmt_combo = QComboBox()
        for key, value in _FORMAT_PRESETS:
            self._fmt_combo.addItem(tr(key), value)
        self._fmt_combo.addItem(tr("pagenumber.fmt.custom"), None)
        fmt_row.addWidget(self._fmt_combo)
        self._fmt_edit = QLineEdit(_FORMAT_PRESETS[0][1])
        fmt_row.addWidget(self._fmt_edit, 1)
        root.addLayout(fmt_row)

        hint = QLabel(tr("pagenumber.tokens_hint"))
        hint.setWordWrap(True)
        root.addWidget(hint)

        pos_start_row = QHBoxLayout()
        pos_start_row.addWidget(QLabel(tr("pagenumber.position")))
        self._pos_combo = QComboBox()
        for key, value in _POSITIONS:
            self._pos_combo.addItem(tr(key), value)
        self._pos_combo.setCurrentIndex(1)
        pos_start_row.addWidget(self._pos_combo)
        pos_start_row.addSpacing(16)
        pos_start_row.addWidget(QLabel(tr("pagenumber.start")))
        self._start_spin = QSpinBox()
        self._start_spin.setRange(0, 9999)
        self._start_spin.setValue(1)
        pos_start_row.addWidget(self._start_spin)
        pos_start_row.addStretch(1)
        root.addLayout(pos_start_row)

        style_row = QHBoxLayout()
        style_row.addWidget(QLabel(tr("pagenumber.font_size")))
        self._size_spin = QSpinBox()
        self._size_spin.setRange(6, 72)
        self._size_spin.setValue(11)
        self._size_spin.setSuffix(" pt")
        style_row.addWidget(self._size_spin)
        style_row.addSpacing(16)
        style_row.addWidget(QLabel(tr("pagenumber.margin")))
        self._margin_spin = QSpinBox()
        self._margin_spin.setRange(0, 200)
        self._margin_spin.setValue(36)
        self._margin_spin.setSuffix(" pt")
        style_row.addWidget(self._margin_spin)
        style_row.addStretch(1)
        root.addLayout(style_row)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel(tr("pagenumber.color")))
        self._color_bar = ColorSwatchBar(self._color)
        self._color_bar.color_chosen.connect(self._on_color_chosen)
        color_row.addWidget(self._color_bar)
        color_row.addStretch(1)
        root.addLayout(color_row)

        root.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton(tr("op.cancel"))
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)
        apply_btn = QPushButton(tr("pagenumber.apply"))
        apply_btn.clicked.connect(self._on_apply)
        btns.addWidget(apply_btn)
        root.addLayout(btns)

        self._fmt_combo.currentIndexChanged.connect(self._on_preset_changed)


    def _on_preset_changed(self, _index: int) -> None:
        """Выбор пресета — подставить его шаблон в поле; «custom» — оставить
        то, что ввёл пользователь (поле становится главным)."""
        value = self._fmt_combo.currentData()
        if value is not None:
            self._fmt_edit.setText(value)
        else:
            self._fmt_edit.setFocus()

    def _on_color_chosen(self, c) -> None:
        """Выбран swatch во встроенной панели — записать в состояние."""
        self._color = tuple(c)

    def _on_apply(self) -> None:
        fmt = self._fmt_edit.text().strip()
        if not fmt:
            show_error(self, tr("pagenumber.err.empty_format"))
            return
        self.accept()


    def result_state(self) -> Optional[Dict[str, object]]:
        """dict ключей core.overlay.add_page_numbers; None при отмене."""
        if self.result() != QDialog.Accepted:
            return None
        fmt = self._fmt_edit.text().strip()
        return {
            "format": fmt,
            "position": self._pos_combo.currentData(),
            "start": self._start_spin.value(),
            "font_size": float(self._size_spin.value()),
            "color": self._color,
            "margin": float(self._margin_spin.value()),
            "font": font_for_text(fmt),
        }


__all__ = ["PageNumberDialog"]
