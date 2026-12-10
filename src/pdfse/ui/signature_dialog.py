"""Диалог подписи: подписи страницы (удаление), сохранённые подписи + загрузка
изображения, цвет и прозрачность чернил.

Результат — result_state(): при «Подписать страницу» {"add": {image, color,
opacity}}; при ✕ у подписи страницы {"remove_id": id}; при «Убрать со
страницы» {"remove_all": True}; при отмене None.
"""

from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPolygon, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFrame, QGridLayout,
                                QHBoxLayout, QLabel, QPushButton, QSlider,
                                QToolButton, QVBoxLayout, QWidget)

from ..core import PdfStudioError
from ..core import signing
from ..i18n import tr
from .common import RaisedFileDialog, action_icon, show_error

INK_COLORS: List[Tuple[Optional[Tuple[int, int, int]], str]] = [
    (None, "sign.color.original"),
    ((0, 0, 0), "sign.color.black"),
    ((17, 42, 140), "sign.color.blue"),
    ((128, 0, 128), "sign.color.purple"),
    ((200, 16, 46), "sign.color.red"),
]

_THUMB_W = 96
_THUMB_H = 64
_GRID_COLS = 3


def _color_icon(rgb: Optional[Tuple[int, int, int]]) -> QIcon:
    """Иконка свотча: однотонный квадрат или диагональный сплит «как в скане»."""
    pm = QPixmap(20, 20)
    if rgb is None:
        pm.fill(QColor(245, 245, 245))
        painter = QPainter(pm)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(110, 110, 110))
        painter.drawPolygon(QPolygon([QPoint(0, 20), QPoint(20, 0), QPoint(20, 20)]))
        painter.end()
    else:
        pm.fill(QColor(*rgb))
    return QIcon(pm)


class _ThumbLabel(QLabel):
    """Миниатюра подписи: клик по ней — выбор (QLabel сам клики не эмитит)."""

    def __init__(self, parent: Optional[QFrame] = None) -> None:
        super().__init__(parent)
        self._clicked_slot = None

    def set_clicked_handler(self, handler) -> None:
        self._clicked_slot = handler

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._clicked_slot is not None:
            self._clicked_slot()
            event.accept()
        else:
            super().mousePressEvent(event)


class _SigThumb(QFrame):
    """Ячейка подписи: миниатюра + кнопка удаления (✕)."""

    def __init__(self, path: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._path = path
        lay = QVBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)
        self._label = _ThumbLabel()
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setFixedSize(_THUMB_W, _THUMB_H)
        pm = QPixmap(path)
        if not pm.isNull():
            self._label.setPixmap(pm.scaled(
                _THUMB_W - 8, _THUMB_H - 8,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
        else:
            self._label.setText(Path(path).name)
        lay.addWidget(self._label, 0, Qt.AlignmentFlag.AlignCenter)
        row = QHBoxLayout()
        self._remove_btn = QPushButton()
        icon = action_icon("close")
        if not icon.isNull():
            self._remove_btn.setIcon(icon)
            self._remove_btn.setIconSize(QSize(16, 16))
        else:
            self._remove_btn.setText("\u2715")
        self._remove_btn.setFixedSize(20, 20)
        row.addStretch(1)
        row.addWidget(self._remove_btn)
        row.addStretch(1)
        lay.addLayout(row)

    def set_clicked_handler(self, handler) -> None:
        self._label.set_clicked_handler(handler)

    def set_remove_handler(self, handler, tooltip_key: str) -> None:
        self._remove_btn.setToolTip(tr(tooltip_key))
        self._remove_btn.clicked.connect(handler)

    def set_selected(self, on: bool) -> None:
        self._label.setStyleSheet(
            "QLabel { border: 2px solid #2196F3; }" if on else "")


class SignatureDialog(QDialog):
    """Подписи страницы + выбор/загрузка подписи, цвет, прозрачность."""

    def __init__(self, parent, page_sigs: Optional[List[Dict[str, object]]] = None
                 ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("sign.dialog.title"))
        self.setMinimumWidth(430)
        self._paths: List[str] = [str(p) for p in signing.list_signatures()]
        self._selected: Optional[str] = None
        self._remove_requested = False
        self._remove_id: Optional[int] = None
        self._color: Optional[Tuple[int, int, int]] = None
        self._opacity = 100

        root = QVBoxLayout(self)
        page_sigs = page_sigs or []
        if page_sigs:
            root.addWidget(QLabel(tr("sign.on_page")))
            self._page_grid = QGridLayout()
            self._page_grid.setSpacing(6)
            root.addLayout(self._page_grid)
            for i, sig in enumerate(page_sigs):
                thumb = _SigThumb(str(sig["image"]), self)
                sid = int(sig["id"])
                def _make_remove(sid=sid):
                    return lambda: self._on_remove_page_sig(sid)

                thumb.set_remove_handler(_make_remove(), "sign.remove_one")
                self._page_grid.addWidget(thumb, i // _GRID_COLS, i % _GRID_COLS)
        else:
            self._page_grid = None

        root.addWidget(QLabel(tr("sign.saved")))
        self._grid = QGridLayout()
        self._grid.setSpacing(6)
        root.addLayout(self._grid)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel(tr("sign.color")))
        self._color_group = QButtonGroup(self)
        for i, (rgb, key) in enumerate(INK_COLORS):
            btn = QToolButton()
            btn.setIcon(_color_icon(rgb))
            btn.setIconSize(QPixmap(20, 20).size())
            btn.setCheckable(True)
            btn.setChecked(rgb == self._color)
            btn.setToolTip(tr(key))
            self._color_group.addButton(btn, i)
            color_row.addWidget(btn)
        color_row.addStretch(1)
        root.addLayout(color_row)

        opacity_row = QHBoxLayout()
        opacity_row.addWidget(QLabel(tr("sign.opacity")))
        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setRange(10, 100)
        self._opacity_slider.setValue(self._opacity)
        self._opacity_label = QLabel()
        opacity_row.addWidget(self._opacity_slider, 1)
        opacity_row.addWidget(self._opacity_label)
        root.addLayout(opacity_row)

        btns = QHBoxLayout()
        if page_sigs:
            self._remove_page_btn = QPushButton(tr("sign.remove"))
            self._remove_page_btn.clicked.connect(self._on_remove_clicked)
            btns.addWidget(self._remove_page_btn)
        btns.addStretch(1)
        cancel_btn = QPushButton(tr("op.cancel"))
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)
        self._apply_btn = QPushButton(tr("sign.apply"))
        self._apply_btn.setEnabled(self._selected is not None)
        self._apply_btn.clicked.connect(self._on_apply_clicked)
        btns.addWidget(self._apply_btn)
        root.addLayout(btns)

        self._rebuild_thumbs()
        self._sync_opacity_label()
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._color_group.idClicked.connect(self._on_color_changed)


    def _rebuild_thumbs(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
        cells = [self._make_load_button()] + [
            _SigThumb(path, self) for path in self._paths
        ]
        if not self._paths:
            empty = QLabel(tr("sign.empty"))
            cells.append(empty)
        for i, cell in enumerate(cells):
            self._grid.addWidget(cell, i // _GRID_COLS, i % _GRID_COLS)
        for path, thumb in zip(self._paths, cells[1:]):
            if not isinstance(thumb, _SigThumb):
                continue
            def _make_select(p=path):
                return lambda: self._select(p)

            thumb.set_clicked_handler(_make_select())
            thumb.set_remove_handler(
                (lambda: self._on_delete_requested(path)), "sign.delete")
            thumb.set_selected(path == self._selected)

    def _make_load_button(self) -> QPushButton:
        btn = QPushButton(tr("sign.load"))
        btn.clicked.connect(self._on_load_clicked)
        return btn

    def _select(self, path: str) -> None:
        self._selected = path
        self._refresh_selection_marks()
        self._apply_btn.setEnabled(True)

    def _refresh_selection_marks(self) -> None:
        idx = 0
        for row in range(self._grid.rowCount()):
            for col in range(_GRID_COLS):
                item = self._grid.itemAtPosition(row, col)
                if item is None or not isinstance(item.widget(), _SigThumb):
                    continue
                thumb = item.widget()
                path = self._paths[idx]
                idx += 1
                thumb.set_selected(path == self._selected)


    def _on_load_clicked(self) -> None:
        dlg = RaisedFileDialog(self, tr("dialog.open"), "", tr("sign.load_filter"))
        if not dlg.exec():
            return
        files = dlg.selectedFiles()
        if files:
            self._load_file(files[0])

    def _load_file(self, file_path: str) -> None:
        """Загрузка подписи из файла (повторное сохранение того же содержимого
        не создаёт копию — выбирает уже сохранённую)."""
        try:
            existing = signing.find_signature_by_hash(signing.signature_hash(file_path))
        except OSError as exc:
            show_error(self, tr("sign.read_error").format(exc=exc), file_path)
            return
        if existing is not None:
            self._selected = str(existing)
            self._rebuild_thumbs()
            self._apply_btn.setEnabled(True)
            return
        try:
            saved = signing.save_signature(file_path)
        except PdfStudioError as exc:
            show_error(self, exc.message, exc.file)
            return
        self._paths.insert(0, str(saved))
        self._selected = str(saved)
        self._rebuild_thumbs()
        self._apply_btn.setEnabled(True)

    def _on_delete_requested(self, path: str) -> None:
        try:
            signing.delete_signature(path)
        except PdfStudioError as exc:
            show_error(self, exc.message, exc.file)
            return
        if path in self._paths:
            self._paths.remove(path)
        if self._selected == path:
            self._selected = None
        self._rebuild_thumbs()
        self._apply_btn.setEnabled(self._selected is not None)

    def _on_remove_page_sig(self, sig_id: int) -> None:
        """✕ у подписи страницы — убрать именно её (не из хранилища)."""
        self._remove_id = sig_id
        self.accept()

    def _on_opacity_changed(self, value: int) -> None:
        self._opacity = value
        self._sync_opacity_label()

    def _sync_opacity_label(self) -> None:
        self._opacity_label.setText("{}".format(self._opacity))

    def _on_color_changed(self, id: int) -> None:
        self._color = INK_COLORS[id][0]

    def _on_remove_clicked(self) -> None:
        self._remove_requested = True
        self.accept()

    def _on_apply_clicked(self) -> None:
        if self._selected is not None:
            self.accept()


    def result_state(self) -> Optional[Dict[str, object]]:
        """{"add": {...}} | {"remove_id": id} | {"remove_all": True} | None."""
        if self._remove_requested:
            return {"remove_all": True}
        if self._remove_id is not None:
            return {"remove_id": self._remove_id}
        if self._selected is None:
            return None
        return {
            "add": {
                "image": Path(self._selected),
                "color": self._color,
                "opacity": self._opacity / 100.0,
            }
        }
