"""Диалог водяного знака: текст и/или изображение, прозрачность, цвет, кегль,
наклон, положение (центр/повторка), масштаб изображения.

Результат — result_state(): dict ключей core.overlay.add_watermark при «Наложить»,
None при отмене. Валидация (нужен хотя бы текст или изображение) — на кнопке
«Наложить»: при пустом знаке окно НЕ закрывается, показывается ошибка.

Кириллица в тексте требует TTF (в base-14 "helv" её нет) — шрифт подбирает
common.font_for_text по содержимому поля текста.
"""

from typing import Dict, Optional, Tuple

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout,
                                QLabel, QLineEdit, QPushButton, QSpinBox,
                                QSlider, QVBoxLayout)

from ..i18n import tr
from .color_swatch import ColorSwatchBar
from .common import RaisedFileDialog, font_for_text, show_error


class WatermarkDialog(QDialog):
    """Параметры водяного знака; result_state() — после accept()."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("watermark.dialog.title"))
        self.setMinimumWidth(420)
        self._color: Tuple[int, int, int] = (128, 128, 128)

        root = QVBoxLayout(self)

        root.addWidget(QLabel(tr("watermark.text")))
        self._text_edit = QLineEdit()
        root.addWidget(self._text_edit)

        img_row = QHBoxLayout()
        img_row.addWidget(QLabel(tr("watermark.image")))
        self._image_edit = QLineEdit()
        self._image_edit.setReadOnly(True)
        img_row.addWidget(self._image_edit, 1)
        browse_btn = QPushButton(tr("watermark.browse"))
        browse_btn.clicked.connect(self._on_browse)
        img_row.addWidget(browse_btn)
        root.addLayout(img_row)

        op_row = QHBoxLayout()
        op_row.addWidget(QLabel(tr("watermark.opacity")))
        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setValue(30)
        self._opacity_label = QLabel("30%")
        op_row.addWidget(self._opacity_slider, 1)
        op_row.addWidget(self._opacity_label)
        root.addLayout(op_row)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel(tr("watermark.color")))
        self._color_bar = ColorSwatchBar(self._color)
        self._color_bar.color_chosen.connect(self._on_color_chosen)
        color_row.addWidget(self._color_bar)
        color_row.addStretch(1)
        root.addLayout(color_row)

        size_row = QHBoxLayout()
        size_row.addWidget(QLabel(tr("watermark.font_size")))
        self._size_spin = QSpinBox()
        self._size_spin.setRange(8, 200)
        self._size_spin.setValue(48)
        self._size_spin.setSuffix(" pt")
        size_row.addWidget(self._size_spin)
        size_row.addStretch(1)
        root.addLayout(size_row)

        angle_pos_row = QHBoxLayout()
        angle_pos_row.addWidget(QLabel(tr("watermark.angle")))
        self._angle_spin = QSpinBox()
        self._angle_spin.setRange(-180, 180)
        self._angle_spin.setValue(45)
        self._angle_spin.setSuffix("\u00b0")
        angle_pos_row.addWidget(self._angle_spin)
        angle_pos_row.addSpacing(16)
        angle_pos_row.addWidget(QLabel(tr("watermark.position")))
        self._position_combo = QComboBox()
        self._position_combo.addItem(tr("watermark.position.center"), "center")
        self._position_combo.addItem(tr("watermark.position.tile"), "tile")
        angle_pos_row.addWidget(self._position_combo)
        angle_pos_row.addStretch(1)
        root.addLayout(angle_pos_row)

        scale_row = QHBoxLayout()
        scale_row.addWidget(QLabel(tr("watermark.image_scale")))
        self._scale_spin = QDoubleSpinBox()
        self._scale_spin.setRange(0.1, 2.0)
        self._scale_spin.setSingleStep(0.1)
        self._scale_spin.setDecimals(2)
        self._scale_spin.setValue(1.0)
        self._scale_spin.setEnabled(False)
        scale_row.addWidget(self._scale_spin)
        scale_row.addStretch(1)
        root.addLayout(scale_row)

        root.addStretch(1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton(tr("op.cancel"))
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)
        apply_btn = QPushButton(tr("watermark.apply"))
        apply_btn.clicked.connect(self._on_apply)
        btns.addWidget(apply_btn)
        root.addLayout(btns)

        self._opacity_slider.valueChanged.connect(self._sync_opacity_label)
        self._image_edit.textChanged.connect(
            lambda t: self._scale_spin.setEnabled(bool(t)))


    def _on_browse(self) -> None:
        dlg = RaisedFileDialog(self, tr("watermark.image_dialog"), "",
                               tr("watermark.image_filter"))
        if not dlg.exec():
            return
        files = dlg.selectedFiles()
        if files:
            self._image_edit.setText(files[0])

    def _on_color_chosen(self, c) -> None:
        """Выбран swatch во встроенной панели — записать в состояние."""
        self._color = tuple(c)

    def _sync_opacity_label(self, value: int) -> None:
        self._opacity_label.setText("{}%".format(value))

    def _on_apply(self) -> None:
        text = self._text_edit.text().strip()
        image = self._image_edit.text().strip()
        if not text and not image:
            show_error(self, tr("watermark.err.empty"))
            return
        self.accept()


    def result_state(self) -> Optional[Dict[str, object]]:
        """dict ключей core.overlay.add_watermark; None при отмене."""
        if self.result() != QDialog.Accepted:
            return None
        text = self._text_edit.text().strip()
        image = self._image_edit.text().strip()
        state: Dict[str, object] = {
            "text": text or None,
            "image": image or None,
            "opacity": self._opacity_slider.value() / 100.0,
            "color": self._color,
            "font_size": float(self._size_spin.value()),
            "angle": float(self._angle_spin.value()),
            "position": self._position_combo.currentData(),
            "image_scale": self._scale_spin.value(),
            "font": font_for_text(text),
        }
        return state


__all__ = ["WatermarkDialog"]
