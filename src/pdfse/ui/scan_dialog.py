"""Модальное окно сканирования: выбор устройства SANE + параметры (dpi/режим/источник).

Отсканированные страницы сразу передаются вызывающему (on_pages), окно остаётся
открытым — можно сканировать страницы подряд. Источник «Автоподатчик» доступен,
только если устройство поддерживает --batch: один процесс сканирует всю пачку
(scanimage --batch) и возвращает все страницы разом. Список устройств и опции
приходят в worker-потоках (scanimage -L с WSD занимает ~6 с); само сканирование —
тоже в worker'е. Ошибки показываются подсказкой внутри окна (модальный цикл:
вложенные диалоги не поднимаются надёжно).
"""

import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import QTimer, QThreadPool
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout)

from ..core import scan as core_scan
from ..i18n import tr
from . import common
from .main_window import _DownCombo, _SCAN_DEFAULT_DPI
from .workers import OperationWorker


class ScannerDialog(common._RaiseOnShow, QDialog):
    """Выбор сканера и параметры; on_pages(paths) — на каждую партию страниц."""

    def __init__(self, parent, on_pages: Callable[[List[str]], None]) -> None:
        super().__init__(parent)
        self._on_pages = on_pages
        self.setWindowTitle(tr("scan.dialog.title"))
        self._dev_worker: Optional[OperationWorker] = None
        self._dev_gen = 0
        self._opts_worker: Optional[OperationWorker] = None
        self._opts_gen = 0
        self._scan_worker: Optional[OperationWorker] = None
        self._batch_dir: Optional[Path] = None
        self._batch_timer = QTimer(self)
        self._batch_timer.setInterval(500)
        self._batch_timer.timeout.connect(self._on_batch_tick)

        lay = QVBoxLayout(self)
        row_dev = QHBoxLayout()
        row_dev.addWidget(QLabel(tr("scan.device")))
        self._device_combo = _DownCombo()
        self._device_combo.currentIndexChanged.connect(self._on_device_changed)
        self._refresh_btn = QPushButton(tr("scan.refresh"))
        self._refresh_btn.clicked.connect(self._load_devices)
        row_dev.addWidget(self._device_combo, 1)
        row_dev.addWidget(self._refresh_btn)
        lay.addLayout(row_dev)

        row_opt = QHBoxLayout()
        row_opt.addWidget(QLabel(tr("scan.dpi")))
        self._dpi_combo = _DownCombo()
        for dpi in _SCAN_DEFAULT_DPI:
            self._dpi_combo.addItem(str(dpi))
        self._dpi_combo.setCurrentText("300")
        row_opt.addWidget(self._dpi_combo)
        row_opt.addSpacing(24)
        row_opt.addWidget(QLabel(tr("scan.mode")))
        self._mode_combo = _DownCombo()
        for key in ("color", "gray", "lineart"):
            self._mode_combo.addItem(tr("scan.mode_{}".format(key)), key)
        row_opt.addWidget(self._mode_combo)
        row_opt.addSpacing(24)
        row_opt.addWidget(QLabel(tr("scan.source")))
        self._source_combo = _DownCombo()
        self._source_combo.addItem(tr("scan.source_flatbed"), "flatbed")
        row_opt.addWidget(self._source_combo)
        row_opt.addStretch(1)
        lay.addLayout(row_opt)

        self._hint = QLabel("")
        self._hint.setStyleSheet("color: %s;" % common.hint_color())
        lay.addWidget(self._hint)
        self._status = QLabel("")
        lay.addWidget(self._status)
        lay.addStretch(1)

        close_row = QHBoxLayout()
        self._close_btn = QPushButton(tr("scan.dialog.close"))
        self._close_btn.clicked.connect(self.accept)
        self._scan_btn = QPushButton(tr("scan.button"))
        self._scan_btn.clicked.connect(self._on_scan_clicked)
        close_row.addWidget(self._close_btn)
        close_row.addStretch(1)
        close_row.addWidget(self._scan_btn)
        lay.addLayout(close_row)

        self.finished.connect(self._cancel_workers)
        self._load_devices()


    def _load_devices(self) -> None:
        """Список сканеров SANE (scanimage -L) — в worker-потоке."""
        if self._dev_worker is not None:
            return
        self._hint.setText(tr("scan.loading_devices"))
        self._dev_gen += 1
        gen = self._dev_gen
        worker = OperationWorker(
            core_scan.list_scanner_devices, (), None, name="список сканеров")
        worker.signals.finished_ok.connect(
            lambda res, g=gen: self._on_devices_listed(g, res))
        worker.signals.failed.connect(lambda *a, g=gen: self._on_devices_listed(g, []))
        self._dev_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_devices_listed(self, gen: int, devices: List[str]) -> None:
        if gen != self._dev_gen:
            return
        self._dev_worker = None
        current = self._device_combo.currentText()
        self._device_combo.clear()
        for d in devices:
            self._device_combo.addItem(d, d)
        if not devices:
            self._hint.setText(tr("scan.no_devices"))
            self._scan_btn.setEnabled(False)
        else:
            self._hint.setText("")
            self._scan_btn.setEnabled(True)
            idx = self._device_combo.findData(current)
            if idx >= 0:
                self._device_combo.setCurrentIndex(idx)
        self._query_device_options()

    def _on_device_changed(self, _index: int) -> None:
        self._hint.setText("")
        self._query_device_options()

    def _query_device_options(self) -> None:
        """Возможности устройства (worker): dpi/mode-комбо подстраиваются под то,
        что поддерживает сканер (как штатные средства ОС)."""
        device = self._device_combo.currentData() or ""
        if not device:
            return
        if self._opts_worker is not None:
            return
        self._opts_gen += 1
        gen = self._opts_gen
        worker = OperationWorker(
            core_scan.device_options, (device,), None, name="опции сканера")
        worker.signals.finished_ok.connect(
            lambda res, g=gen, d=device: self._on_device_options(g, d, res))
        worker.signals.failed.connect(
            lambda *a, g=gen, d=device: self._on_device_options_failed(g, d))
        self._opts_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_device_options(self, gen: int, device: str, opts: Dict[str, List]) -> None:
        if gen != self._opts_gen or device != (self._device_combo.currentData() or ""):
            return
        self._opts_worker = None
        resolutions = opts.get("resolutions") or []
        modes = opts.get("modes") or []
        if resolutions:
            merged = sorted(set(_SCAN_DEFAULT_DPI) | set(resolutions))
            current = self._dpi_combo.currentText()
            self._dpi_combo.blockSignals(True)
            self._dpi_combo.clear()
            for r in merged:
                self._dpi_combo.addItem(str(r))
            idx = self._dpi_combo.findText(current)
            self._dpi_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._dpi_combo.blockSignals(False)
        if modes:
            current_key = self._mode_combo.currentData() or "color"
            self._mode_combo.blockSignals(True)
            self._mode_combo.clear()
            for m in modes:
                self._mode_combo.addItem(tr("scan.mode_{}".format(m)), m)
            idx = self._mode_combo.findData(current_key)
            self._mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._mode_combo.blockSignals(False)
        if opts.get("batch"):
            if self._source_combo.findData("adf") < 0:
                self._source_combo.addItem(tr("scan.source_adf"), "adf")
        elif self._source_combo.findData("adf") >= 0:
            self._source_combo.removeItem(self._source_combo.findData("adf"))

    def _on_device_options_failed(self, gen: int, device: str) -> None:
        """Опции не определены — значения по умолчанию (все режимы/dpi)."""
        if gen != self._opts_gen or device != (self._device_combo.currentData() or ""):
            return
        self._opts_worker = None


    def _on_scan_clicked(self) -> None:
        if self._scan_worker is not None:
            return
        device = self._device_combo.currentData() or ""
        dpi = int(self._dpi_combo.currentText())
        mode = self._mode_combo.currentData() or "color"
        source = self._source_combo.currentData() or "flatbed"
        if source == "adf":
            out_dir = common.conv_dir() / "batch-{}".format(int(time.time() * 1000))

            def _job(out_dir=str(out_dir), device=device, dpi=dpi, mode=mode):
                return [str(p) for p in core_scan.scan_batch(
                    device, out_dir, dpi=dpi, mode=mode)]

            self._batch_dir = out_dir
        else:
            out = common.conv_dir() / "scan-{}.png".format(int(time.time() * 1000))

            def _job(out=str(out), device=device, dpi=dpi, mode=mode):
                return [str(core_scan.scan_page(device, out, dpi=dpi, mode=mode))]

            self._batch_dir = None

        self._scan_btn.setEnabled(False)
        self._status.setText(
            tr("scan.batch_running").format(n=0) if source == "adf" else tr("op.running"))
        worker = OperationWorker(_job, (), None, name=tr("tiles.scan.title"))
        worker.signals.finished_ok.connect(lambda result: self._on_scanned(list(result)))
        worker.signals.failed.connect(lambda msg, _f: self._on_scan_failed(msg))
        self._scan_worker = worker
        QThreadPool.globalInstance().start(worker)
        if source == "adf":
            self._batch_timer.start()

    def _on_batch_tick(self) -> None:
        """Страницы уже отсканированы из пачки — файлы появляются в каталоге."""
        if self._batch_dir is None:
            return
        n = len([p for p in self._batch_dir.iterdir() if p.is_file()])
        self._status.setText(tr("scan.batch_running").format(n=n))

    def _on_scanned(self, paths: List[str]) -> None:
        """Страница(ы) готовы: вызывающему + статус; окно остаётся для следующих."""
        self._batch_timer.stop()
        self._batch_dir = None
        self._scan_worker = None
        self._scan_btn.setEnabled(True)
        self._hint.setText("")
        if len(paths) == 1:
            self._status.setText(tr("op.done").format(result=Path(paths[0]).name))
        else:
            self._status.setText(tr("scan.batch_done").format(n=len(paths)))
        self._on_pages(paths)

    def _on_scan_failed(self, message: str) -> None:
        """Ошибка сканирования — подсказкой в окне (без вложенного диалога)."""
        self._batch_timer.stop()
        self._batch_dir = None
        self._scan_worker = None
        self._scan_btn.setEnabled(True)
        self._status.setText("")
        self._hint.setText(message)

    def _cancel_workers(self, *_args) -> None:
        self._batch_timer.stop()
        for w in (self._dev_worker, self._opts_worker, self._scan_worker):
            if w is not None:
                w.cancel()


__all__ = ["ScannerDialog"]
