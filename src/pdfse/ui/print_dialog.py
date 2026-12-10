"""Модальное окно печати: параметры выбранного принтера (бумага/двусторонняя/…).

Принтер выбирает вызывающий (комбо на странице редактирования) и передаётся в
конструктор — окно показывает только его опции. Опции — динамически из PPD
очереди (чтение файла / HTTP CUPS, см. core.printing): показывается то, что
реально поддерживает устройство (у простых принтеров нет двусторонней печати —
её просто нет в списке). Копии и диапазон
страниц — стандартные опции `lp`, работают всегда. Опции приходят в worker-потоке;
построение PDF и отправка на печать — вызывающий (main_window) после accept.
Ошибки — подсказкой внутри окна (модальный цикл: вложенные диалоги не поднимаются
надёжно).
"""

from typing import Dict, List, Optional

from PySide6.QtCore import QThreadPool, Qt
from PySide6.QtWidgets import (QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                                QPushButton, QSpinBox, QVBoxLayout)

from ..core import printing as core_print
from ..i18n import tr
from . import common
from .main_window import _DownCombo
from .workers import OperationWorker

_KEY_OPT_CONCEPTS = {
    "print.opt.media": ("PageSize", "media", "Media Size", "PaperSize", "Paper Size"),
    "print.opt.sides": ("sides", "Two-Sided", "Duplex", "Sides", "Duplexing"),
    "print.opt.orientation": ("orientation-requested", "Orientation", "Page Orientation"),
    "print.opt.source": ("InputSlot", "media-source", "Media Source", "PaperSource",
                          "Paper Source"),
    "print.opt.quality": ("Resolution", "HWResolution", "print-quality", "Print Quality",
                          "Quality", "HPPJLPrintQuality"),
    "print.opt.color": ("ColorModel", "print-color-mode", "ColorMode", "Color Mode",
                        "ColorSpace", "Color Space", "HPJLColorAsGray",
                        "Print in Grayscale"),
}

_CONCEPT_BY_TOKEN = {}
for _key, _tokens in _KEY_OPT_CONCEPTS.items():
    for _token in _tokens:
        _CONCEPT_BY_TOKEN[_token.lower()] = _key


def _match_concept(name: str, label: str):
    """Ключ перевода для ключевой опции (по PPD-имени или подписи) либо None —
    опция неключевая и в диалоге не показывается."""
    return _CONCEPT_BY_TOKEN.get(name.lower()) or _CONCEPT_BY_TOKEN.get(label.lower())


_SIDES_VALUE_KEYS = {
    "one-sided": "print.sides.one",
    "none": "print.sides.one",
    "two-sided-long-edge": "print.sides.long",
    "duplexnotumble": "print.sides.long",
    "two-sided-short-edge": "print.sides.short",
    "duplextumble": "print.sides.short",
}

_COLOR_VALUE_KEYS = {
    "color": "print.color.color",
    "none": "print.color.color",
    "grayscale": "print.color.gray",
    "monochrome": "print.color.gray",
    "mono": "print.color.gray",
    "blackinkonly": "print.color.gray",
    "highquality": "print.color.gray_hq",
}

_QUALITY_VALUE_KEYS = {
    "normal": "print.quality.normal",
    "finelines": "print.quality.finelines",
    "quickview": "print.quality.quickview",
}


class PrintDialog(common._RaiseOnShow, QDialog):
    """Параметры печати выбранного принтера; options() — после accept."""

    def __init__(self, parent, printer: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("print.dialog.title"))
        self._printer = printer
        self._opts_worker: Optional[OperationWorker] = None
        self._opts_gen = 0
        self._opt_combos: List[_DownCombo] = []

        lay = QVBoxLayout(self)

        row_dev = QHBoxLayout()
        row_dev.addWidget(QLabel(tr("print.printer")))
        printer_label = QLabel(printer)
        printer_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row_dev.addWidget(printer_label, 1)
        lay.addLayout(row_dev)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel(tr("print.copies")))
        self._copies_spin = QSpinBox()
        self._copies_spin.setRange(1, 999)
        self._copies_spin.setValue(1)
        row2.addWidget(self._copies_spin)
        row2.addSpacing(24)
        row2.addWidget(QLabel(tr("print.pages")))
        self._pages_edit = QLineEdit()
        self._pages_edit.setPlaceholderText("all / 1-3,5")
        row2.addWidget(self._pages_edit, 1)
        lay.addLayout(row2)

        self._opts_grid = QGridLayout()
        lay.addLayout(self._opts_grid)

        self._hint = QLabel("")
        self._hint.setStyleSheet("color: %s;" % common.hint_color())
        lay.addWidget(self._hint)
        lay.addStretch(1)

        btns = QHBoxLayout()
        cancel_btn = QPushButton(tr("print.cancel"))
        cancel_btn.clicked.connect(self.reject)
        self._print_btn = QPushButton(tr("print.dialog.print"))
        self._print_btn.clicked.connect(self.accept)
        btns.addWidget(cancel_btn)
        btns.addStretch(1)
        btns.addWidget(self._print_btn)
        lay.addLayout(btns)

        self.finished.connect(self._cancel_workers)
        self._load_options()

    def _show_options_loading(self) -> None:
        while self._opts_grid.count():
            item = self._opts_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._opt_combos = []
        self._hint.setText(tr("print.loading_options"))


    def _load_options(self) -> None:
        """Опции принтера (PPD очереди, см. core.printing) — в worker-потоке."""
        printer = self._printer
        if not printer:
            return
        if self._opts_worker is not None:
            return
        self._show_options_loading()
        self._opts_gen += 1
        gen = self._opts_gen
        worker = OperationWorker(
            core_print.printer_options, (printer,), None, name="опции принтера")
        worker.signals.finished_ok.connect(
            lambda res, g=gen, p=printer: self._on_options_loaded(g, p, res))
        worker.signals.failed.connect(
            lambda *a, g=gen, p=printer: self._on_options_loaded(g, p, []))
        self._opts_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_options_loaded(self, gen: int, printer: str, opts: List[Dict[str, object]]) -> None:
        if gen != self._opts_gen or printer != self._printer:
            return
        self._opts_worker = None
        self._rebuild_options(opts)

    def _rebuild_options(self, opts: List[Dict[str, object]]) -> None:
        while self._opts_grid.count():
            item = self._opts_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._opt_combos = []
        if not opts:
            self._hint.setText(tr("print.options_unavailable"))
            return
        self._hint.setText("")
        row = 0
        for opt in opts:
            name = str(opt["name"])
            concept = _match_concept(name, str(opt["label"]))
            if concept is None:
                continue
            combo = _DownCombo()
            combo.setProperty("opt_name", name)
            combo.setProperty("opt_default", opt["default"])
            value_map = {"print.opt.sides": _SIDES_VALUE_KEYS,
                         "print.opt.color": _COLOR_VALUE_KEYS,
                         "print.opt.quality": _QUALITY_VALUE_KEYS}.get(concept)
            for value in opt["values"]:
                key = str(value).lower()
                shown = tr(value_map[key]) if (value_map and key in value_map) else value
                combo.addItem(shown, value)
            idx = combo.findData(opt["default"])
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._opts_grid.addWidget(QLabel(tr(concept)), row, 0)
            self._opts_grid.addWidget(combo, row, 1)
            self._opt_combos.append(combo)
            row += 1


    def options(self) -> Dict[str, object]:
        """Собранные параметры (после accept). В options() — только изменённые опции."""
        changed: Dict[str, str] = {}
        for combo in self._opt_combos:
            name = combo.property("opt_name")
            default = combo.property("opt_default")
            value = combo.currentData() or ""
            if value and value != default:
                changed[name] = value
        return {
            "printer": self._printer,
            "options": changed,
            "copies": self._copies_spin.value(),
            "page_ranges": self._pages_edit.text().strip(),
        }

    def _cancel_workers(self, *_args) -> None:
        if self._opts_worker is not None:
            self._opts_worker.cancel()


__all__ = ["PrintDialog"]
