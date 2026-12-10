"""Главное окно: стартовый экран с плитками операций + страницы операций.

Плитки (6 шт.): Редактирование PDF файлов | PDF→Изображения | Сжать |
Пароль | Распознавание текста (Tesseract) | Импорт из сканера или камеры
(SANE/V4L2). «Редактирование PDF файлов» — универсальный вход
(PDF+документы+изображения, галочка A4, «Добавить папку»); файлы из «Открыть с
помощью»/CLI и дроп со стартового экрана открывают его».
Все операции выполняются в worker-потоках (ui.workers), UI не подвешивается.
"""

import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image
from PySide6.QtCore import QPoint, QEvent, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QImage, QKeySequence,
                           QMouseEvent, QPalette, QPainter, QPen, QPixmap, QShortcut, QTransform)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
                                 QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
                                 QLineEdit, QListView, QListWidget, QListWidgetItem, QMainWindow,
                                 QProgressBar, QProxyStyle, QPushButton, QRadioButton,
                                 QSizePolicy,
                                 QSpinBox, QSplitter, QStackedWidget, QStyle, QStyledItemDelegate,
                                 QVBoxLayout, QWidget)

from .. import __version__, i18n
from ..core import PdfStudioError
from ..core import config as core_config
from ..core import compress as core_compress
from ..core import doc_convert, filetype, heif, image_ops, ocr as core_ocr, overlay, pdf_ops, render
from ..core import printing as core_print
from ..core import scan as core_scan
from ..core import signing
from ..i18n import plural, tr
from . import common
from .common import is_dark_palette as _is_dark_palette
from .preview_widget import (FilterPanel, PageViewer, PreviewWidget, image_to_pixmap,
                              image_to_rgba_pixmap, pixmap_to_image)
from .settings_page import SettingsPage
from .signature_dialog import SignatureDialog
from .pagenumber_dialog import PageNumberDialog
from .watermark_dialog import WatermarkDialog
from .theme import apply_theme
from .workers import OperationWorker

log = logging.getLogger(__name__)

THUMB_DPI = 50
THUMB_PX = 70

REPO_URL = "https://github.com/ASB-RuSoft/pdfSE"

def _move_result(src: Path, out: str) -> None:
    """Финальный перенос результата в пользовательский путь.

    Каталог промежуточных файлов (/tmp) может быть другим файловым устройством,
    чем каталог назначения (например, tmpfs): os.replace тогда даёт EXDEV —
    shutil.move копирует и удаляет исходник (как в core.doc_convert)."""
    try:
        shutil.move(str(src), out)
    except OSError as exc:
        raise PdfStudioError(
            "Не удалось сохранить файл: {}".format(exc), file=str(out)) from exc


def _swap_intermediate(prev: Path, out: str, new: Path) -> None:
    """Вытеснить промежуточный файл пайплайна новым этапом.

    prev уже лежит в пользовательском out (к нему не было следующего этапа) —
    переносим новый результат в out и удаляем prev; иначе prev — временный файл
    в conv, просто удаляем его (new станет следующим current)."""
    if prev == Path(out):
        _move_result(new, out)
        prev.unlink()


class _DownCombo(QComboBox):
    """QComboBox, чей попоп открывается ВНИЗ.

    Qt 6.10 на этом хосте открывает попоп комбо ВВЕРХ — позиционирует его так,
    что текущий элемент совпадает с полем комбо (воспроизведено: dpi-комбо сканера,
    6 элементов, при свободном месте ниже). Непринуждённо: если Qt сам
    открыл вниз — не трогаем; если вверх и попоп помещается на экране ниже —
    переносим view под комбо. Если ниже реально нет места (низ экрана) —
    оставляем как есть, чтобы список не ушёл за край.
    """

    def showPopup(self) -> None:
        super().showPopup()
        popup = self.view().window()
        below = self.mapToGlobal(QPoint(0, self.height()))
        if popup.pos() == below:
            return
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            if below.y() + popup.height() > avail.bottom():
                return
        popup.move(below)


_PRINTER_COMBO_CHARS = 25
_PRINTER_COMBO_MIN_CHARS = 20
_PRINTER_COMBO_EXTRA_PX = 36


def _make_printer_combo() -> QComboBox:
    combo = _DownCombo()
    combo.setToolTip(tr("print.printer_tip"))
    fm = QFontMetrics(combo.font())
    combo.setMinimumContentsLength(_PRINTER_COMBO_MIN_CHARS)
    combo.setMaximumWidth(fm.horizontalAdvance("M" * _PRINTER_COMBO_CHARS)
                          + _PRINTER_COMBO_EXTRA_PX)
    return combo


class _NoFillFocusStyle(QProxyStyle):
    """Стиль приложения: без синей «заливки» выбранных иконок и фокуса.

    Qt 6.10 (QCommonStyle) для выбранного элемента генерирует «selected»-вариант
    иконки, накладывая цвет Highlight с альфой 0.3 на ВЕСЬ pixmap
    (generatedIconPixmap; вызывается через QApplication::style(), а не стиль
    виджета), а Fusion дополнительно рисует PE_FrameFocusRect полупрозрачным
    градиентом поверх элемента ПОСЛЕ иконки. Для миниатюр страниц оба эффекта
    делают картинку «молочной»/голубой — отключаем:
    - generatedIconPixmap(Selected) возвращает исходный pixmap;
    - фокус-рамка элементов списка (State_Item) рисуется только контуром.
    """

    def generatedIconPixmap(self, iconMode, pixmap, option):
        if iconMode == QIcon.Mode.Selected:
            return pixmap
        return super().generatedIconPixmap(iconMode, pixmap, option)

    @staticmethod
    def _is_thumbs_list(widget) -> bool:
        return isinstance(widget, _ThumbsList)

    def drawPrimitive(self, element, option, painter, widget):
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            state = option.state
            if (state & QStyle.StateFlag.State_Item
                    and state & QStyle.StateFlag.State_KeyboardFocusChange):
                if self._is_thumbs_list(widget):
                    return
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
                color = option.palette.color(
                    option.palette.currentColorGroup(), QPalette.ColorRole.Highlight
                )
                painter.setPen(QPen(color, 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(option.rect.adjusted(1, 1, -2, -2))
                painter.restore()
                return
        if (element == QStyle.PrimitiveElement.PE_PanelItemViewItem
                and option.state & QStyle.StateFlag.State_Selected
                and self._is_thumbs_list(widget)):
            return
        super().drawPrimitive(element, option, painter, widget)


class _InsertIndicator(QWidget):
    """Пунктирная линия позиции вставки (референс pdf24).

    Вертикальная — вставка перед элементом, горизонтальная — после последнего
    ряда. Цвет — Text из палитры: видна и на светлом, и на тёмном фоне.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._horizontal = False

    def set_horizontal(self, horizontal: bool) -> None:
        if horizontal != self._horizontal:
            self._horizontal = horizontal
            self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        color = self.palette().color(
            self.palette().currentColorGroup(), QPalette.ColorRole.Text
        )
        pen = QPen(color, 2)
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        if self._horizontal:
            y = self.height() // 2
            painter.drawLine(0, y, self.width(), y)
        else:
            x = self.width() // 2
            painter.drawLine(x, 0, x, self.height())
        painter.end()


class _SelectionOverlay(QWidget):
    """Рамки вокруг выбранных страниц (референс pdf24).

    СЕРЫЕ — выбранная/активная страница (постоянный маркер); КРАСНЫЕ — пока
    страницы перемещают перетаскиванием (drag в progress). Дочерний виджет поверх
    вьюпорта `_ThumbsList` (как _InsertIndicator): PySide6 не отдаёт
    QListView::drawRow (protected), а штатные синие маркеры выбора отключены
    стилем — рамка остаётся единственным визуальным маркером. Геометрия =
    объединение ячеек выбранных элементов в координатах контента, поэтому рамки
    едут с элементами при прокрутке (QWidget::scroll двигает детей).
    """

    RED = QColor(0xE5, 0x39, 0x35)
    GRAY = QColor(0x80, 0x80, 0x80)

    def __init__(self, list_widget: "QListWidget", parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._list = list_widget
        self._origin = QPoint(0, 0)
        self._dragging = False

    def set_dragging(self, dragging: bool) -> None:
        if dragging != self._dragging:
            self._dragging = dragging
            self.update()

    def refresh(self) -> None:
        """Пересчитать геометрию под текущее выделение; без выбора — скрыть."""
        items = self._list.selectedItems()
        if not items:
            self.hide()
            return
        model = self._list.model()
        rect = None
        for it in items:
            r = self._list.visualRect(model.index(self._list.row(it), 0))
            rect = r if rect is None else rect.united(r)
        m = 2
        self._origin = rect.topLeft() - QPoint(m, m)
        self.setGeometry(rect.adjusted(-m, -m, m, m))
        self.show()
        self.update()

    def paintEvent(self, event) -> None:
        items = self._list.selectedItems()
        if not items:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        pen = QPen(self.RED if self._dragging else self.GRAY, 2)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        model = self._list.model()
        for it in items:
            r = self._list.visualRect(model.index(self._list.row(it), 0))
            r = r.adjusted(1, 1, -1, -1)
            painter.drawRect(r.x() - self._origin.x(), r.y() - self._origin.y(),
                             r.width(), r.height())
        painter.end()


def _cell_pixmap(pixmap: QPixmap, size: int = THUMB_PX) -> QPixmap:
    """Страница вписана в фиксированную ячейку size×size (по центру).

    Однородный размер элементов: ровная сетка/ряд и нет пустых «мёртвых» зон под
    альбомными миниатюрами — предпосылка корректного расчёта позиции сброса при
    перетаскивании. Подложка серая, чтобы было видно границы страницы.
    """
    cell = QPixmap(size, size)
    cell.fill(QColor(230, 230, 230))
    painter = QPainter(cell)
    scaled = pixmap.scaled(QSize(size, size), Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
    x = (size - scaled.width()) // 2
    y = (size - scaled.height()) // 2
    painter.drawPixmap(x, y, scaled)
    painter.end()
    return cell


class _ThumbsDelegate(QStyledItemDelegate):
    """Подпись выбранной миниатюры — обычным цветом текста, а не белым.

    Qt 6.10: текст элемента QListView рисует сам QStyledItemDelegate из
    option.palette (выбранный — HighlightedText), QStyle::drawControl(CE_
    ItemViewItem) при этом НЕ вызывается — патчить палитру в стиле бесполезно,
    работает только правка option прямо в paint(). Без фикса номер выбранной
    страницы белый на белом фоне светлой темы и «пропадает»."""

    def paint(self, painter, option, index):
        if option.state & QStyle.StateFlag.State_Selected:
            pal = option.palette
            for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                pal.setColor(group, QPalette.ColorRole.HighlightedText,
                             pal.color(group, QPalette.ColorRole.Text))
            option.palette = pal
        super().paint(painter, option, index)


class _ThumbsList(QListWidget):
    """Список миниатюр «Редактирование PDF файлов»: InternalMove с семантикой ВСТАВКИ.

    Нативное поведение Qt 6.10 в IconMode не подходит: у элементов по
    умолчанию нет ItemIsDropEnabled, поэтому сброс НА элемент молча отклоняется, а
    сброс в пустую зону (мёртвые зазоры под альбомными миниатюрами) переносит
    элемент на произвольную клетку сетки по пиксельной дельте — на практике
    «вставка только в конец». Здесь позиция курсора сама переводится в индекс
    плоского списка (до/после ближайшего элемента), перемещение — takeItem/
    insertItem, а линия-индикатор показывает, куда встанет страница.
    """

    _INTERNAL_MIME = "application/x-qabstractitemmodeldatalist"

    moved = Signal()
    move_started = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setItemDelegate(_ThumbsDelegate(self))
        self.setDropIndicatorShown(False)
        self._insert_at: Optional[int] = None
        self._dragging = False
        QApplication.instance().installEventFilter(self)
        self._indicator = _InsertIndicator(self.viewport())
        self._indicator.hide()
        self._sel_overlay = _SelectionOverlay(self, self.viewport())
        self._sel_overlay.hide()
        self.selectionModel().selectionChanged.connect(self._update_sel_overlay)
        for sig in (self.model().rowsInserted, self.model().rowsRemoved,
                    self.model().layoutChanged):
            sig.connect(lambda *_a: self._update_sel_overlay())
        self.viewport().installEventFilter(self)

    def eventFilter(self, obj, event):
        if self._dragging and event.type() == QEvent.Type.MouseButtonRelease:
            self._set_dragging(False)
        if obj is self.viewport() and event.type() in (
                QEvent.Type.Paint, QEvent.Type.Resize):
            self._update_sel_overlay()
            if self._insert_at is not None:
                self._position_indicator()
        return super().eventFilter(obj, event)

    def _set_dragging(self, dragging: bool) -> None:
        if dragging != self._dragging:
            self._dragging = dragging
            self._sel_overlay.set_dragging(dragging)
            self._update_sel_overlay()

    def mousePressEvent(self, event) -> None:
        if self.itemAt(event.position().toPoint()) is None:
            return
        super().mousePressEvent(event)

    def _update_sel_overlay(self) -> None:
        """Показать/скрыть рамки выбранных страниц (серые; красные — в drag)."""
        self._sel_overlay.refresh()


    def _is_internal_move(self, event) -> bool:
        mime = event.mimeData()
        return mime is not None and mime.hasFormat(self._INTERNAL_MIME)

    def dragEnterEvent(self, event) -> None:
        if self._is_internal_move(event):
            event.acceptProposedAction()
            self._set_dragging(True)
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if not self._is_internal_move(event):
            super().dragMoveEvent(event)
            return
        self._set_insert_at(self._insertion_target(event.position().toPoint()))
        super().dragMoveEvent(event)
        if self._insert_at is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._set_insert_at(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:
        if not self._is_internal_move(event):
            event.ignore()
            return
        target = self._insertion_target(event.position().toPoint())
        self._set_insert_at(None)
        if target is None:
            event.ignore()
            return
        self._move_selected_to(target)
        self._set_dragging(False)
        event.acceptProposedAction()


    def _insertion_target(self, pos) -> Optional[int]:
        """Индекс вставки по позиции курсора; None — вставлять некуда.

        Одна горизонтальная линия (IconMode + NoWrap) — левая половина ячейки =
        вставка ПЕРЕД элементом, правая = ПОСЛЕ.
        """
        n = self.count()
        if n == 0:
            return None
        idx = self.indexAt(pos)
        if idx.isValid():
            i = idx.row()
        else:
            i, best_d = 0, None
            for k in range(n):
                c = self.visualRect(self.model().index(k, 0)).center()
                d = (c.x() - pos.x()) ** 2 + (c.y() - pos.y()) ** 2
                if best_d is None or d < best_d:
                    i, best_d = k, d
        c = self.visualRect(self.model().index(i, 0)).center()
        if pos.x() < c.x() or (pos.x() == c.x() and pos.y() < c.y()):
            return i
        return min(i + 1, n)

    def _move_selected_to(self, target: int) -> None:
        """Перемещает выбранные элементы блоком к индексу вставки; выбор сохраняется."""
        sel = sorted((self.row(it), it) for it in self.selectedItems())
        if not sel:
            return
        rows = [r for r, _ in sel]
        items = [it for _, it in sel]
        first, last = rows[0], rows[-1]
        if first <= target <= last + 1:
            return
        if target > last:
            target -= len(items)
        self.move_started.emit()
        for r in reversed(rows):
            self.takeItem(r)
        for k, it in enumerate(items):
            self.insertItem(target + k, it)
            it.setSelected(True)
        self.moved.emit()


    def _indicator_geom(self):
        """(x1, y1, x2, y2) линии-индикатора или None (координаты вьюпорта).

        Горизонтальная линия — вертикальная линия на левой границе ячейки вставки;
        после последнего элемента — горизонтальная под ним.
        """
        if self._insert_at is None:
            return None
        n = self.count()
        if self._insert_at < n:
            r = self.visualRect(self.model().index(self._insert_at, 0))
            return (r.left(), r.top(), r.left(), r.bottom())
        bottom, right = 0, 0
        for i in range(n):
            r = self.visualRect(self.model().index(i, 0))
            bottom = max(bottom, r.bottom())
            right = max(right, r.right())
        return (2, bottom + 4, right - 2, bottom + 4)

    def _position_indicator(self) -> None:
        """Поставить/скрыть линию под текущий _insert_at (координаты вьюпорта)."""
        g = self._indicator_geom()
        if g is None:
            self._indicator.hide()
            return
        x1, y1, x2, y2 = g
        if x1 == x2:
            self._indicator.set_horizontal(False)
            self._indicator.setGeometry(x1 - 1, y1, 3, y2 - y1 + 1)
        else:
            self._indicator.set_horizontal(True)
            self._indicator.setGeometry(x1, y1 - 1, x2 - x1 + 1, 3)
        self._indicator.show()

    def _set_insert_at(self, value: Optional[int]) -> None:
        if value == self._insert_at:
            return
        self._insert_at = value
        self._position_indicator()


def _convert_documents_job(targets: List[Tuple[str, str]], on_progress=None) -> List[Tuple[str, str]]:
    """Worker-функция: последовательная конвертация документов в PDF.

    targets: [(путь_документа, путь_результата), ...]; on_progress(done, total)
    подставляется OperationWorker автоматически (глобальный прогресс по файлам).
    """
    results: List[Tuple[str, str]] = []
    for i, (src, dst) in enumerate(targets):
        def _prog(_done: int, _total: int, i=i) -> None:
            if on_progress is not None:
                on_progress(i + 1, len(targets))

        pdf = doc_convert.convert_to_pdf(src, dst, on_progress=_prog)
        results.append((src, str(pdf)))
    return results


def _is_image_path(path) -> bool:
    """Изображение по расширению (набор из диалогов выбора файлов) или HEIC по
    magic, или ЛЮБОЕ изображение по magic-сигнатуре содержимого — для файлов без
    расширения/с ненадёжным расширением (скан-сервисы выдают длинные opaque-имена
    без расширения; распознавание одного расширения такое отбраковывает).

    PDF исключаем явно: Pillow регистрирует .pdf как читаемый формат, и без
    этого каждый PDF оказался бы «изображением» (ошибка смешанных типов)."""
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        return False
    if p.suffix.lower() in {("." + e.lower()) for e in heif.supported_image_formats()}:
        return True
    if heif.is_heif(p):
        return True
    return filetype.detect(p) in filetype.IMAGE_FORMATS


def _is_pdf_path(path) -> bool:
    """PDF по расширению ИЛИ по magic-сигнатуре содержимого (%PDF) — для файлов
    без расширения/с ненадёжным расширением. Extension-first: для .pdf файл не
    читается; иначе — первые 16 байт (дешево)."""
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        return True
    return filetype.detect(p) == "pdf"


def _pdf_doc_img_filter() -> str:
    """Фильтр диалога «PDF, документы и изображения» (универсальные входы)."""
    docs = " ".join("*" + e for e in sorted(doc_convert.SUPPORTED_EXTENSIONS))
    imgs = " ".join("*.{}".format(e.lower()) for e in heif.supported_image_formats())
    return tr("dialog.pages_filter").format(docs=docs, imgs=imgs)


def _pdf_img_filter() -> str:
    """Фильтр диалога «PDF и изображения» (входы без документов, напр. OCR)."""
    imgs = " ".join("*.{}".format(e.lower()) for e in heif.supported_image_formats())
    return tr("dialog.pdf_img_filter").format(imgs=imgs)


def _load_source_job(path: str, kind: str, conv_dst: Optional[str], ask_password=None):
    """Worker-функция: один источник → (pdf_path или None, [страницы]).

    Страницы — fitz.Pixmap (PDF/документ) или PIL.Image (изображение); QPixmap
    создаётся в GUI-потоке. Документ сначала конвертируется в PDF (conv_dst).
    """
    if kind == "document":
        pdf = doc_convert.convert_to_pdf(path, conv_dst)
        pixmaps = render.page_pictures(str(pdf), THUMB_DPI)
        return str(pdf), list(pixmaps)
    if kind == "image":
        return None, [image_ops.load_image(path)]
    pixmaps = render.page_pictures(path, THUMB_DPI, ask_password=ask_password)
    return path, list(pixmaps)


def parse_ranges(text: str) -> List[Tuple[int, int]]:
    """«1-3,5» → [(1, 3), (5, 5)]; ошибка разбора — PdfStudioError."""
    text = text.strip().replace(";", ",")
    if not text:
        raise PdfStudioError(tr("err.no_files"))
    result: List[Tuple[int, int]] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = end = int(part)
        except ValueError:
            raise PdfStudioError(tr("err.bad_ranges").format(text=text)) from None
        if start < 1 or end < start:
            raise PdfStudioError(tr("err.bad_ranges").format(text=text))
        result.append((start, end))
    if not result:
        raise PdfStudioError(tr("err.bad_ranges").format(text=text))
    return result


class OperationPage(QWidget):
    """Базовая страница операции: файлы + параметры + старт/отмена/прогресс."""

    back_requested = Signal()

    accepts_drops = True

    def __init__(self, title_key: str, multi_files: bool = True, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._worker: Optional[OperationWorker] = None
        self._passwords: Dict[str, str] = {}

        root = QVBoxLayout(self)
        top = QHBoxLayout()
        back_btn = QPushButton(tr("op.back"))
        back_btn.clicked.connect(self.back_requested.emit)
        head = QLabel(tr(title_key))
        font = QFont(head.font())
        font.setPointSize(font.pointSize() + 6)
        head.setFont(font)
        top.addWidget(back_btn)
        top.addWidget(head, 1)
        root.addLayout(top)

        self.files = common.DropArea() if multi_files else common.single_pdf_widget()
        self._body = QWidget()
        self._body_lay = QVBoxLayout(self._body)
        self._body_lay.setContentsMargins(0, 0, 0, 0)
        self._files_in_splitter = False
        self._build_files_section(root)
        if not self._files_in_splitter:
            root.addWidget(self._body, 1)

        self._params_box = QVBoxLayout()
        self._body_lay.addLayout(self._params_box, 1)

        self.start_btn = QPushButton(tr("op.save"))
        self.start_btn.setIcon(common.action_icon("save"))
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self._on_start_clicked)
        self.cancel_btn = QPushButton(tr("op.cancel"))
        self.cancel_btn.setVisible(False)
        self.cancel_btn.clicked.connect(self.cancel_operation)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self._body_lay.addWidget(self.progress)

        self.status = QLabel("")
        self.status.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.status.setVisible(False)
        self._body_lay.addWidget(self.status)

        self._bottom_box = QVBoxLayout()
        self._body_lay.addLayout(self._bottom_box)

        action_row = QHBoxLayout()
        self._build_action_row(action_row)
        self._body_lay.addLayout(action_row)

        self._build_params(self._params_box)
        self._build_bottom(self._bottom_box)


    def _build_action_row(self, action_row: QHBoxLayout) -> None:
        """Хук: стандартный ряд действий (единый вид) — контекстные кнопки слева
        (переопределяющие добавляют), [Сохранить (PNG-иконка)][Отмена(скрыта)] —
        справа."""
        action_row.addStretch(1)
        action_row.addWidget(self.start_btn)
        action_row.addWidget(self.cancel_btn)

    def file_filter(self) -> str:
        return tr("dialog.pdf_filter")

    _FILE_ROW_BTN_PX = 32

    def _file_row_button(self, icon_key: str, tooltip: str, slot) -> QPushButton:
        """Компактная кнопка ряда «Файлы» с PNG-иконкой из пакета; назначение — в
        тултипе. Иконки не эмодзи-текстом: системный набор глифов на машинах
        пользователей неполон — кнопки рендерились пустыми."""
        btn = QPushButton()
        icon = common.themed_action_icon(icon_key, btn)
        if not icon.isNull():
            btn.setIcon(icon)
            btn.setIconSize(QSize(20, 20))
        btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    def _file_row_icon_button(self, pixmap: QPixmap, fallback_glyph: str,
                              tooltip: str, slot) -> QPushButton:
        """Кнопка ряда «Файлы» с иконкой-картинкой (Pixmap напрямую); без картинки
        — фолбэк на глиф текстом. Размер общий с рядом."""
        btn = QPushButton()
        if not pixmap.isNull():
            btn.setIcon(QIcon(pixmap.scaled(
                20, 20, Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation)))
            btn.setIconSize(QSize(20, 20))
        else:
            f = btn.font()
            f.setPointSize(14)
            btn.setFont(f)
            btn.setText(fallback_glyph)
        btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    def _build_files_section(self, root: QVBoxLayout) -> None:
        """Стандартный блок «Файлы»: [add][clear] + список с изменяемой высотой.

        PagesPage переопределяет: в тот же ряд добавляет «папку» и A4-контролы;
        OcrPage — чекбоксы языков (через _files_row_extras).
        """
        row = QHBoxLayout()
        self._add_btn = self._file_row_button("add", tr("op.add_files"), self._choose_files)
        self._clear_btn = self._file_row_button("clear", tr("op.clear"), self._clear_files)
        row.addWidget(self._add_btn)
        row.addWidget(self._clear_btn)
        self._files_row_extras(row)
        row.addStretch(1)
        root.addLayout(row)
        self._attach_files_splitter(root)

    def _attach_files_splitter(self, root: QVBoxLayout) -> None:
        """Список файлов в QSplitter с телом страницы: разделительная линия даёт
        пользователю менять высоту списка (изначально 3 строки; свободное место —
        телу: превью/параметрам).

        Вызываться ДО подключения files_changed не страшно: «пробный» элемент
        добавляется и снимается синхронно, сигнала нет.
        """
        probe = QListWidgetItem(self.files)
        row_h = self.files.sizeHintForRow(0)
        self.files.takeItem(0)
        self._files_row_h = row_h
        self._splitter_sized = False
        self._files_splitter = QSplitter(Qt.Orientation.Vertical)
        self._files_splitter.addWidget(self.files)
        self._files_splitter.addWidget(self._body)
        self._files_splitter.setStretchFactor(0, 0)
        self._files_splitter.setStretchFactor(1, 1)
        self.files.setMinimumHeight(row_h + 24)
        self._body.setMinimumHeight(80)
        self._files_splitter.setSizes([3 * row_h + 8, 5000])
        root.addWidget(self._files_splitter, 1)
        self._files_in_splitter = True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._files_in_splitter and not self._splitter_sized:
            self._splitter_sized = True
            QTimer.singleShot(0, self._init_files_splitter_sizes)

    def _init_files_splitter_sizes(self) -> None:
        total = self._files_splitter.height()
        if total <= 0:
            return
        files_h = 3 * self._files_row_h + 8
        self._files_splitter.setSizes([files_h, max(1, total - files_h)])

    def _files_row_extras(self, row: QHBoxLayout) -> None:
        """Хук: дополнительные виджеты в ряду «Файлы» после кнопок add/clear."""

    def _clear_files(self) -> None:
        """Очистить список файлов (кнопка clear ряда «Файлы»)."""
        self.files.clear()
        self._passwords.clear()
        self.files.files_changed.emit()

    def _build_params(self, layout: QVBoxLayout) -> None:
        pass

    def _build_bottom(self, layout: QVBoxLayout) -> None:
        """Нижняя зона над рядом действий: по умолчанию пуста."""

    def _start(self) -> None:
        raise NotImplementedError

    def _result_word(self, n: int) -> str:
        """Слово для статуса «Готово: N …» (по умолчанию — файлы)."""
        return plural(n, tr("files.one"), tr("files.few"), tr("files.many"))

    def capture_params(self) -> Dict:
        """Параметры страницы для переноса при смене языка (по умолчанию — нет)."""
        return {}

    def restore_params(self, params: Dict) -> None:
        pass


    _CHOOSE_DEBOUNCE_SEC = 0.5

    def _choose_files(self) -> None:
        """«Добавить файлы…».

        Лог до/после диалога (hang покажет по логу, где остановилось) + диалог
        гарантированно поднимается и получает фокус — иначе при «невидимом»
        модальном окне главное окно молчит и выглядит зависшим.
        """
        now = time.monotonic()
        if now - getattr(self, "_choose_closed_at", 0.0) < self._CHOOSE_DEBOUNCE_SEC:
            log.info("choose files: debounced (%.2f s after last close)",
                     now - self._choose_closed_at)
            return
        log.info("choose files: dialog opening")
        try:
            dlg = common.RaisedFileDialog(self, tr("dialog.open"), "", self.file_filter())
            dlg.setFileMode(QFileDialog.FileMode.ExistingFiles)
            paths = dlg.selectedFiles() if dlg.exec() else []
        except Exception:
            log.exception("choose files: ошибка диалога")
            return
        self._choose_closed_at = time.monotonic()
        log.info("choose files: dialog closed (%d file(s))", len(paths))
        if paths:
            self.files.add_paths(paths)

    def _request_passwords(self, paths: List[str]) -> Optional[Callable[[str], str]]:
        """Пароли для зашифрованных файлов — в GUI-потоке ДО запуска worker'а."""
        pwds: Dict[str, str] = {}
        for p in paths:
            log.info("password check: %s", Path(p).name)
            try:
                encrypted = pdf_ops.needs_password(p)
            except PdfStudioError as exc:
                common.show_error(self, exc.message, exc.file or "")
                return None
            if encrypted:
                dlg = common.RaisedInputDialog(self)
                dlg.setWindowTitle(tr("dialog.password"))
                dlg.setLabelText(tr("dialog.password_prompt").format(path=Path(p).name))
                dlg.setTextEchoMode(QLineEdit.EchoMode.Password)
                ok = dlg.exec()
                if not ok:
                    return None
                pwds[str(Path(p).resolve())] = dlg.textValue()
            log.info("password check done: %s (encrypted=%s)", Path(p).name, encrypted)

        def _cb(path: str) -> str:
            return pwds.get(str(Path(path).resolve()), "")

        return _cb

    def _cached_password_cb(self, paths: List[str]) -> Optional[Callable[[str], str]]:
        """Callback паролей с кэшем на страницу: спрашиваем только НОВЫЕ пути.

        Пароль запрашивается при добавлении файла (первое обращение); повторные
        вызовы — сохранение, перестановка списка, переключение превью — возвращают
        сохранённое значение без повторной проверки файла (и без «password check»
        в логе). Отмена диалога пароля — None, как у _request_passwords.
        """
        missing = [p for p in paths if str(Path(p).resolve()) not in self._passwords]
        if missing:
            cb = self._request_passwords(missing)
            if cb is None:
                return None
            for p in missing:
                self._passwords[str(Path(p).resolve())] = cb(p) or ""

        def _cb(path: str) -> str:
            return self._passwords.get(str(Path(path).resolve()), "")

        return _cb


    def run_operation(self, func: Callable, args: Tuple = (), kwargs: Optional[dict] = None, name: str = "") -> Optional[OperationWorker]:
        """Запускает операцию в QThreadPool; возвращает worker (None — уже занята)."""
        if self._worker is not None:
            return None
        self.start_btn.setEnabled(False)
        self.cancel_btn.setVisible(True)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self._set_status(tr("op.running"))
        worker = OperationWorker(func, args, kwargs, name=name or getattr(func, "__name__", "op"))
        worker.signals.progress.connect(self._on_progress)
        worker.signals.finished_ok.connect(self._on_done)
        worker.signals.failed.connect(self._on_failed)
        worker.signals.cancelled.connect(self._on_cancelled)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)
        return worker

    def _on_progress(self, stage: str, percent: int) -> None:
        self.progress.setValue(percent)

    def _set_status(self, text: str) -> None:
        """Статус-строка: пустой текст — лейбл скрыт (нет «воздуха» между
        контентом и рядом действий)."""
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _reset_ui(self) -> None:
        self._worker = None
        self.start_btn.setEnabled(True)
        self.cancel_btn.setVisible(False)
        self.progress.setVisible(False)

    def _on_done(self, result) -> None:
        self._reset_ui()
        if isinstance(result, (list, tuple)):
            text = "{} {}".format(len(result), self._result_word(len(result)))
            self._set_status(tr("op.done").format(result=text))
        else:
            self._set_status(tr("op.done").format(result=result))

    def _on_failed(self, message: str, file_path: str) -> None:
        self._reset_ui()
        self._set_status(message)
        common.show_error(self, message, file_path)

    def cancel_operation(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._set_status(tr("op.cancelling"))

    def _on_cancelled(self) -> None:
        """Worker завершён по отмене (failed/finished_ok не эмитятся)."""
        self._reset_ui()
        self._set_status(tr("op.cancelled"))


    accepts_documents = True
    accepts_images = False

    def file_filter(self) -> str:
        if self.accepts_documents:
            exts = " ".join("*" + e for e in sorted(doc_convert.SUPPORTED_EXTENSIONS))
            return tr("dialog.pdf_doc_filter").format(exts=exts)
        return tr("dialog.pdf_filter")

    def _on_start_clicked(self) -> None:
        if self._worker is not None:
            return
        try:
            paths = self.files.paths()
            if not paths:
                common.show_error(self, tr("err.no_files"))
                return
            if not self.accepts_documents:
                self._start()
                return
            docs = [p for p in paths if doc_convert.is_document(p)]
            bad = [
                p for p in paths
                if not _is_pdf_path(p)
                and not doc_convert.is_document(p)
                and not (self.accepts_images and _is_image_path(p))
            ]
            if bad:
                names = ", ".join(Path(p).name for p in bad)
                common.show_error(self, tr("err.unsupported_files").format(files=names))
                return
            if docs:
                self._convert_documents(docs)
            else:
                self._start()
        except PdfStudioError as exc:
            common.show_error(self, exc.message, exc.file or "")

    def _convert_documents(self, docs: List[str]) -> Optional[OperationWorker]:
        """Документы → PDF (worker), затем автоматический запуск операции."""
        conv_dir = common.conv_dir()
        used = {p.name for p in conv_dir.iterdir()}
        targets = []
        for src in docs:
            stem = Path(src).stem
            name, i = stem + ".pdf", 1
            while name in used:
                name = "{}-{}.pdf".format(stem, i)
                i += 1
            used.add(name)
            targets.append((src, str(conv_dir / name)))

        worker = self.run_operation(
            _convert_documents_job, (targets,), None, name=tr("doc.converting")
        )
        if worker is not None:
            worker.signals.finished_ok.disconnect(self._on_done)
            worker.signals.finished_ok.connect(self._on_conversion_done)
        return worker

    def _on_conversion_done(self, result) -> None:
        self._reset_ui()
        for src, pdf in result:
            common.mark_converted(self.files, src, pdf)
        self._continue_after_conversion()

    def _continue_after_conversion(self) -> None:
        """Продолжение после автоконвертации документов (по умолчанию — старт)."""
        try:
            self._start()
        except PdfStudioError as exc:
            common.show_error(self, exc.message, exc.file or "")




class PagesPage(OperationPage):
    """«Редактирование PDF файлов».

    Единственный универсальный вход: несколько источников
    (PDF + документы + изображения), поворот/порядок/удаление страниц, галочка
    A4 (изображения вписываются в страницу A4) и «Добавить папку» с изображениями.
    Каждая миниатюра — пара (source_id, номер_страницы_в_источнике);
    страницы нового файла ДОПИСЫВАЮТСЯ в конец списка. Документ автоконвертируется
    при добавлении (ДО рендера миниатюр), каждое изображение = 1 страница.
    Сохранение БЕЗ нового core-кода: изображения → PDF, все источники merge'ом в
    промежуточный файл, затем существующие select_pages (итоговый порядок) + rotate
    (углы через кумулятивные смещения страниц по файлам). Порядок склейки источников
    на результат не влияет: select_pages выбирает страницы по номерам из
    промежуточного файла.

    Панель фильтров («В ЧБ» + Яркость/Контраст/Насыщенность/Резкость 0…2,
    live-превью) + группа A4 — в правом блоке. «Применить для всех страниц»
    (дефолт ВКЛ): один набор параметров на весь результат
    (`image_ops.apply_filters`); ВЫКЛ — per-page: у каждой страницы свои
    фильтры/A4 (состояние по (source_id, страница), панель показывает состояние
    открытой в превью страницы). При сохранении per-page-параметры группируются
    по идентичным наборам — по проходу apply_filters(pages=...) на группу; если
    все параметры по умолчанию — шаг пропускается (страницы не перекодируются).
    """

    accepts_images = True

    def __init__(self, parent=None) -> None:
        super().__init__("tiles.pages.title", multi_files=True, parent=parent)
        self._sources: List[Dict] = []
        self._next_source_id = 0
        self._reported_unsupported = set()
        self._angles: Dict[Tuple[int, int], int] = {}
        self._base_pixmaps: Dict[Tuple[int, int], QPixmap] = {}
        self._page_params: Dict[Tuple[int, int], Dict[str, object]] = {}
        self._signatures: Dict[Tuple[int, int], List[Dict[str, object]]] = {}
        self._next_sig_id = 1
        self._watermark: Optional[Dict] = None
        self._numbering: Optional[Dict] = None
        self._watermark_dlg: Optional[WatermarkDialog] = None
        self._numbering_dlg: Optional[PageNumberDialog] = None
        self._loading_page_state = False
        self._preview: Optional[PreviewWidget] = None
        self._preview_source_id: Optional[int] = None
        self._preview_key: Optional[Tuple[int, int]] = None
        self._printer_worker: Optional[OperationWorker] = None
        self._printer_gen = 0
        self._printers_loaded_once = False
        self._undo_stack: List[Dict] = []
        self._redo_stack: List[Dict] = []
        self._undo_restoring = False
        self.files.files_changed.connect(self._on_files_changed)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._start_printer_loading()

    def file_filter(self) -> str:
        return _pdf_doc_img_filter()

    def capture_params(self) -> Dict:
        return {
            "a4": self.a4_check.isChecked(),
            "orient": "landscape" if self._a4_landscape.isChecked() else "portrait",
            "apply_all": self._apply_all_check.isChecked(),
            "passwords": dict(self._passwords),
            "angles": self._angles,
            "page_params": self._page_params,
            "signatures": self._signatures,
            "next_sig_id": self._next_sig_id,
            "watermark": self._watermark,
            "numbering": self._numbering,
        }

    def restore_params(self, params: Dict) -> None:
        self._passwords = dict(params.get("passwords") or {})
        self._angles = dict(params.get("angles") or {})
        self._page_params = {k: dict(v) for k, v in (params.get("page_params") or {}).items()}
        self._signatures = {k: list(v) for k, v in (params.get("signatures") or {}).items()}
        self._next_sig_id = int(params.get("next_sig_id", 1))
        wm = params.get("watermark")
        self._watermark = dict(wm) if isinstance(wm, dict) else None
        num = params.get("numbering")
        self._numbering = dict(num) if isinstance(num, dict) else None
        self.a4_check.setChecked(bool(params.get("a4", True)))
        if params.get("orient") == "landscape":
            self._a4_landscape.setChecked(True)
        else:
            self._a4_portrait.setChecked(True)
        self._apply_all_check.setChecked(bool(params.get("apply_all", False)))


    _UNDO_LIMIT = 30

    def _snapshot_params(self) -> Dict:
        """capture_params с копированием мутабельных контейнеров.

        Пиксумы подписей НЕ копируются (QPixmap — value-тип, разделяется по
        ссылке; мы их не мутируем на месте, а заменяем записи списков)."""
        p = self.capture_params()
        return {
            "a4": p["a4"],
            "orient": p["orient"],
            "apply_all": p["apply_all"],
            "passwords": dict(p["passwords"]),
            "angles": dict(p["angles"]),
            "page_params": {k: dict(v) for k, v in p["page_params"].items()},
            "signatures": {k: [dict(s) for s in v] for k, v in p["signatures"].items()},
            "next_sig_id": p["next_sig_id"],
            "watermark": dict(p["watermark"]) if p["watermark"] else None,
            "numbering": dict(p["numbering"]) if p["numbering"] else None,
        }

    def _take_snapshot(self) -> Dict:
        order = []
        for i in range(self.thumbs.count()):
            key = self.thumbs.item(i).data(Qt.ItemDataRole.UserRole)
            if isinstance(key, tuple):
                order.append(key)
        return {"params": self._snapshot_params(), "thumb_order": order,
                "preview_key": self._preview_key,
                "filter_params": self._filter_panel.current_params()}

    def _push_undo(self) -> None:
        """Зафиксировать состояние ПЕРЕД дискретной операцией; обнулить redo."""
        if self._undo_restoring:
            return
        self._undo_stack.append(self._take_snapshot())
        self._redo_stack.clear()
        if len(self._undo_stack) > self._UNDO_LIMIT:
            self._undo_stack.pop(0)

    def _make_thumb_item(self, key: Tuple[int, int]) -> Optional[QListWidgetItem]:
        """Восстановить миниатюру страницы по ключу из кэша _base_pixmaps."""
        source_id, num = key
        src = next((s for s in self._sources if s["id"] == source_id), None)
        base = self._base_pixmaps.get(key)
        if src is None or base is None:
            return None
        offset = sum(s["pages"] for s in self._sources
                     if s["id"] < source_id and s["loaded"])
        item = QListWidgetItem("{}".format(offset + num))
        item.setData(Qt.ItemDataRole.UserRole, key)
        item.setToolTip(tr("pages.tooltip").format(
            file=Path(src["path"]).name, page=num, total=src["pages"]))
        angle = self._angles.get(key, 0)
        pixmap = base
        if angle:
            pixmap = base.transformed(
                QTransform().rotate(angle), Qt.TransformationMode.SmoothTransformation)
        self._set_item_pixmap(item, _cell_pixmap(pixmap))
        return item

    def _rebuild_thumbs(self, order: Sequence[Tuple[int, int]]) -> None:
        """Перестроить список миниатюр из снапшота (сигналы заблокированы —
        иначе clear/addItem устроили бы штарт обновления превью/выделения)."""
        self.thumbs.blockSignals(True)
        try:
            self.thumbs.clear()
            for key in order:
                item = self._make_thumb_item(key)
                if item is not None:
                    self.thumbs.addItem(item)
        finally:
            self.thumbs.blockSignals(False)

    def _restore_snapshot(self, snap: Dict) -> None:
        self._undo_restoring = True
        try:
            self.restore_params(snap["params"])
            self._rebuild_thumbs(snap["thumb_order"])
            fp = snap.get("filter_params")
            if isinstance(fp, dict):
                self._filter_panel.load_params(fp)
            pk = snap.get("preview_key")
            item = self._item_by(pk) if isinstance(pk, tuple) else None
            if item is not None:
                self.thumbs.setCurrentItem(item)
                self._on_thumb_clicked(item)
            else:
                self._teardown_preview()
            self._refresh_preview_params()
            self._update_page_label()
            self._sync_selection_to_preview()
        finally:
            self._undo_restoring = False

    def undo(self) -> None:
        if not self._undo_stack or self._undo_restoring:
            return
        self._redo_stack.append(self._take_snapshot())
        self._restore_snapshot(self._undo_stack.pop())

    def redo(self) -> None:
        if not self._redo_stack or self._undo_restoring:
            return
        self._undo_stack.append(self._take_snapshot())
        self._restore_snapshot(self._redo_stack.pop())


    def _build_files_section(self, root: QVBoxLayout) -> None:
        row = QHBoxLayout()
        self._add_btn = self._file_row_button("add", tr("op.add_files"), self._choose_files)
        self._folder_btn = self._file_row_button(
            "folder", tr("dialog.add_folder"), self._add_folder)
        self._scanner_btn = self._file_row_button(
            "scan", tr("pages.add_scan"), self._open_scanner_dialog)
        self._webcam_btn = self._file_row_button(
            "camera", tr("pages.add_camera"), self._capture_webcam)
        self._clear_btn = self._file_row_button("clear", tr("op.clear"), self._clear_files)
        for b in (self._add_btn, self._folder_btn, self._scanner_btn,
                  self._webcam_btn, self._clear_btn):
            row.addWidget(b)
        row.addStretch(1)
        root.addLayout(row)
        self._attach_files_splitter(root)

    def _open_scanner_dialog(self) -> None:
        """Сканер — модальное окно выбора устройства (SANE); отсканированные
        страницы (одна или пачка из автоподатчика) сразу в список файлов."""
        from .scan_dialog import ScannerDialog

        dlg = ScannerDialog(self, on_pages=self._add_scanned_pages)
        dlg.exec()

    def _add_scanned_pages(self, paths: List[str]) -> None:
        """Отсканированные страницы — в список файлов (как изображения из папки)."""
        self.files.add_paths(paths)

    def _capture_webcam(self) -> None:
        """Снимок с вебки (/dev/video0, без выбора устройства) — сразу в файлы."""
        if self._worker is not None:
            return
        out = common.conv_dir() / "cam-{}.png".format(int(time.time() * 1000))

        def _job(out=str(out)):
            return str(core_scan.capture_camera_frame("/dev/video0", out))

        worker = self.run_operation(_job, (), None, name=tr("pages.add_camera"))
        if worker is not None:
            worker.signals.finished_ok.disconnect(self._on_done)
            worker.signals.failed.disconnect(self._on_failed)
            worker.signals.finished_ok.connect(
                lambda result: (self._reset_ui(),
                                self.files.add_paths([str(result)]),
                                self._set_status(
                                    tr("op.done").format(result=Path(str(result)).name))))
            worker.signals.failed.connect(
                lambda msg, f: (self._reset_ui(), common.show_error(self, msg, f)))

    def _add_folder(self) -> None:
        """«Добавить папку с изображениями»."""
        dlg = common.RaisedFileDialog(self, tr("dialog.add_folder"))
        dlg.setFileMode(QFileDialog.FileMode.Directory)
        if not dlg.exec():
            return
        folders = dlg.selectedFiles()
        folder = folders[0] if folders else ""
        if not folder:
            return
        paths = sorted(
            str(p) for p in Path(folder).iterdir()
            if p.is_file() and _is_image_path(p)
        )
        self.files.add_paths(paths)

    def _build_params(self, layout: QVBoxLayout) -> None:
        self._filter_panel = FilterPanel()
        self._filter_panel.params_changed.connect(self._on_filter_params_changed)
        self._filter_panel.gesture_started.connect(self._push_undo)

        right_col = QVBoxLayout()
        self._apply_all_check = QCheckBox(tr("pages.apply_all"))
        self._apply_all_check.setChecked(False)
        self._apply_all_check.toggled.connect(self._on_apply_all_toggled)
        self._apply_all_check.pressed.connect(self._push_undo)
        self._filter_panel.add_below_sliders(self._apply_all_check)

        a4_row = QHBoxLayout()
        self.a4_check = QCheckBox(tr("pages.a4"))
        self.a4_check.setChecked(True)
        a4_row.addWidget(self.a4_check)
        self._a4_portrait = QRadioButton(tr("pages.a4_portrait"))
        self._a4_landscape = QRadioButton(tr("pages.a4_landscape"))
        self._a4_portrait.setChecked(True)
        self.a4_check.toggled.connect(self._sync_a4_orient_enabled)
        a4_row.addWidget(self._a4_portrait)
        a4_row.addWidget(self._a4_landscape)
        self.a4_check.toggled.connect(lambda _c: self._on_a4_changed())
        self._a4_portrait.toggled.connect(lambda _c: self._on_a4_changed())
        self._a4_landscape.toggled.connect(lambda _c: self._on_a4_changed())
        for _ctl in (self.a4_check, self._a4_portrait, self._a4_landscape):
            _ctl.pressed.connect(self._push_undo)
        a4_row.addStretch(1)
        right_col.addLayout(a4_row)
        self._sync_a4_orient_enabled()

        preview_col = QVBoxLayout()
        self._preview_area = QWidget()
        pal = self._preview_area.palette()
        if not _is_dark_palette(pal):
            pal.setColor(QPalette.ColorRole.Window, QColor(136, 136, 136))
            pal.setColor(QPalette.ColorRole.WindowText, QColor(255, 255, 255))
            self._preview_area.setPalette(pal)
        self._preview_area.setAutoFillBackground(True)
        self._preview_box = QVBoxLayout(self._preview_area)
        self._empty_hint = QLabel(tr("pages.empty_hint"))
        self._empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_box.addWidget(self._empty_hint, 1)
        preview_col.addWidget(self._preview_area, 1)
        self._page_label = QLabel("")
        self._page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview_col.addWidget(self._page_label)

        right_col.addWidget(self._filter_panel)

        area = QHBoxLayout()
        for attr, glyph, key, slot in (
                ("_prev_btn", "\u2039", "pages.prev_page", self._nav_prev),
                ("_next_btn", "\u203A", "pages.next_page", self._nav_next)):
            btn = QPushButton(glyph)
            f = btn.font()
            f.setPointSize(16)
            btn.setFont(f)
            btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
            btn.setToolTip(tr(key))
            btn.clicked.connect(slot)
            setattr(self, attr, btn)
        area.addWidget(self._prev_btn)
        area.addLayout(preview_col, 1)
        area.addWidget(self._next_btn)
        area.addLayout(right_col)
        layout.addLayout(area, 1)

    def _build_bottom(self, layout: QVBoxLayout) -> None:
        self.thumbs = _ThumbsList()
        self.thumbs.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumbs.setFlow(QListView.Flow.LeftToRight)
        self.thumbs.setWrapping(False)
        self.thumbs.setIconSize(QSize(THUMB_PX, THUMB_PX))
        self.thumbs.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.thumbs.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.thumbs.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.thumbs.itemClicked.connect(self._on_thumb_clicked)
        self._delete_shortcut = QShortcut(QKeySequence.StandardKey.Delete, self)
        self._delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._delete_shortcut.activated.connect(self._delete_selected)
        for seq_key, slot in (
                ("Ctrl+O", self._choose_files),
                ("Ctrl+S", self._start),
                ("Ctrl+P", self._on_print_clicked)):
            sc = QShortcut(QKeySequence(seq_key), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(slot)
        for seq_key, slot in (
                ("Ctrl+Z", self.undo),
                ("Ctrl+Y", self.redo),
                ("Ctrl+Shift+Z", self.redo)):
            sc = QShortcut(QKeySequence(seq_key), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(slot)
        for seq_key, slot in (
                (QKeySequence.StandardKey.MoveToPreviousChar, self._nav_prev),
                (QKeySequence.StandardKey.MoveToNextChar, self._nav_next)):
            sc = QShortcut(seq_key, self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(self._make_nav_guarded(slot))
        self.thumbs.moved.connect(self._on_thumbs_moved)
        self.thumbs.move_started.connect(self._push_undo)
        probe = QListWidgetItem("1", self.thumbs)
        probe_pm = QPixmap(THUMB_PX, THUMB_PX)
        probe_pm.fill()
        probe.setIcon(QIcon(probe_pm))
        row_h = self.thumbs.sizeHintForRow(0)
        self.thumbs.takeItem(0)
        sb_h = self.thumbs.horizontalScrollBar().sizeHint().height()
        self.thumbs.setFixedHeight(row_h + sb_h + 6)
        layout.addWidget(self.thumbs)

    def _build_action_row(self, action_row: QHBoxLayout) -> None:
        for attr, icon_key, key, delta in (
                ("_rot_ccw_btn", "rotate_ccw", "pages.rotate_ccw", -90),
                ("_rot_cw_btn", "rotate_cw", "pages.rotate_cw", 90)):
            btn = QPushButton()
            btn.setIcon(common.themed_action_icon(icon_key, btn))
            btn.setIconSize(QSize(20, 20))
            btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
            btn.setToolTip(tr(key))
            btn.clicked.connect(lambda _c=False, d=delta: self._rotate_preview(d))
            setattr(self, attr, btn)
            action_row.addWidget(btn)
        self._delete_btn = QPushButton()
        self._delete_btn.setIcon(common.action_icon("delete"))
        self._delete_btn.setIconSize(QSize(20, 20))
        self._delete_btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        self._delete_btn.setToolTip(tr("pages.delete"))
        self._delete_btn.clicked.connect(self._delete_selected)
        action_row.addWidget(self._delete_btn)
        self._sign_btn = QPushButton()
        self._sign_btn.setIcon(common.action_icon("sign"))
        self._sign_btn.setIconSize(QSize(20, 20))
        self._sign_btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        self._sign_btn.setToolTip(tr("sign.btn_tooltip"))
        self._sign_btn.clicked.connect(self._on_sign_clicked)
        action_row.addWidget(self._sign_btn)
        self._watermark_btn = QPushButton()
        self._watermark_btn.setIcon(common.themed_action_icon("watermark", self._watermark_btn))
        self._watermark_btn.setIconSize(QSize(20, 20))
        self._watermark_btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        self._watermark_btn.setToolTip(tr("pages.watermark_tooltip"))
        self._watermark_btn.clicked.connect(self._on_watermark_clicked)
        action_row.addWidget(self._watermark_btn)
        self._numbering_btn = QPushButton()
        self._numbering_btn.setIcon(common.themed_action_icon("page_number", self._numbering_btn))
        self._numbering_btn.setIconSize(QSize(20, 20))
        self._numbering_btn.setFixedSize(self._FILE_ROW_BTN_PX, self._FILE_ROW_BTN_PX)
        self._numbering_btn.setToolTip(tr("pages.page_number_tooltip"))
        self._numbering_btn.clicked.connect(self._on_numbering_clicked)
        action_row.addWidget(self._numbering_btn)
        action_row.addStretch(1)
        self._printer_combo = _make_printer_combo()
        action_row.addWidget(self._printer_combo)
        self._print_btn = QPushButton(tr("print.btn"))
        self._print_btn.setIcon(common.action_icon("print"))
        self._print_btn.setEnabled(False)
        self._print_btn.clicked.connect(self._on_print_clicked)
        action_row.addWidget(self._print_btn)
        self.start_btn.setText(tr("pages.save_btn"))
        action_row.addWidget(self.start_btn)
        action_row.addWidget(self.cancel_btn)

    def _sync_a4_orient_enabled(self) -> None:
        enabled = self.a4_check.isChecked()
        self._a4_portrait.setEnabled(enabled)
        self._a4_landscape.setEnabled(enabled)


    def _on_files_changed(self) -> None:
        self._sync_sources()

    def _sync_sources(self) -> None:
        """Сверить список файлов с источниками: удалить выпавшие, добавить новые.

        Добавление — инкрементальное (страницы нового файла дописываются в конец),
        перестановка файлов в списке на миниатюры не влияет (порядок страниц задаёт
        сам список миниатюр). Если worker занят — ничего не делаем: после его
        завершения сверка повторится.
        """
        if self._worker is not None:
            return
        current = [str(Path(p).resolve()) for p in self.files.paths()]
        current_set = set(current)
        for src in [s for s in self._sources if s["path"] not in current_set]:
            self._remove_source(src)
        self._reported_unsupported.intersection_update(current_set)
        loaded_paths = {s["path"] for s in self._sources}
        for p in current:
            if p in loaded_paths:
                continue
            kind = self._source_kind(p)
            if kind is None:
                if p not in self._reported_unsupported:
                    self._reported_unsupported.add(p)
                    common.show_error(
                        self, tr("err.unsupported_files_pages").format(files=Path(p).name)
                    )
                continue
            source = {
                "id": self._next_source_id,
                "path": p,
                "kind": kind,
                "pdf_path": None if kind == "image" else p,
                "pages": 0,
                "loaded": False,
                "failed": False,
                "password": None,
            }
            self._next_source_id += 1
            self._sources.append(source)
        self._pump_loads()

    @staticmethod
    def _source_kind(path: str) -> Optional[str]:
        if _is_pdf_path(path):
            return "pdf"
        if doc_convert.is_document(path):
            return "document"
        if _is_image_path(path):
            return "image"
        return None

    def _pump_loads(self) -> None:
        """Загрузить следующий незагруженный источник (по одному worker'у)."""
        if self._worker is not None:
            return
        src = next((s for s in self._sources if not s["loaded"] and not s["failed"]), None)
        if src is None:
            return
        log.info("load source: %s (%s)", Path(src["path"]).name, src["kind"])
        conv_dst = None
        ask_password = None
        if src["kind"] == "document":
            conv_dst = str(common.conv_dir() / "conv-{}-{}.pdf".format(src["id"], Path(src["path"]).stem))
        elif src["kind"] == "pdf":
            ask_password = self._cached_password_cb([src["path"]])
            if ask_password is None:
                self._drop_source(src)
                return
            src["password"] = ask_password(src["path"]) or None
        worker = self.run_operation(
            _load_source_job, (src["path"], src["kind"], conv_dst),
            {"ask_password": ask_password}, name=Path(src["path"]).name,
        )
        if worker is not None:
            self._set_status(
                tr("doc.converting") if src["kind"] == "document" else tr("pages.thumbs")
            )
            worker.signals.finished_ok.disconnect(self._on_done)
            worker.signals.failed.disconnect(self._on_failed)
            worker.signals.finished_ok.connect(
                lambda result, sid=src["id"]: self._on_source_loaded(sid, result))
            worker.signals.failed.connect(
                lambda msg, f, sid=src["id"]: self._on_source_failed(sid, msg, f))

    def _drop_source(self, src: Dict) -> None:
        """Убрать источник И его файл из списка (отмена пароля при добавлении).

        Файл не должен оставаться в списке «зombie»: без загрузки нет превью,
        а сохранение блокировалось ошибкой source_failed. remove_path →
        files_changed → _sync_sources реентерабельно: источник уже убран и пути
        в списке больше нет — делать нечего; хвост сверки (_pump_loads) продолжит
        загрузку следующего источника. Миниатюр/углов у незагруженного источника
        нет, поэтому достаточно убрать его из _sources и списка файлов.
        """
        self._sources.remove(src)
        if self.files.remove_path(src["path"]):
            self._set_status(
                tr("pages.password_cancelled").format(name=Path(src["path"]).name))

    def _remove_source(self, src: Dict) -> None:
        """Убрать источник: его страницы исчезают из миниатюр (остальные на месте)."""
        for i in range(self.thumbs.count() - 1, -1, -1):
            key = self.thumbs.item(i).data(Qt.ItemDataRole.UserRole)
            if isinstance(key, tuple) and key[0] == src["id"]:
                self.thumbs.takeItem(i)
        for store in (self._angles, self._base_pixmaps, self._signatures):
            for key in [k for k in store if k[0] == src["id"]]:
                del store[key]
        self._sources.remove(src)
        self._maybe_rebuild_preview()
        self._update_page_label()

    def _on_source_loaded(self, source_id: int, result) -> None:
        self._reset_ui()
        pdf_path, pages = result
        src = next((s for s in self._sources if s["id"] == source_id), None)
        current = set(self.files.paths())
        if src is None or src["path"] not in current:
            self._sync_sources()
            return
        src["loaded"] = True
        src["pages"] = len(pages)
        if src["kind"] == "document":
            old_path = src["path"]
            src["path"] = str(Path(pdf_path).resolve())
            src["pdf_path"] = str(pdf_path)
            common.mark_converted(self.files, old_path, pdf_path)
        name = Path(src["path"]).name
        offset = sum(
            s["pages"] for s in self._sources if s["id"] < source_id and s["loaded"]
        )
        for num, page in enumerate(pages, start=1):
            qpix = self._page_to_qpixmap(page)
            key = (src["id"], num)
            self._base_pixmaps[key] = qpix
            item = QListWidgetItem("{}".format(offset + num))
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setToolTip(
                tr("pages.tooltip").format(file=name, page=num, total=len(pages))
            )
            self.thumbs.addItem(item)
            self._set_item_pixmap(item, _cell_pixmap(qpix))
        if not any(not s["loaded"] and not s["failed"] for s in self._sources):
            self._set_status("")
        self._maybe_rebuild_preview()
        self._sync_selection_to_preview()
        self._update_page_label()
        self._sync_sources()

    def _on_source_failed(self, source_id: int, message: str, file_path: str) -> None:
        self._reset_ui()
        src = next((s for s in self._sources if s["id"] == source_id), None)
        if src is not None:
            src["failed"] = True
        common.show_error(self, message, file_path)
        self._sync_sources()


    def _teardown_preview(self) -> None:
        for i in range(self._preview_box.count() - 1, -1, -1):
            widget = self._preview_box.itemAt(i).widget()
            if widget is not None and widget is not self._empty_hint:
                self._preview_box.takeAt(i)
                widget.deleteLater()
        self._preview = None
        self._preview_source_id = None
        self._preview_key = None
        self._filter_panel.setEnabled(False)
        self._empty_hint.setVisible(True)
        self._update_page_label()

    @staticmethod
    def _previewable(s: Dict) -> bool:
        """Источник показывается в live-превью: PDF (есть pdf_path) или изображение
        (показывается напрямую — его PDF создаётся только при сохранении)."""
        return s["loaded"] and (bool(s["pdf_path"]) or s["kind"] == "image")

    def _make_preview(self, src: Dict, page_num: int = 1) -> PreviewWidget:
        """PreviewWidget под источник: PDF — по pdf_path, изображение — напрямую."""
        if src["kind"] == "image":
            preview = PreviewWidget(
                image_path=src["path"], parent=self, min_size=(280, 140),
            )
            preview.set_a4_mode(
                self.a4_check.isChecked(),
                "landscape" if self._a4_landscape.isChecked() else "portrait",
            )
        else:
            preview = PreviewWidget(
                src["pdf_path"], page_num=page_num, password=src["password"],
                parent=self, min_size=(280, 140),
            )
        preview.error_occurred.connect(lambda msg, f: common.show_error(self, msg, f))
        preview.signature_moved.connect(self._on_signature_moved)
        preview.signature_drag_started.connect(self._push_undo)
        key = (src["id"], page_num if src["kind"] != "image" else 1)
        preview.set_rotation(self._angles.get(key, 0))
        return preview

    def _show_preview(self, src: Dict, page_num: int = 1) -> None:
        """Создать live-превью под источник/страницу (сброс фильтров — как раньше)."""
        self._teardown_preview()
        preview = self._make_preview(src, page_num=page_num)
        self._empty_hint.setVisible(False)
        self._preview_box.addWidget(preview, 1)
        self._preview = preview
        self._preview_source_id = src["id"]
        self._preview_key = (src["id"], page_num if src["kind"] != "image" else 1)
        if not self._apply_all_check.isChecked():
            self._load_page_state()
        preview.set_params(self._filter_panel.current_params())
        if src["kind"] == "image":
            preview.set_a4_mode(
                self.a4_check.isChecked(),
                "landscape" if self._a4_landscape.isChecked() else "portrait",
            )
        self._filter_panel.setEnabled(True)
        self._apply_signature_to_preview()
        self._sync_selection_to_preview()
        self._update_page_label()
        self._sync_preview_overlays()

    def _maybe_rebuild_preview(self) -> None:
        """Live-превью — ПЕРВОЙ страница/изображение первого загруженного источника.

        Пересоздание (сброс фильтров) — только когда целевой источник поменялся.
        Если пользователь явно переключил превью кликом по миниатюре, выбор
        сохраняется, пока этот источник загружен и просмотрим (иначе — первый).
        """
        current = next(
            (s for s in self._sources
             if s["id"] == self._preview_source_id and self._previewable(s)),
            None,
        )
        target = current or next((s for s in self._sources if self._previewable(s)), None)
        target_id = target["id"] if target is not None else None
        if target_id == self._preview_source_id:
            return
        if target is None:
            self._teardown_preview()
            return
        self._show_preview(target, page_num=1)

    def _on_thumb_clicked(self, item: QListWidgetItem) -> None:
        """Клик по миниатюре → live-превью этой страницы/изображения.

        PDF: тот же источник — set_page; другой — пересоздание PreviewWidget под
        него (пароль зашифрованного PDF — из источника). Изображение показывается
        напрямую (его PDF создаётся только при сохранении), вписанным в A4-страницу
        по чекбоксам. Поворот страницы (⟲/⟳) отражается в превью.
        """
        if item is None:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(key, tuple):
            return
        source_id, num = key
        src = next((s for s in self._sources if s["id"] == source_id), None)
        if src is None or (src["kind"] != "image" and not src.get("pdf_path")):
            return
        log.info("preview switch: %s page %d", Path(src["path"]).name, num)
        if self._preview is not None and self._preview_source_id == source_id \
                and src["kind"] != "image":
            self._preview.set_page(num)
            self._preview.set_rotation(self._angles.get(key, 0))
            self._preview_key = key
            self._apply_per_page_state_to_preview()
            self._apply_signature_to_preview()
            self._update_page_label()
            self._sync_preview_overlays()
            return
        self._show_preview(src, page_num=num)


    def _preview_position(self) -> int:
        """Позиция страницы превью в списке миниатюр (0-based; -1 — нет/не найдена)."""
        if self._preview_key is None:
            return -1
        for i in range(self.thumbs.count()):
            if self.thumbs.item(i).data(Qt.ItemDataRole.UserRole) == self._preview_key:
                return i
        return -1

    def _sync_preview_overlays(self) -> None:
        """Отразить водяной знак/нумерацию в превью с ГЛОБАЛЬНЫМ номером.

        Номер страницы в итоговом PDF = позиция страницы в итоговом порядке
        (порядок миниатюр == order_list пайплайна сохранения) + сдвиг `start`
        нумерации; total = число страниц итогового порядка. Вызывается, когда
        превью должно обновиться с оверлеями: после задания знака/нумерации, при
        листании (номер зависит от страницы), при перестановке/удалении (номер и
        total меняются), при UNDO снятия знака/нумерации (стёртый оверлей убирается
        из превью). Без оверлеев и без запечённого в превью — no-op: кэш/prefetch
        обычного превью не трогает (set_overlays сбросил бы кэш на каждом листании)."""
        if self._preview is None:
            return
        if not (self._watermark or self._numbering):
            if self._preview.has_overlays():
                self._preview.set_overlays(None, None, 1, 1)
            return
        pos = self._preview_position()
        start = 1
        if self._numbering:
            try:
                start = int(self._numbering.get("start", 1))
            except (TypeError, ValueError):
                start = 1
        number = (pos + start) if pos >= 0 else start
        total = max(1, self.thumbs.count())
        self._preview.set_overlays(self._watermark, self._numbering, number, total)

    def _nav_prev(self) -> None:
        self._nav_step(-1)

    def _nav_next(self) -> None:
        self._nav_step(1)

    def _make_nav_guarded(self, slot):
        """Обёртка листания для хоткея-стрелки: в редактируемых виджетах
        (QLineEdit/QComboBox/QSpinBox — поля фильтров, комбо принтеров) и в
        item-view (список файлов, миниатюры — стрелки ходят по строкам)
        стрелка обрабатывается стандартно, листание молчит."""
        def _fire() -> None:
            fw = QApplication.focusWidget()
            if fw is not None and isinstance(
                    fw, (QLineEdit, QComboBox, QSpinBox, QAbstractItemView)):
                return
            slot()
        return _fire

    def _nav_step(self, step: int) -> None:
        """Листание страниц кнопками по бокам превью: ±1 в порядке миниатюр,
        зациклено — с последней на первую и обратно."""
        total = self.thumbs.count()
        if total == 0:
            return
        pos = self._preview_position()
        target = (pos + step) % total if pos >= 0 else (0 if step > 0 else total - 1)
        item = self.thumbs.item(target)
        key = item.data(Qt.ItemDataRole.UserRole)
        source_id, num = key
        src = next((s for s in self._sources if s["id"] == source_id), None)
        if src is None or (src["kind"] != "image" and not src.get("pdf_path")):
            return
        if self._preview is not None and self._preview_source_id == source_id \
                and src["kind"] != "image":
            self._preview.set_rotation(self._angles.get(key, 0))
            self._preview_key = key
            self._apply_per_page_state_to_preview()
            self._preview.set_page(num)
            self._apply_signature_to_preview()
        else:
            self._show_preview(src, page_num=num)
        self._sync_selection_to_preview()
        self._update_page_label()

    def _update_page_label(self) -> None:
        """«Страница N из M»: N — позиция страницы превью в миниатюрах."""
        total = self.thumbs.count()
        pos = self._preview_position()
        if total == 0 or pos < 0:
            self._page_label.setText("")
            return
        self._page_label.setText(
            tr("pages.page_of").format(page=pos + 1, total=total))

    def _sync_selection_to_preview(self) -> None:
        """Выделение (серая рамка) — на странице, ОТКРЫТОЙ В ПРЕВЬЮ.

        Рамка следует за активной страницей при любом её изменении (листание
        стрелками, перестановка, удаление); Delete/кнопка-корзина без явного выделения тоже
        действуют на неё, поэтому выделение не должно «отставать» от превью.
        Мультивыделение пользователя (Ctrl/Shift/рамка) НЕ сбрасывается:
        поворот и эффекты действуют по нему."""
        if len(self.thumbs.selectedItems()) > 1:
            return
        self.thumbs.clearSelection()
        if self._preview_key is not None:
            item = self._item_by(self._preview_key)
            if item is not None:
                item.setSelected(True)

    def _on_thumbs_moved(self) -> None:
        """Перестановка страниц завершена (DnD).

        Рамка — на миниатюре страницы, ОТКРЫТОЙ В ПРЕВЬЮ: перетаскивание оставляет
        выделенными перенесённые страницы, и тогда рамка смотрит не туда, куда
        превью. Без превью выделение снимаем вовсе."""
        self._update_page_label()
        self._sync_selection_to_preview()
        self._sync_preview_overlays()


    _PAGE_STATE_DEFAULT: Dict[str, object] = {
        "grayscale": False, "brightness": 1.0, "contrast": 1.0,
        "saturation": 1.0, "sharpness": 1.0,
        "a4_on": True, "a4_orientation": "portrait",
    }

    def _page_state_for(self, key: Optional[Tuple[int, int]]) -> Dict[str, object]:
        """Состояние страницы (сохранённое или дефолтное)."""
        if key is None:
            return dict(self._PAGE_STATE_DEFAULT)
        return dict(self._PAGE_STATE_DEFAULT, **self._page_params.get(key, {}))

    def _save_page_state(self) -> None:
        """Контролы → состояние страницы (только per-page режим): при
        мультивыделении — ко ВСЕМ выбранным страницам (эффекты к выделенным),
        иначе — к странице превью."""
        if self._apply_all_check.isChecked() or self._preview_key is None:
            return
        state = dict(self._filter_panel.current_params())
        state["a4_on"] = self.a4_check.isChecked()
        state["a4_orientation"] = "landscape" if self._a4_landscape.isChecked() else "portrait"
        sel = self.thumbs.selectedItems()
        targets = [it.data(Qt.ItemDataRole.UserRole) for it in sel] if len(sel) > 1 \
            else [self._preview_key]
        for key in targets:
            self._page_params[key] = dict(state)

    def _load_page_state(self) -> None:
        """Состояние текущей страницы → контролы (без emit — guard'ы внутри)."""
        state = self._page_state_for(self._preview_key)
        self._loading_page_state = True
        try:
            self._filter_panel.load_params(state)
            if self.a4_check.isChecked() != bool(state["a4_on"]):
                self.a4_check.setChecked(bool(state["a4_on"]))
            target = self._a4_landscape if state["a4_orientation"] == "landscape" \
                else self._a4_portrait
            if not target.isChecked():
                target.setChecked(True)
        finally:
            self._loading_page_state = False

    def _refresh_preview_params(self) -> None:
        """Контролы → live-превью (фильтры + A4 для изображения)."""
        if self._preview is None or self._preview_key is None:
            return
        self._preview.set_params(self._filter_panel.current_params())
        src = next((s for s in self._sources if s["id"] == self._preview_source_id), None)
        if src is not None and src["kind"] == "image":
            self._preview.set_a4_mode(
                self.a4_check.isChecked(),
                "landscape" if self._a4_landscape.isChecked() else "portrait",
            )

    def _apply_per_page_state_to_preview(self) -> None:
        """per-page: состояние текущей страницы → контролы → превью.

        Нужен в ветках, где страница меняется БЕЗ пересоздания превью
        (set_page в пределах источника): _show_preview сам загружает состояние."""
        if self._apply_all_check.isChecked() or self._preview is None:
            return
        self._load_page_state()
        self._refresh_preview_params()


    def _on_sign_clicked(self) -> None:
        """Визуальная подпись для страницы, открытой в превью (несколько на страницу)."""
        if self._preview is None or self._preview_key is None:
            return
        key = self._preview_key
        current = self._signatures.get(key) or []
        dlg = SignatureDialog(self, current)
        if dlg.exec() != QDialog.Accepted:
            return
        state = dlg.result_state()
        if state is None:
            return
        self._push_undo()
        if state.get("remove_all"):
            self._signatures.pop(key, None)
            self._apply_signature_to_preview()
            return
        if state.get("remove_id") is not None:
            sigs = self._signatures.get(key) or []
            self._signatures[key] = [
                s for s in sigs if int(s["id"]) != int(state["remove_id"])]
            if not self._signatures[key]:
                self._signatures.pop(key, None)
            self._apply_signature_to_preview()
            return
        add = state["add"]
        sigs = self._signatures.setdefault(key, [])
        x0, y0, w = 0.35, max(0.1, 0.72 - 0.18 * len(sigs)), 0.3
        sigs.append({
            "id": self._next_sig_id,
            "image": str(add["image"]),
            "color": None if add["color"] is None else tuple(add["color"]),
            "opacity": float(add["opacity"]),
            "x0": x0, "y0": y0, "w": w,
        })
        self._next_sig_id += 1
        self._apply_signature_to_preview()

    def _apply_signature_to_preview(self) -> None:
        """Подписи текущей страницы превью → overlay'ы (нет состояния — снять)."""
        if self._preview is None or self._preview_key is None:
            return
        sigs = self._signatures.get(self._preview_key) or []
        items = []
        for st in sigs:
            try:
                img = signing.prepare_signature(
                    st["image"], st["color"], st["opacity"])
            except PdfStudioError as exc:
                common.show_error(self, exc.message, exc.file)
                return
            items.append({
                "id": st["id"], "pixmap": image_to_rgba_pixmap(img),
                "x0": st["x0"], "y0": st["y0"], "w": st["w"],
            })
        self._preview.set_signatures(items)

    def _on_signature_moved(self, sig_id: int, x0: float, y0: float, w: float) -> None:
        """Перетаскивание/масштаб подписи на превью → состояние страницы."""
        key = self._preview_key
        if key is None or key not in self._signatures:
            return
        for st in self._signatures[key]:
            if int(st["id"]) == int(sig_id):
                st["x0"], st["y0"], st["w"] = x0, y0, w
                return


    def _on_watermark_clicked(self) -> None:
        """Водяной знака ко всему документу — модалка; результат в self._watermark."""
        if self._watermark_dlg is None:
            self._watermark_dlg = WatermarkDialog(self)
        if self._watermark_dlg.exec() != QDialog.Accepted:
            return
        state = self._watermark_dlg.result_state()
        if state is not None:
            self._push_undo()
            self._watermark = state
            self._set_status(tr("pages.watermark_tooltip"))
            self._sync_preview_overlays()

    def _on_numbering_clicked(self) -> None:
        """Нумерация страниц всего документа — модалка; результат в self._numbering."""
        if self._numbering_dlg is None:
            self._numbering_dlg = PageNumberDialog(self)
        if self._numbering_dlg.exec() != QDialog.Accepted:
            return
        state = self._numbering_dlg.result_state()
        if state is not None:
            self._push_undo()
            self._numbering = state
            self._set_status(tr("pages.page_number_tooltip"))
            self._sync_preview_overlays()

    def _on_apply_all_toggled(self, _checked: bool) -> None:
        """Выкл «Применить для всех страниц» — панель показывает состояние
        текущей страницы; включил — глобальные параметры (текущие контролы)."""
        if not self._apply_all_check.isChecked():
            self._load_page_state()
        self._refresh_preview_params()

    def _on_a4_changed(self) -> None:
        """Смена A4/ориентации: пер-page — сохранить в страницу, live-превью."""
        if self._loading_page_state:
            return
        self._save_page_state()
        if self._preview is None or self._preview_key is None:
            return
        src = next((s for s in self._sources if s["id"] == self._preview_source_id), None)
        if src is not None and src["kind"] == "image":
            self._preview.set_a4_mode(
                self.a4_check.isChecked(),
                "landscape" if self._a4_landscape.isChecked() else "portrait",
            )

    def _on_filter_params_changed(self, params: Dict[str, object]) -> None:
        """Панель фильтров → live-превью (панель вне PreviewWidget);
        per-page — сохранить в текущую страницу."""
        if self._preview is not None:
            self._preview.set_params(params)
        self._save_page_state()

    @staticmethod
    def _is_default_filters(fkey: Tuple) -> bool:
        """fkey = (grayscale, brightness, contrast, saturation, sharpness)."""
        return (not fkey[0] and fkey[1] == 1.0 and fkey[2] == 1.0
                and fkey[3] == 1.0 and fkey[4] == 1.0)

    def _filter_params(self) -> Optional[Dict[str, object]]:
        """Параметры фильтров для pipeline сохранения (GUI-поток).

        Источник — панель фильтров FilterPanel (всегда видима), а не PreviewWidget.
        None — превью нет или все параметры по умолчанию (1.0×4,
        ЧБ выкл): шаг apply_filters пропускается, чтобы не перекодировать PDF без
        необходимости. Область применения — ВСЕ страницы результата (apply-all).
        """
        if self._preview is None:
            return None
        params = dict(self._filter_panel.current_params())
        fkey = (params["grayscale"], params["brightness"], params["contrast"],
                params["saturation"], params["sharpness"])
        if self._is_default_filters(fkey):
            return None
        return params

    @staticmethod
    def _page_to_qpixmap(page) -> QPixmap:
        """fitz.Pixmap или PIL.Image → QPixmap (только GUI-поток)."""
        if isinstance(page, Image.Image):
            return image_to_pixmap(page)
        img = pixmap_to_image(page)
        qimg = QImage(img.tobytes(), img.width, img.height, img.width * 3,
                      QImage.Format.Format_RGB888)
        return QPixmap.fromImage(qimg.copy())

    def _set_item_pixmap(self, item: QListWidgetItem, pixmap: QPixmap) -> None:
        item.setIcon(QIcon(pixmap))
        self.thumbs.viewport().update()

    def _result_word(self, n: int) -> str:
        return plural(n, tr("page.one"), tr("page.few"), tr("page.many"))


    def _rotate_preview(self, delta: int = 90) -> None:
        """Поворот ВЫДЕЛЕННЫХ страниц (при мультивыделении — все), иначе страницы
        в превью. Миниатюры обновляются независимо от превью; без выделения и без
        превью поворачивать нечего (кнопки просто молчат).
        """
        sel = self.thumbs.selectedItems()
        keys = [it.data(Qt.ItemDataRole.UserRole) for it in sel] if len(sel) > 1 else []
        if not keys:
            key = self._preview_key
            if key is None:
                return
            keys = [key]
        self._push_undo()
        for key in keys:
            self._angles[key] = (self._angles.get(key, 0) + delta) % 360
            item = self._item_by(key)
            base = self._base_pixmaps.get(key)
            if item is not None and base is not None:
                rotated = base.transformed(
                    QTransform().rotate(self._angles[key]),
                    Qt.TransformationMode.SmoothTransformation,
                )
                self._set_item_pixmap(item, _cell_pixmap(rotated))
        if self._preview is not None and self._preview_key is not None:
            self._preview.set_rotation(self._angles.get(self._preview_key, 0))

    def _delete_selected(self) -> None:
        if self.files.hasFocus():
            sel = self.files.selectedItems()
            if not sel:
                return
            for item in sel:
                self.files.remove_path(item.data(Qt.ItemDataRole.UserRole))
            return
        items = self.thumbs.selectedItems()
        if not items and self._preview_key is not None:
            item = self._item_by(self._preview_key)
            if item is None:
                return
            items = [item]
        if items:
            self._push_undo()
        for item in items:
            key = item.data(Qt.ItemDataRole.UserRole)
            self.thumbs.takeItem(self.thumbs.row(item))
            self._angles.pop(key, None)
            self._page_params.pop(key, None)
            self._signatures.pop(key, None)
        if self._preview_key is not None and self._preview_position() < 0:
            self._after_preview_page_removed()
        else:
            self._update_page_label()
        self._sync_selection_to_preview()
        self._sync_preview_overlays()

    def _after_preview_page_removed(self) -> None:
        """Страница превью удалена/исчезла: первая миниатюра или пустое состояние."""
        if self.thumbs.count() == 0:
            self._teardown_preview()
            return
        item = self.thumbs.item(0)
        key = item.data(Qt.ItemDataRole.UserRole)
        source_id, num = key
        src = next((s for s in self._sources if s["id"] == source_id), None)
        if src is not None and (src["kind"] == "image" or src.get("pdf_path")):
            self._show_preview(src, page_num=num)
        else:
            self._teardown_preview()

    def _item_by(self, key: Tuple[int, int]) -> Optional[QListWidgetItem]:
        for i in range(self.thumbs.count()):
            if self.thumbs.item(i).data(Qt.ItemDataRole.UserRole) == key:
                return self.thumbs.item(i)
        return None


    def _on_start_clicked(self) -> None:
        if self._worker is not None:
            return
        try:
            paths = self.files.paths()
            if not paths:
                common.show_error(self, tr("err.no_files"))
                return
            bad = [
                p for p in paths
                if not _is_pdf_path(p)
                and not doc_convert.is_document(p)
                and not _is_image_path(p)
            ]
            if bad:
                names = ", ".join(Path(p).name for p in bad)
                common.show_error(self, tr("err.unsupported_files_pages").format(files=names))
                return
            self._start()
        except PdfStudioError as exc:
            common.show_error(self, exc.message, exc.file or "")

    def _collect_save_state(self) -> Optional[Dict[str, object]]:
        """Валидация источников + сбор состояния пайплайна (общие для сохранения
        и печати). None — ошибка показана пользователю."""
        paths = self.files.paths()
        if not paths or self.thumbs.count() == 0:
            common.show_error(self, tr("err.no_files"))
            return None
        pending = [s for s in self._sources if not s["loaded"] and not s["failed"]]
        if self._worker is not None or pending:
            common.show_error(self, tr("pages.thumbs_loading"))
            return None
        covered = {s["path"] for s in self._sources}
        uncovered = [p for p in paths if p not in covered]
        if uncovered:
            names = ", ".join(Path(p).name for p in uncovered)
            common.show_error(self, tr("err.unsupported_files_pages").format(files=names))
            return None
        failed = [s for s in self._sources if s["failed"]]
        if failed:
            names = ", ".join(Path(s["path"]).name for s in failed)
            common.show_error(self, tr("pages.source_failed").format(files=names))
            return None
        loaded = [s for s in self._sources if s["loaded"]]
        cb = self._cached_password_cb([s["pdf_path"] for s in loaded if s["kind"] != "image"])
        if cb is None:
            return None
        per_page = not self._apply_all_check.isChecked()
        filter_params = None if per_page else self._filter_params()
        a4 = self.a4_check.isChecked()
        a4_orientation = "landscape" if self._a4_landscape.isChecked() else "portrait"
        offsets: Dict[int, int] = {}
        pos = 1
        for s in loaded:
            offsets[s["id"]] = pos
            pos += s["pages"]
        pairs = [self.thumbs.item(i).data(Qt.ItemDataRole.UserRole)
                 for i in range(self.thumbs.count())]
        order_list = [offsets[sid] + num - 1 for sid, num in pairs]
        pos_of_pair = {pair: idx + 1 for idx, pair in enumerate(pairs)}
        pages_map = {
            pos_of_pair[key]: angle
            for key, angle in self._angles.items()
            if angle and key in pos_of_pair
        }
        page_groups: Dict[Tuple, List[int]] = {}
        if per_page:
            for idx, key in enumerate(pairs):
                st = self._page_state_for(key)
                fkey = (st["grayscale"], st["brightness"], st["contrast"],
                        st["saturation"], st["sharpness"])
                if not self._is_default_filters(fkey):
                    page_groups.setdefault(fkey, []).append(idx + 1)
        signatures_map = {
            pos_of_pair[key]: [
                {"image": s["image"], "color": s["color"], "opacity": s["opacity"],
                 "x0": s["x0"], "y0": s["y0"], "w": s["w"]}
                for s in sigs
            ]
            for key, sigs in self._signatures.items()
            if key in pos_of_pair
        }
        return {
            "loaded": loaded, "cb": cb, "per_page": per_page,
            "filter_params": filter_params, "a4": a4,
            "a4_orientation": a4_orientation, "order_list": order_list,
            "pages_map": pages_map, "page_groups": page_groups,
            "signatures_map": signatures_map,
            "watermark": self._watermark, "numbering": self._numbering,
        }

    def _make_save_job(self, out: str, state: Dict[str, object]):
        """Пайплайн «источники → итоговый PDF на out» (merge/select/rotate/фильтры);
        job для worker'а — вызывается в фоновом потоке."""
        loaded = state["loaded"]
        cb = state["cb"]
        per_page = bool(state["per_page"])
        filter_params = state["filter_params"]
        a4 = bool(state["a4"])
        a4_orientation = str(state["a4_orientation"])
        order_list = state["order_list"]
        pages_map = state["pages_map"]
        page_groups = state["page_groups"]
        signatures_map = state["signatures_map"]
        watermark = state.get("watermark")
        numbering = state.get("numbering")

        def _a4_for(key: Tuple[int, int]) -> Tuple[bool, str]:
            """A4 для изображения: глобальный (apply-all) или своей страницы."""
            if not per_page:
                return a4, a4_orientation
            st = self._page_state_for(key)
            return bool(st["a4_on"]), str(st["a4_orientation"])

        def _save(out=out, loaded=loaded, order_list=order_list, pages_map=pages_map,
                  filter_params=filter_params, page_groups=page_groups,
                  signatures_map=signatures_map, watermark=watermark,
                  numbering=numbering):
            conv = common.conv_dir()
            source_pdfs: List[str] = []
            for s in loaded:
                if s["kind"] == "image":
                    img_pdf = conv / "img-{}.pdf".format(s["id"])
                    a4_s, a4_o = _a4_for((s["id"], 1))
                    image_ops.images_to_pdf(
                        [s["path"]], img_pdf, page_format="a4" if a4_s else None,
                        orientation=a4_o if a4_s else None)
                    source_pdfs.append(str(img_pdf))
                else:
                    source_pdfs.append(s["pdf_path"])
            merged = conv / "pages-merged.pdf"
            pdf_ops.merge(source_pdfs, merged, ask_password=cb)
            tmp = Path(out).with_suffix(".tmp.pdf")
            rotated = conv / "pages-rotated.pdf"
            filtered_all = conv / "pages-filtered.pdf"
            watermarked = conv / "pages-watermarked.pdf"
            numbered = conv / "pages-numbered.pdf"
            current = tmp
            try:
                pdf_ops.select_pages(merged, order_list, tmp)
                pdf_ops.rotate(tmp, pages_map, rotated)
                current = rotated
                if filter_params is not None:
                    image_ops.apply_filters(current, filtered_all, **filter_params)
                    current.unlink()
                    current = filtered_all
                elif page_groups:
                    for i, (fkey, positions) in enumerate(
                            sorted(page_groups.items())):
                        nxt = conv / "pages-filtered-{}.pdf".format(i)
                        image_ops.apply_filters(
                            current, nxt, pages=positions,
                            grayscale=fkey[0], brightness=fkey[1],
                            contrast=fkey[2], saturation=fkey[3],
                             sharpness=fkey[4])
                        if current is not rotated:
                            current.unlink()
                        current = nxt
                if watermark is not None:
                    overlay.add_watermark(current, watermarked, watermark)
                    _swap_intermediate(current, out, watermarked)
                    current = watermarked
                if numbering is not None:
                    overlay.add_page_numbers(current, numbered, numbering)
                    _swap_intermediate(current, out, numbered)
                    current = numbered
            finally:
                if tmp.exists():
                    tmp.unlink()
                if current != out:
                    _move_result(current, out)
                for p in (rotated, filtered_all, watermarked, numbered):
                    if p.exists():
                        p.unlink()
            if signatures_map:
                signed = conv / "pages-signed.pdf"
                signing.apply_signatures(out, signed, signatures_map, workdir=conv)
                _move_result(signed, out)
                if merged.exists():
                    merged.unlink()
            return out

        return _save

    def _start(self) -> None:
        if self._worker is not None:
            return
        state = self._collect_save_state()
        if state is None:
            return
        paths = self.files.paths()
        out = common.pick_output_file(
            self, suggested=common.suggested_name("pdf", paths[0] if paths else None),
            start_dir=str(Path(paths[0]).parent) if paths else None)
        if not out:
            return
        self.run_operation(
            self._make_save_job(out, state), (), None, name=tr("tiles.pages.title"))


    def _start_printer_loading(self) -> None:
        """Первый показ страницы — запросить список принтеров (CUPS); пустой
        список оставляет кнопку «Печать» неактивной."""
        if self._printers_loaded_once or self._printer_worker is not None:
            return
        self._load_printers()

    def _load_printers(self) -> None:
        """Принтеры системы (CUPS) — в worker-потоке, как сканеры."""
        self._printer_gen += 1
        gen = self._printer_gen
        worker = OperationWorker(
            core_print.list_printers, (), None, name="список принтеров")
        worker.signals.finished_ok.connect(
            lambda res, g=gen: self._on_printers_listed(g, res))
        worker.signals.failed.connect(
            lambda *a, g=gen: self._on_printers_listed(g, []))
        self._printer_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_printers_listed(self, gen: int, printers: List[str]) -> None:
        if gen != self._printer_gen:
            return
        self._printer_worker = None
        self._printers_loaded_once = True
        current = self._printer_combo.currentData() or ""
        self._printer_combo.blockSignals(True)
        self._printer_combo.clear()
        for p in printers:
            self._printer_combo.addItem(p, p)
        idx = self._printer_combo.findData(current)
        self._printer_combo.setCurrentIndex(idx if idx >= 0 else (0 if printers else -1))
        self._printer_combo.blockSignals(False)
        self._print_btn.setEnabled(bool(printers))

    def _direct_print_printer(self, printers: List[str]) -> str:
        """Принтер для немедленной печати (print_default="direct"): print_printer
        из настроек, если непустой и есть в списке страницы (сравнение как в
        core.printing — регистр/пробелы-подчёркивания); иначе — текущий выбор
        комбо."""
        want = str(core_config.get_setting("print_printer", "") or "")
        if want:
            norm = {core_print.norm_printer_name(p): p for p in printers}
            hit = norm.get(core_print.norm_printer_name(want))
            if hit is not None:
                return hit
        return str(self._printer_combo.currentData() or "")

    def _on_print_clicked(self) -> None:
        """Страницы (с фильтрами/поворотом/A4 как при сохранении) → PDF → на
        выбранный принтер; параметры — из модалки PrintDialog, либо печать сразу
        с параметрами по умолчанию (print_default="direct")."""
        if self._worker is not None:
            return
        state = self._collect_save_state()
        if state is None:
            return
        direct = core_config.get_setting("print_default", "dialog") == "direct"
        printer = ""
        if direct:
            printers = [self._printer_combo.itemData(i)
                        for i in range(self._printer_combo.count())]
            printers = [str(p) for p in printers if p is not None]
            printer = self._direct_print_printer(printers)
            if not printer:
                self._printers_loaded_once = False
                self._start_printer_loading()
                return
        else:
            printer = str(self._printer_combo.currentData() or "")
        if not printer:
            common.show_error(self, tr("print.no_printers"))
            return
        chosen: Dict[str, object] = {"options": {}, "copies": 1, "page_ranges": ""}
        if not direct:
            from .print_dialog import PrintDialog
            dlg = PrintDialog(self, printer)
            if dlg.exec() != QDialog.Accepted:
                return
            chosen = dlg.options()
        out = common.conv_dir() / "print-{}.pdf".format(int(time.time() * 1000))

        def _job(out=str(out), printer=printer, options=chosen["options"],
                 copies=int(chosen["copies"]), page_ranges=str(chosen["page_ranges"]),
                 build=self._make_save_job(str(out), state)):
            build()
            core_print.print_pdf_options(
                out, printer, options=options, copies=copies, page_ranges=page_ranges)
            return printer

        worker = self.run_operation(_job, (), None, name=tr("tiles.pages.title"))
        if worker is not None:
            worker.signals.finished_ok.disconnect(self._on_done)
            worker.signals.failed.disconnect(self._on_failed)
            worker.signals.finished_ok.connect(
                lambda result: (self._reset_ui(),
                                self._set_status(
                                    tr("print.done").format(printer=result))))
            worker.signals.failed.connect(
                lambda msg, f: (self._reset_ui(), common.show_error(self, msg, f)))


class Pdf2ImgPage(OperationPage):
    def __init__(self, parent=None) -> None:
        super().__init__("tiles.pdf2img.title", multi_files=False, parent=parent)
        self._viewer.error_occurred.connect(
            lambda msg, f: common.show_error(self, msg, f))
        self.files.files_changed.connect(self._sync_viewer)

    def _build_params(self, layout: QVBoxLayout) -> None:
        row1 = QHBoxLayout()
        self._fmt_combo = _DownCombo()
        self._fmt_combo.addItems(["PNG", "JPEG"])
        row1.addWidget(QLabel(tr("pdf2img.format")))
        row1.addWidget(self._fmt_combo)
        layout.addLayout(row1)

        self._pages_edit = QLineEdit()
        self._pages_edit.setPlaceholderText("all / 1-3,5")
        layout.addWidget(QLabel(tr("pdf2img.pages")))
        layout.addWidget(self._pages_edit)

        row2 = QHBoxLayout()
        self._dpi_spin = QSpinBox()
        self._dpi_spin.setRange(72, 600)
        self._dpi_spin.setValue(150)
        row2.addWidget(QLabel(tr("pdf2img.dpi")))
        row2.addWidget(self._dpi_spin)
        layout.addLayout(row2)
        self._viewer = PageViewer(self, empty_text=tr("pdf2img.viewer_empty"))
        layout.addWidget(self._viewer, 1)

    def capture_params(self) -> Dict:
        return {
            "fmt": self._fmt_combo.currentText(),
            "pages": self._pages_edit.text(),
            "dpi": self._dpi_spin.value(),
        }

    def restore_params(self, params: Dict) -> None:
        idx = self._fmt_combo.findText(params.get("fmt", "PNG"))
        if idx >= 0:
            self._fmt_combo.setCurrentIndex(idx)
        self._pages_edit.setText(params.get("pages", ""))
        self._dpi_spin.setValue(int(params.get("dpi", 150)))

    def _sync_viewer(self) -> None:
        """Просмотр страниц PDF: один файл (single_pdf_widget)."""
        paths = self.files.paths()
        pdfs = [p for p in paths if _is_pdf_path(p)]
        if not pdfs:
            self._viewer.clear()
            return
        cb = self._cached_password_cb(pdfs)
        if cb is None:
            return
        self._viewer.set_sources([(pdfs[0], "pdf", cb(pdfs[0]) or None)])

    def _start(self) -> None:
        paths = self.files.paths()
        if not paths:
            common.show_error(self, tr("err.no_files"))
            return
        src = paths[0]
        cb = self._cached_password_cb([src])
        if cb is None:
            return
        text = self._pages_edit.text().strip().lower()
        pages = None if (not text or text == "all") else parse_ranges(self._pages_edit.text())
        out_dir = common.pick_output_dir(self)
        if not out_dir:
            return
        fmt = "jpeg" if self._fmt_combo.currentText().upper() == "JPEG" else "png"
        self.run_operation(
            render.pdf_to_images, (src, out_dir),
            {"fmt": fmt, "pages": pages, "dpi": self._dpi_spin.value(), "ask_password": cb},
            name=tr("tiles.pdf2img.title"),
        )


class CompressPage(OperationPage):
    def __init__(self, parent=None) -> None:
        super().__init__("tiles.compress.title", multi_files=False, parent=parent)

    def _build_params(self, layout: QVBoxLayout) -> None:
        self._mode_group = QButtonGroup(self)
        self._rb_fast = QPushButton(tr("compress.mode_fast"))
        self._rb_fast.setCheckable(True)
        self._rb_fast.setChecked(True)
        self._rb_deep = QPushButton(tr("compress.mode_deep"))
        self._rb_deep.setCheckable(True)
        if not core_compress.ghostscript_available():
            self._rb_deep.setEnabled(False)
            hint = QLabel(tr("compress.gs_missing"))
            hint.setStyleSheet("color: %s;" % common.hint_color())
            layout.addWidget(hint)
        self._mode_group.addButton(self._rb_fast, 0)
        self._mode_group.addButton(self._rb_deep, 1)

        row = QHBoxLayout()
        row.addWidget(self._rb_fast)
        row.addWidget(self._rb_deep)
        layout.addLayout(row)

        self._dpi_spin = QSpinBox()
        self._dpi_spin.setRange(72, 300)
        self._dpi_spin.setValue(150)
        self._quality_spin = QSpinBox()
        self._quality_spin.setRange(10, 95)
        self._quality_spin.setValue(80)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel(tr("compress.dpi")))
        row1.addWidget(self._dpi_spin)
        layout.addLayout(row1)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel(tr("compress.quality")))
        row2.addWidget(self._quality_spin)
        layout.addLayout(row2)
        layout.addStretch(1)

    def capture_params(self) -> Dict:
        return {
            "mode": "deep" if self._rb_deep.isChecked() else "fast",
            "dpi": self._dpi_spin.value(),
            "quality": self._quality_spin.value(),
        }

    def restore_params(self, params: Dict) -> None:
        deep = params.get("mode") == "deep"
        self._rb_deep.setChecked(deep)
        self._rb_fast.setChecked(not deep)
        self._dpi_spin.setValue(int(params.get("dpi", 150)))
        self._quality_spin.setValue(int(params.get("quality", 80)))

    def _start(self) -> None:
        paths = self.files.paths()
        if not paths:
            common.show_error(self, tr("err.no_files"))
            return
        src = paths[0]
        cb = self._cached_password_cb([src])
        if cb is None:
            return
        out = common.pick_output_file(self, suggested=common.suggested_name("pdf", src))
        if not out:
            return
        mode = "deep" if self._rb_deep.isChecked() else "fast"
        self.run_operation(
            core_compress.compress, (src, out),
            {"mode": mode, "dpi": self._dpi_spin.value(), "jpeg_quality": self._quality_spin.value()},
            name=tr("tiles.compress.title"),
        )


class PasswordPage(OperationPage):
    def __init__(self, parent=None) -> None:
        super().__init__("tiles.password.title", multi_files=False, parent=parent)

    def _build_params(self, layout: QVBoxLayout) -> None:
        self._mode_group = QButtonGroup(self)
        self._rb_set = QPushButton(tr("password.set"))
        self._rb_set.setCheckable(True)
        self._rb_set.setChecked(True)
        self._rb_remove = QPushButton(tr("password.remove"))
        self._rb_remove.setCheckable(True)
        self._mode_group.addButton(self._rb_set, 0)
        self._mode_group.addButton(self._rb_remove, 1)

        row = QHBoxLayout()
        row.addWidget(self._rb_set)
        row.addWidget(self._rb_remove)
        layout.addLayout(row)

        self._user_edit = QLineEdit()
        self._user_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._owner_edit = QLineEdit()
        self._owner_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._known_edit = QLineEdit()
        self._known_edit.setEchoMode(QLineEdit.EchoMode.Password)

        layout.addWidget(QLabel(tr("password.user")))
        layout.addWidget(self._user_edit)
        layout.addWidget(QLabel(tr("password.owner")))
        layout.addWidget(self._owner_edit)
        self._known_row = QHBoxLayout()
        self._known_row.addWidget(QLabel(tr("password.known")))
        self._known_row.addWidget(self._known_edit)
        layout.addLayout(self._known_row)

        def _sync(_checked: bool) -> None:
            is_set = self._rb_set.isChecked()
            self._user_edit.setEnabled(is_set)
            self._owner_edit.setEnabled(is_set)
            self._known_row.itemAt(0).widget().setEnabled(not is_set)
            self._known_edit.setEnabled(not is_set)

        self._rb_set.toggled.connect(_sync)
        _sync(True)
        layout.addStretch(1)

    def capture_params(self) -> Dict:
        return {
            "mode": "set" if self._rb_set.isChecked() else "remove",
            "user": self._user_edit.text(),
            "owner": self._owner_edit.text(),
            "known": self._known_edit.text(),
        }

    def restore_params(self, params: Dict) -> None:
        is_set = params.get("mode", "set") == "set"
        self._rb_set.setChecked(is_set)
        self._rb_remove.setChecked(not is_set)
        self._user_edit.setText(params.get("user", ""))
        self._owner_edit.setText(params.get("owner", ""))
        self._known_edit.setText(params.get("known", ""))

    def _start(self) -> None:
        paths = self.files.paths()
        if not paths:
            common.show_error(self, tr("err.no_files"))
            return
        src = paths[0]
        cb = self._cached_password_cb([src])
        if cb is None:
            return
        out = common.pick_output_file(self, suggested=common.suggested_name("pdf", src))
        if not out:
            return
        if self._rb_set.isChecked():
            user_pwd = self._user_edit.text()
            owner_pwd = self._owner_edit.text() or None
            if not user_pwd and not owner_pwd:
                common.show_error(self, tr("err.no_password"))
                return
            self.run_operation(
                pdf_ops.set_password, (src, out),
                {"user_password": user_pwd, "owner_password": owner_pwd, "ask_password": cb},
                name=tr("tiles.password.title"),
            )
        else:
            self.run_operation(
                pdf_ops.unlock, (src, out),
                {"password": self._known_edit.text(), "ask_password": cb},
                name=tr("tiles.password.title"),
            )


class OcrPage(OperationPage):
    """«Распознавание текста»: PDF/изображения → .txt.

    Tesseract вызывается внешним процессом (core.ocr); языки — русский и/или
    английский (чекбоксы, по умолчанию оба). Входы — только PDF и изображения
    (документы не поддерживаются: recognize работает с рендером страниц PDF и
    сырыми пикселями изображений). Страницы PDF рендерятся 300 dpi; результат —
    один .txt с заголовками страниц.
    """

    accepts_documents = False
    accepts_images = True

    def __init__(self, parent=None) -> None:
        super().__init__("tiles.ocr.title", multi_files=True, parent=parent)
        self._viewer.error_occurred.connect(
            lambda msg, f: common.show_error(self, msg, f))
        self.files.files_changed.connect(self._sync_viewer)

    def file_filter(self) -> str:
        return _pdf_img_filter()

    def _files_row_extras(self, row: QHBoxLayout) -> None:
        self._lang_rus = QCheckBox(tr("ocr.lang_rus"))
        self._lang_rus.setChecked(True)
        self._lang_eng = QCheckBox(tr("ocr.lang_eng"))
        self._lang_eng.setChecked(True)
        row.addWidget(self._lang_rus)
        row.addWidget(self._lang_eng)

    def capture_params(self) -> Dict:
        return {"rus": self._lang_rus.isChecked(), "eng": self._lang_eng.isChecked()}

    def restore_params(self, params: Dict) -> None:
        self._lang_rus.setChecked(bool(params.get("rus", True)))
        self._lang_eng.setChecked(bool(params.get("eng", True)))

    def _build_params(self, layout: QVBoxLayout) -> None:
        self._viewer = PageViewer(self, empty_text=tr("ocr.viewer_empty"))
        layout.addWidget(self._viewer, 1)

    def _build_action_row(self, action_row: QHBoxLayout) -> None:
        self.start_btn.setText(tr("ocr.save_btn"))
        self.start_btn.setIcon(common.action_icon("search"))
        super()._build_action_row(action_row)

    def _sync_viewer(self) -> None:
        """Просмотр исходных файлов: страницы всех PDF + изображения."""
        paths = self.files.paths()
        if not paths:
            self._viewer.clear()
            return
        cb = self._cached_password_cb(
            [p for p in paths if _is_pdf_path(p)])
        if cb is None:
            return
        sources = []
        for p in paths:
            kind = "pdf" if _is_pdf_path(p) else "image"
            sources.append((p, kind, cb(p) or None))
        self._viewer.set_sources(sources)

    def _langs(self) -> List[str]:
        langs = []
        if self._lang_rus.isChecked():
            langs.append("rus")
        if self._lang_eng.isChecked():
            langs.append("eng")
        return langs

    def _start(self) -> None:
        paths = self.files.paths()
        if not paths:
            common.show_error(self, tr("err.no_files"))
            return
        langs = self._langs()
        if not langs:
            common.show_error(self, tr("ocr.no_langs"))
            return
        if not core_ocr.tesseract_available():
            common.show_error(self, tr("ocr.missing"))
            return
        out = common.pick_output_file(self,
                                      suggested=common.suggested_name("", paths[0]),
                                      file_filter=tr("ocr.out_filter"))
        if not out:
            return
        fmt = Path(out).suffix.lower().lstrip(".")
        if fmt not in ("txt", "pdf", "doc", "docx", "odt"):
            if fmt:
                fmt = "txt"
            else:
                out = str(Path(out) + ".txt")
                fmt = "txt"

        def _job(paths=paths, langs=langs, out=out, fmt=fmt):
            if fmt == "pdf":
                produced = core_ocr.recognize_searchable_pdf(paths, langs)
                shutil.move(str(produced), out)
                return out
            text = core_ocr.recognize(paths, langs)
            if fmt in ("doc", "docx", "odt"):
                tmp_txt = Path(tempfile.mkstemp(prefix="pdfse-ocr-", suffix=".txt")[1])
                try:
                    tmp_txt.write_text(text, encoding="utf-8")
                    doc_convert.convert_format(tmp_txt, out, fmt)
                finally:
                    tmp_txt.unlink(missing_ok=True)
                return out
            Path(out).write_text(text, encoding="utf-8")
            return out

        self.run_operation(_job, (), None, name=tr("tiles.ocr.title"))


_SCAN_DEFAULT_DPI = (75, 150, 300, 600)




TILES: List[Tuple[str, str, str]] = [
    ("pages", "tiles.pages.title", "tiles.pages.desc"),
    ("ocr", "tiles.ocr.title", "tiles.ocr.desc"),
    ("pdf2img", "tiles.pdf2img.title", "tiles.pdf2img.desc"),
    ("compress", "tiles.compress.title", "tiles.compress.desc"),
    ("password", "tiles.password.title", "tiles.password.desc"),
    ("settings", "tiles.settings.title", "tiles.settings.desc"),
]

_PAGE_FACTORIES: Dict[str, Callable[..., QWidget]] = {
    "pages": PagesPage,
    "pdf2img": Pdf2ImgPage,
    "compress": CompressPage,
    "password": PasswordPage,
    "ocr": OcrPage,
    "settings": SettingsPage,
}


def _tile_stylesheet(palette: QPalette) -> str:
    """Стили плитки стартового экрана: палитро-зависимые — светлая тема без
    изменений, тёмная — тёмные карточки (текст берёт цвет Text из палитры)."""
    if _is_dark_palette(palette):
        return (
            "_Tile { background: #3f454d; border: 1px solid #5a626c; border-radius: 8px; }"
            "_Tile:hover { background: #4a515b; border: 1px solid #74a9e0; }"
        )
    return (
        "_Tile { background: #f5f6f8; border: 1px solid #cfd4da; border-radius: 8px; }"
        "_Tile:hover { background: #eaf1fa; border: 1px solid #4a90d9; }"
    )


class _Tile(QFrame):
    """Плитка стартового экрана: иконка + заголовок + описание с переносом строк.

    QPushButton обрезал длинное описание (перенос в нём невозможен) — текст
    должен целиком помещаться в поле плитки при любой ширине окна.
    """

    clicked = Signal()

    def __init__(self, title: str, desc: str, icon_path: Optional[Path] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        icon_pixmap = QPixmap(str(icon_path)) if icon_path is not None else QPixmap()
        has_icon = icon_path is not None and Path(icon_path).is_file() \
            and not icon_pixmap.isNull()
        self.setMinimumSize(240, 170 if has_icon else 110)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(_tile_stylesheet(self.palette()))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        if has_icon:
            il = QLabel()
            il.setObjectName("tile_icon")
            il.setAlignment(Qt.AlignmentFlag.AlignCenter)
            il.setPixmap(icon_pixmap.scaled(48, 48, Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation))
            lay.addWidget(il)
        t = QLabel(title)
        t.setObjectName("tile_title")
        f = QFont(t.font())
        f.setBold(True)
        t.setFont(f)
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        d = QLabel(desc)
        d.setObjectName("tile_desc")
        d.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
        d.setWordWrap(True)
        lay.addWidget(t)
        lay.addStretch(1)
        lay.addWidget(d)
        lay.addStretch(1)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()


class MainWindow(QMainWindow):
    """Главное окно: стартовый экран с плитками + страницы операций."""

    def __init__(self, initial_files: Optional[List[str]] = None,
                 restore_state: Optional[Dict] = None,
                 initial_page: Optional[str] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("app.name"))
        self.setWindowIcon(common.app_icon())
        self.resize(1024, 720)
        self.setAcceptDrops(True)
        app = QApplication.instance()
        if app is not None and not isinstance(app.style(), _NoFillFocusStyle):
            app.setStyle(_NoFillFocusStyle(app.style()))
        self._version_label = QLabel(tr("app.version").format(version=__version__))
        self.statusBar().addPermanentWidget(self._version_label)
        self._repo_link = QLabel(
            '<a href="{url}">{text}</a>'.format(url=REPO_URL, text=tr("app.copyright")))
        self._repo_link.setTextFormat(Qt.TextFormat.RichText)
        self._repo_link.setOpenExternalLinks(True)
        self._repo_link.setParent(self.statusBar())
        self.statusBar().installEventFilter(self)
        QTimer.singleShot(0, self._center_repo_link)

        self._stack = QStackedWidget()
        self.setCentralWidget(self._stack)

        self._pages: Dict[str, QWidget] = {}
        self._last_op_key: Optional[str] = None
        self._stack.addWidget(self._build_start_screen())
        for key, _title_key, _desc_key in TILES:
            page = _PAGE_FACTORIES[key](parent=self)
            page.back_requested.connect(self.show_start)
            self._pages[key] = page
            self._stack.addWidget(page)

        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._esc_shortcut.activated.connect(self.show_start)

        for page in self._pages.values():
            area = getattr(page, "files", None)
            if isinstance(area, common.DropArea):
                area.files_changed.connect(
                    lambda p=page: self._register_recent_files(p))
                area.files_changed.connect(self._refresh_recent_section)

        if initial_files:
            self.open_operation("pages")
            self._pages["pages"].files.add_paths(initial_files)
        elif restore_state is not None:
            self._apply_restore_state(restore_state)
        elif initial_page in self._pages:
            self.open_operation(initial_page)

    def closeEvent(self, event) -> None:
        """Запомнить открытую страницу для следующего запуска (remember_state).

        '' на стартовом экране — восстанавливать нечего. Ключ "last_page" —
        additive (вне DEFAULTS, load_config сохраняет неизвестные ключи)."""
        try:
            if core_config.get_setting("remember_state", True):
                core_config.set_setting("last_page", self._current_page_key() or "")
        except OSError:
            log.warning("last_page save failed", exc_info=True)
        super().closeEvent(event)

    def recreate(self, apply_state: bool = True) -> Optional["MainWindow"]:
        """Пересоздать окно с переносом состояния (страница, файлы, параметры).

        None — отказ: выполняется операция или грузятся опции принтера
        (сигналы worker'ов связаны со старыми виджетами, их разрушение на лету
        роняет приложение). Новое окно показывается ДО скрытия старого:
        quitOnLastWindowClosed завершит приложение, если на миг не останется
        ни одного видимого окна."""
        for page in self._pages.values():
            if getattr(page, "_worker", None) is not None:
                log.info("window recreate skipped: operation in progress")
                return None
            if getattr(page, "_printer_worker", None) is not None:
                log.info("window recreate skipped: printer options loading")
                return None
        state = self._capture_state() if apply_state else None
        new_win = MainWindow(restore_state=state)
        new_win.show()
        self.hide()
        self.deleteLater()
        return new_win

    def apply_theme_and_recreate(self, mode: str) -> Optional["MainWindow"]:
        """Применить тему к приложению и пересоздать окно (палитро-зависимые
        стили — плитки/изометрия — строятся при создании виджетов).

        Отказ (worker'ы в пути) — тема применена, старое окно перекрашено
        палитрой, но переукраска отложенного контента — после пересоздания."""
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, mode)
        return self.recreate(apply_state=True)


    def _build_start_screen(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        icon_label = common.app_icon_label(96)
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(icon_label)
        title = QLabel(tr("start.title"))
        font = QFont(title.font())
        font.setPointSize(font.pointSize() + 10)
        title.setFont(font)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        grid = QGridLayout()
        dark = _is_dark_palette(self.palette())
        cols = 4
        n = len(TILES)
        for i, (key, title_key, desc_key) in enumerate(TILES):
            tile = _Tile(tr(title_key), tr(desc_key), icon_path=common.tile_icon_path(key, dark))
            tile.clicked.connect(lambda _=False, k=key: self.open_operation(k))
            row, col_in_row = divmod(i, cols)
            row_count = min(cols, n - row * cols)
            offset = (cols - row_count) // 2
            grid.addWidget(tile, row, col_in_row + offset)
        layout.addLayout(grid)
        layout.addStretch(1)
        layout.addWidget(self._build_recent_section())
        return page


    def _build_recent_section(self) -> QWidget:
        """Секция «Недавние файлы» под плитками: заголовок + кнопка «Очистить»
        + компактный кликабельный список (до 10 путей). Пустой список — секция
        скрыта (см. _refresh_recent_section)."""
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        head_row = QHBoxLayout()
        head = QLabel(tr("recent.title"))
        f = QFont(head.font())
        f.setBold(True)
        head.setFont(f)
        self._recent_clear_btn = QPushButton(tr("recent.clear"))
        bf = self._recent_clear_btn.font()
        bf.setPointSize(max(8, bf.pointSize() - 1))
        self._recent_clear_btn.setFont(bf)
        self._recent_clear_btn.clicked.connect(self._on_recent_clear_clicked)
        head_row.addWidget(head)
        head_row.addStretch(1)
        head_row.addWidget(self._recent_clear_btn)
        lay.addLayout(head_row)
        self._recent_list = QListWidget()
        self._recent_list.setObjectName("recent_files")
        self._recent_list.setFixedHeight(72)
        self._recent_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._recent_list.itemClicked.connect(self._on_recent_item_clicked)
        lay.addWidget(self._recent_list)
        box.setVisible(False)
        self._recent_box = box
        self._refresh_recent_section()
        return box

    def _refresh_recent_section(self) -> None:
        """Перечитать recent_files и перестроить список; пусто — секция скрыта."""
        self._recent_list.clear()
        for path in common.recent_files():
            item = QListWidgetItem(Path(path).name)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(str(path))
            self._recent_list.addItem(item)
        n = self._recent_list.count()
        if n:
            rh = self._recent_list.sizeHintForRow(0) or 24
            self._recent_list.setFixedHeight(min(n, 5) * rh + 4)
        self._recent_box.setVisible(n > 0)

    def _on_recent_item_clicked(self, item: QListWidgetItem) -> None:
        """Клик по недавнему файлу — открыть «Редактирование PDF файлов» с ним.

        Файла больше нет на диске — ошибка + запись убирается из списка."""
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path or not Path(path).is_file():
            self._drop_recent_path(str(path))
            common.show_error(self, tr("recent.file_missing").format(
                name=Path(str(path)).name))
            return
        self.open_operation("pages")
        self._pages["pages"].files.add_paths([str(path)])

    def _drop_recent_path(self, path: str) -> None:
        """Убрать путь из недавних (файл удалён с диска) и обновить секцию."""
        try:
            core_config.set_setting(
                "recent_files", [p for p in common.recent_files() if p != path])
        except OSError:
            log.warning("recent files: удаление записи не удалось", exc_info=True)
        self._refresh_recent_section()

    def _on_recent_clear_clicked(self) -> None:
        common.clear_recent_files()
        self._refresh_recent_section()

    def _register_recent_files(self, page: QWidget) -> None:
        """Файлы страницы операции → «Недавние» (после успешного добавления в
        список). Хелпер сам дедупит и переносит повторные пути в начало, поэтому
        вызов на любой files_changed безопасен."""
        files = getattr(page, "files", None)
        if isinstance(files, common.DropArea):
            for p in files.paths():
                common.add_recent_file(p)

    def open_operation(self, key: str) -> None:
        if key in self._pages:
            self._stack.setCurrentWidget(self._pages[key])
            if key != "settings":
                self._last_op_key = key
            self._version_label.setVisible(False)
            self.statusBar().hide()

    def show_start(self) -> None:
        self._stack.setCurrentIndex(0)
        self._version_label.setVisible(True)
        self.statusBar().show()
        self._center_repo_link()

    def _center_repo_link(self) -> None:
        """Горизонтально центрирует ссылку на репо в строке состояния (независимо от ширины версии)."""
        sb = self.statusBar()
        if not sb.isVisible():
            return
        self._repo_link.adjustSize()
        lw = self._repo_link.width()
        lh = self._repo_link.height()
        self._repo_link.move((sb.width() - lw) // 2, (sb.height() - lh) // 2)

    def eventFilter(self, obj, event):
        if obj is self.statusBar() and event.type() == QEvent.Type.Resize:
            self._center_repo_link()
        return super().eventFilter(obj, event)

    def operation_page(self, key: str) -> Optional[QWidget]:
        return self._pages.get(key)


    def _capture_state(self) -> Dict:
        """Состояние окна для переноса при смене языка: страница + файлы + параметры.

        Смена языка выполняется со страницы, на которой находилось окно: её и
        переносим (переключение с операции — возвращаемся на операцию, с
        «Настроек» — остаёмся на настройках; перекидывать между ними нельзя).
        Файлы/параметры последней открытой операции (_last_op_key) переносятся
        в её виджет ВСЕГДА — при возврате на старт Qt сбрасывает стек на
        стартовый экран, и без этого окно теряло содержимое."""
        current_key = self._current_page_key()
        state: Dict = {"page": current_key, "paths": [], "params": {}}
        if current_key is not None and current_key != "settings" \
                and current_key in self._pages:
            page = self._pages[current_key]
            state["paths"] = page.files.paths()
            state["params"] = page.capture_params()
        op_key = self._last_op_key
        if op_key is not None and op_key != current_key and op_key in self._pages:
            op_page = self._pages[op_key]
            state["op"] = {"page": op_key,
                           "paths": op_page.files.paths(),
                           "params": op_page.capture_params()}
        return state

    def _current_page_key(self) -> Optional[str]:
        """Ключ страницы, открытой в стеке (None — стартовый экран)."""
        cur = self._stack.currentWidget()
        for key, page in self._pages.items():
            if page is cur:
                return key
        return None

    def _apply_restore_state(self, state: Dict) -> None:
        """Пересоздание в другом языке: открыть ту же страницу и вернуть файлы/параметры."""
        key = state.get("page")
        op = state.get("op")
        if op and op.get("page") in self._pages:
            op_page = self._pages[op["page"]]
            op_paths = list(op.get("paths") or [])
            if op_paths:
                op_page.files.add_paths(op_paths)
            op_page.restore_params(op.get("params") or {})
        if not key or key not in self._pages:
            return
        page = self._pages[key]
        self.open_operation(key)
        if key == "settings":
            return
        paths = list(state.get("paths") or [])
        if paths:
            page.files.add_paths(paths)
        page.restore_params(state.get("params") or {})

    def apply_language(self, new_lang: str) -> None:
        """Применить язык: сохранить выбор и пересоздать главное окно.

        Строки UI строятся из tr() при создании виджетов — переключение = новое
        окно с переносом состояния (страница, файлы, параметры). Во время
        выполняющейся операции не переключаем (гвардия worker'ов — в recreate):
        сигналы worker'а связаны со старыми виджетами, их разрушение на лету
        роняет приложение. Вызывается из страницы настроек (комбо языка / сброс
        всех настроек)."""
        for page in self._pages.values():
            if getattr(page, "_worker", None) is not None \
                    or getattr(page, "_printer_worker", None) is not None:
                log.info("language switch skipped: operation in progress")
                return
        i18n.set_language(new_lang)
        i18n.save_language(new_lang)
        state = self._capture_state()
        new_win = self.recreate(apply_state=True)
        if new_win is None:
            return
        log.info("language switch: %s (page=%s files=%d)",
                 new_lang, state["page"], len(state["paths"]))


    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if not paths:
            event.ignore()
            return
        self._handle_dropped_paths(paths)
        event.acceptProposedAction()

    def _handle_dropped_paths(self, paths: List[str]) -> None:
        """Файлы из файлового менеджера.

        Стартовый экран — открыть подходящую операцию по типу файлов; страница
        операции — положить файлы в её список (то же, что сброс на её DropArea).
        Внутренние перетаскивания (InternalMove) сюда не приходят: их mimeData
        без URLs, и такие dragEnter мы не принимаем.
        """
        if self._stack.currentIndex() == 0:
            self._open_for_paths(paths)
            return
        page = self._stack.currentWidget()
        if isinstance(page, OperationPage) and getattr(page, "accepts_drops", True):
            page.files.add_paths(paths)

    def _open_for_paths(self, paths: List[str]) -> None:
        """Стартовый экран: дроп открывает «Редактирование PDF файлов».

        Все поддерживаемые входы (PDF/изображения/документы, любые комбинации)
        идут в универсальную страницу редактирования. Порядок файлов в списке —
        как в сбросе.
        """
        others = [
            p for p in paths
            if not (_is_pdf_path(p) or self._is_image(p) or doc_convert.is_document(p))
        ]
        if others:
            names = ", ".join(Path(p).name for p in others)
            common.show_error(self, tr("start.drop_unsupported").format(files=names))
            return
        self.open_operation("pages")
        self._pages["pages"].files.add_paths(paths)

    @staticmethod
    def _is_image(path: str) -> bool:
        return _is_image_path(path)


__all__ = ["MainWindow", "OperationPage", "TILES", "parse_ranges"]
