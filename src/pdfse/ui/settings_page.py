"""Страница «Настройки»: язык, тема, имя сохраняемого файла, каталог сохранения,
поведение кнопки «Печать», папка логов.

Не OperationPage — файлов/сохранения нет; только back_requested. Изменения
применяются мгновенно (set_setting/i18n.save_language), кнопки «Применить»
нет. Смена языка и полный сброс пересоздают MainWindow через
MainWindow.apply_language, смена темы — через MainWindow.apply_theme_and_recreate
(тот же механизм пересоздания с состоянием).
"""

import logging
import subprocess
from typing import Optional

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
                               QWidget)

from .. import data_dir, i18n
from ..core import config as core_config
from ..core import printing as core_print
from ..i18n import tr
from . import common

log = logging.getLogger(__name__)

_PREVIEW_EXT = "pdf"


class SettingsPage(QWidget):
    """Плитка «Настройки» → эта страница; сигнал back_requested как у страниц
    операций (MainWindow подключает show_start)."""

    back_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._suppress_lang = True
        root = QVBoxLayout(self)

        top = QHBoxLayout()
        back_btn = QPushButton(tr("op.back"))
        back_btn.clicked.connect(self.back_requested.emit)
        head = QLabel(tr("tiles.settings.title"))
        from PySide6.QtGui import QFont
        font = QFont(head.font())
        font.setPointSize(font.pointSize() + 6)
        head.setFont(font)
        top.addWidget(back_btn)
        top.addWidget(head, 1)
        root.addLayout(top)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self._lang_combo = QComboBox()
        self._lang_combo.addItem(i18n.tr("app.lang_ru"), "ru")
        self._lang_combo.addItem(i18n.tr("app.lang_en"), "en")
        idx = self._lang_combo.findData(i18n.LANG)
        self._lang_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._lang_combo.currentIndexChanged.connect(self._on_lang_changed)
        form.addRow(tr("settings.language"), self._lang_combo)

        self._theme_combo = QComboBox()
        self._theme_combo.addItem(tr("settings.theme_system"), "system")
        self._theme_combo.addItem(tr("settings.theme_light"), "light")
        self._theme_combo.addItem(tr("settings.theme_dark"), "dark")
        theme_mode = core_config.get_setting("theme", "system")
        idx = self._theme_combo.findData(
            theme_mode if theme_mode in ("system", "light", "dark") else "system")
        self._theme_combo.setCurrentIndex(idx if idx >= 0 else 0)

        self._remember_check = QCheckBox(tr("settings.remember_state"))
        self._remember_check.setChecked(
            bool(core_config.get_setting("remember_state", True)))

        theme_box = QVBoxLayout()
        theme_box.addWidget(self._theme_combo)
        theme_box.addWidget(self._remember_check)
        form.addRow(tr("settings.theme"), theme_box)

        self._naming_combo = QComboBox()
        self._naming_combo.addItem(tr("settings.naming_default"), "default")
        self._naming_combo.addItem(tr("settings.naming_mask"), "mask")
        mode = core_config.get_setting("save_naming", "default")
        idx = self._naming_combo.findData(mode if mode in ("default", "mask") else "default")
        self._naming_combo.setCurrentIndex(idx if idx >= 0 else 0)

        self._mask_edit = QLineEdit()
        self._mask_edit.setPlaceholderText("{name}_{date}")
        self._mask_edit.setText(str(core_config.get_setting("name_mask", "")))

        hint = QLabel(tr("settings.mask_hint"))
        hint.setWordWrap(True)
        self._preview_label = QLabel()
        self._preview_label.setWordWrap(True)

        naming_box = QVBoxLayout()
        naming_box.addWidget(self._naming_combo)
        naming_box.addWidget(self._mask_edit)
        naming_box.addWidget(hint)
        naming_box.addWidget(self._preview_label)
        form.addRow(tr("settings.naming"), naming_box)

        self._dir_edit = QLineEdit()
        self._dir_edit.setReadOnly(True)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self._dir_edit, 1)
        browse_btn = QPushButton(tr("settings.browse"))
        browse_btn.clicked.connect(self._choose_dir)
        reset_dir_btn = QPushButton(tr("settings.dir_reset"))
        reset_dir_btn.clicked.connect(self._reset_dir)
        dir_row.addWidget(browse_btn)
        dir_row.addWidget(reset_dir_btn)
        dir_box = QVBoxLayout()
        dir_box.addLayout(dir_row)
        form.addRow(tr("settings.out_dir"), dir_box)

        self._print_default_combo = QComboBox()
        self._print_default_combo.addItem(tr("settings.print_dialog"), "dialog")
        self._print_default_combo.addItem(tr("settings.print_direct"), "direct")
        pd_mode = core_config.get_setting("print_default", "dialog")
        idx = self._print_default_combo.findData(
            pd_mode if pd_mode in ("dialog", "direct") else "dialog")
        self._print_default_combo.setCurrentIndex(idx if idx >= 0 else 0)

        self._printer_combo = QComboBox()
        self._printer_combo.addItem(tr("settings.print_printer_current"), "")
        try:
            printers = core_print.list_printers()
        except Exception:
            log.warning("printers listing failed", exc_info=True)
            printers = []
        for p in printers:
            self._printer_combo.addItem(p, p)
        saved_printer = str(core_config.get_setting("print_printer", "") or "")
        idx = self._printer_combo.findData(saved_printer)
        self._printer_combo.setCurrentIndex(idx if idx >= 0 else 0)

        print_box = QVBoxLayout()
        print_box.addWidget(self._print_default_combo)
        print_row = QHBoxLayout()
        print_row.addWidget(QLabel(tr("settings.print_printer")))
        print_row.addWidget(self._printer_combo, 1)
        print_box.addLayout(print_row)
        form.addRow(tr("settings.print_btn"), print_box)

        root.addLayout(form)

        logs_btn = QPushButton(tr("settings.open_logs"))
        logs_btn.clicked.connect(self._open_logs_dir)
        row_logs = QHBoxLayout()
        row_logs.addWidget(logs_btn)
        row_logs.addStretch(1)
        root.addLayout(row_logs)

        reset_all_btn = QPushButton(tr("settings.reset_all"))
        reset_all_btn.clicked.connect(self._reset_all)
        row_reset = QHBoxLayout()
        row_reset.addWidget(reset_all_btn)
        row_reset.addStretch(1)
        root.addLayout(row_reset)

        applied = QLabel(tr("settings.applied"))
        applied.setStyleSheet("color: %s;" % common.muted_color())
        root.addWidget(applied)
        root.addStretch(1)

        self._sync_from_config()
        self._naming_combo.currentIndexChanged.connect(self._on_naming_changed)
        self._mask_edit.textChanged.connect(self._on_mask_changed)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        self._remember_check.toggled.connect(self._on_remember_toggled)
        self._print_default_combo.currentIndexChanged.connect(self._on_print_default_changed)
        self._printer_combo.currentIndexChanged.connect(self._on_printer_changed)
        QTimer.singleShot(0, self._enable_lang_switch)

    def _enable_lang_switch(self) -> None:
        self._suppress_lang = False


    def _on_lang_changed(self) -> None:
        if self._suppress_lang:
            return
        lang = str(self._lang_combo.currentData() or "ru")
        if lang == i18n.LANG:
            return
        win = self.window()
        apply = getattr(win, "apply_language", None)
        if callable(apply):
            apply(lang)


    def _on_theme_changed(self) -> None:
        mode = str(self._theme_combo.currentData() or "system")
        if mode == core_config.get_setting("theme", "system"):
            return
        core_config.set_setting("theme", mode)
        win = self.window()
        apply = getattr(win, "apply_theme_and_recreate", None)
        if callable(apply):
            apply(mode)


    def _on_remember_toggled(self, checked: bool) -> None:
        core_config.set_setting("remember_state", bool(checked))


    def _open_logs_dir(self) -> None:
        """Открыть каталог данных приложения (там же лог) в файловом менеджере.

        xdg-open поднимает сессионный ДМ; запуск detached (start_new_session),
        без wait — UI не блокируется. Ошибку запуска (нет xdg-open и пр.)
        глотаем через show_error: исключение из Popen здесь асинхронно и в
        стандартных условиях невозможно, но каталог мог и не существовать."""
        path = data_dir()
        try:
            subprocess.Popen(["xdg-open", path], start_new_session=True)
        except OSError as exc:
            common.show_error(self, tr("settings.logs_open_failed").format(error=exc))


    def _on_naming_changed(self) -> None:
        core_config.set_setting("save_naming", str(self._naming_combo.currentData()))
        self._sync_mask_enabled()
        self._refresh_preview()

    def _on_mask_changed(self, _text: str) -> None:
        core_config.set_setting("name_mask", self._mask_edit.text())
        self._refresh_preview()

    def _sync_mask_enabled(self) -> None:
        self._mask_edit.setEnabled(self._naming_combo.currentData() == "mask")

    def _refresh_preview(self) -> None:
        """Живой предпросмотр имени по текущей маске.

        out_dir — заведомо несуществующий каталог: проверка коллизий уходит в
        пустой каталог, имя всегда без "_N"-суффикса."""
        mask = self._mask_edit.text()
        name = core_config.render_name(mask, tr("settings.preview_file"), _PREVIEW_EXT,
                                       out_dir="/nonexistent/pdfse-preview")
        self._preview_label.setText(tr("settings.preview").format(name=name))


    def _choose_dir(self) -> None:
        d = common.pick_output_dir(self)
        if d:
            core_config.set_setting("default_dir", d)
            self._sync_dir()

    def _reset_dir(self) -> None:
        core_config.set_setting("default_dir", "")
        self._sync_dir()


    def _on_print_default_changed(self) -> None:
        core_config.set_setting("print_default",
                                str(self._print_default_combo.currentData()))

    def _on_printer_changed(self) -> None:
        core_config.set_setting("print_printer",
                                str(self._printer_combo.currentData() or ""))


    def _reset_all(self) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("settings.reset_all"))
        box.setText(tr("settings.reset_confirm"))
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        core_config.reset_config()
        win = self.window()
        apply = getattr(win, "apply_language", None)
        if callable(apply):
            apply("ru")


    def _sync_from_config(self) -> None:
        self._sync_mask_enabled()
        self._refresh_preview()
        self._sync_dir()

    def _sync_dir(self) -> None:
        d = str(core_config.get_setting("default_dir", "") or "")
        self._dir_edit.setText(d)
        self._dir_edit.setPlaceholderText(tr("settings.dir_empty"))


__all__ = ["SettingsPage"]
