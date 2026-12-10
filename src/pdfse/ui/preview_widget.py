"""Live-превью страницы PDF / изображения + панель фильтров.

PreviewWidget — только отображение: рендер страницы (~100 dpi) или изображение.
Для изображения при включённом режиме A4 картинка композитится на белую
A4-страницу (те же правила размещения, что и в core.image_ops.images_to_pdf —
превью совпадает с результатом сохранения).

Фильтры (Яркость/Контраст/Насыщенность/Резкость -100…+100, 0 — нейтрально;
коэффициент = 1 + значение/100) вынесены в FilterPanel — отдельный виджет,
всегда видимый на странице: изменения приходят в PreviewWidget.set_params()
и обновляют превью с троттлингом ~100 мс.
"""

from typing import Dict, List, Optional, Tuple

from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
                                QScrollArea, QSlider, QSpinBox, QVBoxLayout, QWidget)

from ..core import render
from ..i18n import tr
from .common import is_dark_palette
from .workers import OperationWorker

PREVIEW_MAX_WIDTH = 1200
PREVIEW_DPI = 100
THROTTLE_MS = 100

ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
ZOOM_STEP = 1.2


def _viewer_count_job(sources: List[Tuple[str, str, Optional[str]]]) -> List[Tuple]:
    """[(path, kind, password)] → [(path, kind, page_num, password)] (worker-поток).

    Число страниц PDF — без рендера (render.pdf_page_count); изображение = 1 страница.
    Ошибка (повреждённый PDF и т.п.) — PdfStudioError вверх (OperationWorker → failed).
    """
    descs: List[Tuple] = []
    for path, kind, pwd in sources:
        if kind == "pdf":
            total = render.pdf_page_count(path, pwd)
            for num in range(1, total + 1):
                descs.append((path, "pdf", num, pwd))
        else:
            descs.append((path, "image", 1, None))
    return descs


def _viewer_page_job(path: str, kind: str, num: int, pwd: Optional[str]) -> Image.Image:
    """Страница → PIL Image (worker-поток; QPixmap создаётся в GUI-потоке)."""
    if kind == "pdf":
        pix = render.page_to_pixmap(path, page_num=num, dpi=PREVIEW_DPI, password=pwd)
        return pixmap_to_image(pix)
    from ..core import image_ops

    return image_ops.load_image(path)


def _preview_prefetch_job(
        path: str, pwd: Optional[str], page_nums: List[int],
        cancel_event=None) -> List[Tuple[int, Image.Image]]:
    """Остальные страницы источника → [(num, PIL Image)] (worker-поток).

    Отмена проверяется между страницами (OperationWorker передаёт cancel_event);
    отменённый worker не эмитит finished_ok — неполный результат просто теряется.
    """
    out: List[Tuple[int, Image.Image]] = []
    for n in page_nums:
        if cancel_event is not None and cancel_event.is_set():
            break
        pix = render.page_to_pixmap(path, page_num=n, dpi=PREVIEW_DPI, password=pwd)
        out.append((n, pixmap_to_image(pix)))
    return out


def pixmap_to_image(pix) -> Image.Image:
    """fitz.Pixmap (RGB, без альфы) → PIL Image."""
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def image_to_pixmap(img: Image.Image) -> QPixmap:
    """PIL Image → QPixmap (копия данных — буфер живёт независимо).

    Важно: QImage строится как RGB888, поэтому L-изображения (после «В ЧБ»)
    сначала конвертируются в RGB.
    """
    if img.mode != "RGB":
        img = img.convert("RGB")
    qimg = QImage(
        img.tobytes(), img.width, img.height, img.width * 3, QImage.Format.Format_RGB888
    )
    return QPixmap.fromImage(qimg.copy())


def image_to_rgba_pixmap(img: Image.Image) -> QPixmap:
    """PIL Image → QPixmap С АЛЬФОЙ (подпись поверх страницы).

    Байты PIL RGBA идут в порядке R,G,B,A — совпадает с QImage.Format_RGBA8888
    (Format_RGB32/ARGB32 ждали бы другой порядок и давали бы переставленные каналы).
    """
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    qimg = QImage(
        img.tobytes(), img.width, img.height, img.width * 4,
        QImage.Format.Format_RGBA8888,
    )
    return QPixmap.fromImage(qimg.copy())


class FilterPanel(QWidget):
    """Панель фильтров: ползунки + spinbox'ы + «В ЧБ» + «Сбросить».

    Всегда видима на «Редактировании PDF файлов»; без превью вызывающий её
    отключает (setEnabled). Каждое изменение эмитит
    params_changed — live-обновление превью; при сохранении те же параметры
    применяются ко всем страницам результата (core.image_ops.apply_filters).
    """

    params_changed = Signal(dict)
    gesture_started = Signal()

    _FILTERS = (
        ("brightness", "filter.brightness"),
        ("contrast", "filter.contrast"),
        ("saturation", "filter.saturation"),
        ("sharpness", "filter.sharpness"),
    )

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._sliders: Dict[str, QSlider] = {}
        self._spins: Dict[str, QSpinBox] = {}
        self._loading = False
        self._sync_depth = 0
        grid = QGridLayout()
        for row, (key, label_key) in enumerate(self._FILTERS):
            name_label = QLabel(tr(label_key))
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(-100, 100)
            slider.setValue(0)
            spin = QSpinBox()
            spin.setRange(-100, 100)
            spin.setValue(0)
            slider.valueChanged.connect(lambda _v, k=key: self._sync_from_slider(k))
            spin.valueChanged.connect(lambda _v, k=key: self._sync_from_spin(k))
            slider.sliderPressed.connect(self.gesture_started.emit)
            spin.valueChanged.connect(self._on_spin_user_changed)
            grid.addWidget(name_label, row, 0)
            grid.addWidget(slider, row, 1)
            grid.addWidget(spin, row, 2)
            self._sliders[key] = slider
            self._spins[key] = spin

        lay = QVBoxLayout(self)
        lay.addLayout(grid)
        lay.addStretch(1)
        self._bw_btn = QPushButton(tr("filter.to_bw"))
        self._bw_btn.setCheckable(True)
        self._bw_btn.toggled.connect(lambda _on: self._emit_params())
        self._bw_btn.pressed.connect(self.gesture_started.emit)
        lay.addWidget(self._bw_btn)
        reset_btn = QPushButton(tr("filter.reset"))
        reset_btn.clicked.connect(self.reset)
        reset_btn.pressed.connect(self.gesture_started.emit)
        lay.addWidget(reset_btn)

    def add_below_sliders(self, widget: QWidget) -> None:
        """Встроить виджет СРАЗУ под сеткой ползунков (выше «В ЧБ»/«Сбросить»).

        Сетка ползунков — индекс 0 вертикального layout панели; вставка на 1
        ставит виджет перед stretch и кнопками. Нужно галочке «Применить для
        всех страниц» (виджет и его сигналы принадлежат вызывающему слою)."""
        self.layout().insertWidget(1, widget)

    def _factor(self, key: str) -> float:
        return 1.0 + self._sliders[key].value() / 100.0

    def current_params(self) -> Dict[str, object]:
        """Текущие параметры фильтров (для core.image_ops.apply_filters)."""
        return {
            "grayscale": self._bw_btn.isChecked(),
            "brightness": self._factor("brightness"),
            "contrast": self._factor("contrast"),
            "saturation": self._factor("saturation"),
            "sharpness": self._factor("sharpness"),
        }

    def reset(self) -> None:
        for slider in self._sliders.values():
            slider.setValue(0)
        if self._bw_btn.isChecked():
            self._bw_btn.setChecked(False)
        self._emit_params()

    def load_params(self, params: Dict[str, object]) -> None:
        """Программная установка состояния (per-page режим: смена страницы).

        Без emit params_changed: вызывающий сам обновит превью из этих же
        параметров. Значения — как в current_params() (коэффициенты 1 + x/100)."""
        self._loading = True
        try:
            for key, _label_key in self._FILTERS:
                value = int(round((float(params[key]) - 1.0) * 100))
                slider = self._sliders[key]
                spin = self._spins[key]
                if slider.value() != value:
                    slider.setValue(value)
                elif spin.value() != value:
                    spin.setValue(value)
            if self._bw_btn.isChecked() != bool(params["grayscale"]):
                self._bw_btn.setChecked(bool(params["grayscale"]))
        finally:
            self._loading = False


    def _on_spin_user_changed(self, _value: int) -> None:
        """Жест undo от spinbox: стрелки/ввод ПОЛЬЗОВАТЕЛЯ (не программный
        синк с ползунком — тот идёт при _sync_depth > 0)."""
        if not self._loading and self._sync_depth == 0:
            self.gesture_started.emit()

    def _sync_from_slider(self, key: str) -> None:
        spin = self._spins[key]
        self._sync_depth += 1
        try:
            if spin.value() != self._sliders[key].value():
                spin.setValue(self._sliders[key].value())
        finally:
            self._sync_depth -= 1
        self._emit_params()

    def _sync_from_spin(self, key: str) -> None:
        slider = self._sliders[key]
        self._sync_depth += 1
        try:
            if slider.value() != self._spins[key].value():
                slider.setValue(self._spins[key].value())
        finally:
            self._sync_depth -= 1
        self._emit_params()

    def _emit_params(self) -> None:
        if self._loading:
            return
        self.params_changed.emit(self.current_params())


class SignatureOverlay(QWidget):
    """Подпись поверх страницы превью: перетаскивание, масштаб за угловые ручки.

    Геометрия хранится в СТРАНИЧНЫХ долях (x0/y0 — левый верхний угол как доли
    ширины/высоты страницы, w — ширина как доля ширины; высота = w × aspect),
    поэтому независима от зума и размера области. Виджет покрывает весь лейбл;
    события вне подписи передаются дальше (event.ignore) — Ctrl+колесо для зума
    продолжает работать.
    """

    geometry_changed = Signal(float, float, float)
    drag_started = Signal()

    _HANDLE_PX = 7
    _HIT_PX = 12
    _MIN_W_FRAC = 0.02

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._sig_id = -1
        self._page_rect = QRect()
        self._pixmap: Optional[QPixmap] = None
        self._aspect = 1.0
        self._x0 = self._y0 = 0.0
        self._w = 1.0
        self._drag: Optional[Tuple] = None


    def set_pixmap(self, pm: Optional[QPixmap]) -> None:
        self._pixmap = pm
        if pm is not None and not pm.isNull():
            self._aspect = pm.height() / max(1, pm.width())
        self.update()

    def set_page_rect(self, rect: QRect) -> None:
        self._page_rect = rect
        self.update()

    def set_geom(self, x0: float, y0: float, w: float) -> None:
        """Программная установка геометрии (без emit)."""
        self._x0, self._y0, self._w = x0, y0, w
        self.update()

    def geom(self) -> Tuple[float, float, float]:
        return (self._x0, self._y0, self._w)


    def _sig_rect(self) -> QRect:
        pr = self._page_rect
        if pr.width() <= 0 or pr.height() <= 0 \
                or self._pixmap is None or self._pixmap.isNull():
            return QRect()
        w_px = max(1, int(round(self._w * pr.width())))
        h_px = max(1, int(round(w_px * self._aspect)))
        x = pr.x() + int(round(self._x0 * pr.width()))
        y = pr.y() + int(round(self._y0 * pr.height()))
        return QRect(x, y, w_px, h_px)

    def _corner_points(self) -> Dict[str, QPoint]:
        r = self._sig_rect()
        if not r.isValid():
            return {}
        return {
            "tl": r.topLeft(), "tr": r.topRight(),
            "bl": r.bottomLeft(), "br": r.bottomRight(),
        }


    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        r = self._sig_rect()
        if not r.isValid():
            return
        painter.drawPixmap(
            r, self._pixmap,
            QRect(0, 0, self._pixmap.width(), self._pixmap.height()),
        )
        painter.setPen(QColor(33, 150, 243))
        painter.drawRect(r.adjusted(0, 0, -1, -1))
        for pt in self._corner_points().values():
            h = self._HANDLE_PX
            sq = QRect(pt.x() - h // 2, pt.y() - h // 2, h, h)
            painter.fillRect(sq, QColor(255, 255, 255))
            painter.drawRect(sq.adjusted(0, 0, -1, -1))


    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        pos = event.position().toPoint()
        for corner, pt in self._corner_points().items():
            if abs(pos.x() - pt.x()) <= self._HIT_PX \
                    and abs(pos.y() - pt.y()) <= self._HIT_PX:
                self._drag = ("resize", corner)
                self.drag_started.emit()
                event.accept()
                return
        r = self._sig_rect()
        if r.isValid() and r.contains(pos):
            self._drag = ("move", pos.x() - r.x(), pos.y() - r.y())
            self.drag_started.emit()
            event.accept()
            return
        event.ignore()

    def mouseMoveEvent(self, event) -> None:
        if self._drag is None:
            event.ignore()
            return
        pr = self._page_rect
        if pr.width() <= 0 or pr.height() <= 0:
            return
        pos = event.position().toPoint()
        ak = self._aspect * pr.width() / float(pr.height())
        if self._drag[0] == "move":
            off_x, off_y = self._drag[1], self._drag[2]
            x0 = min(max(0.0, (pos.x() - off_x - pr.x()) / float(pr.width())),
                     1.0 - self._w)
            y0 = min(max(0.0, (pos.y() - off_y - pr.y()) / float(pr.height())),
                     1.0 - self._w * ak)
            self._set_geom(x0, y0, self._w)
            return
        corner = self._drag[1]
        h_frac = self._w * ak
        rel_x = (pos.x() - pr.x()) / float(pr.width())
        if corner == "br":
            fx, fy = self._x0, self._y0
            w_new = min(max(rel_x - fx, self._MIN_W_FRAC), 1.0 - fx,
                        (1.0 - fy) / ak if ak > 0 else 1.0)
            self._set_geom(fx, fy, w_new)
        elif corner == "tl":
            fx, fy = self._x0 + self._w, self._y0 + h_frac
            w_new = min(max(fx - rel_x, self._MIN_W_FRAC), fx,
                        fy / ak if ak > 0 else 1.0)
            self._set_geom(fx - w_new, fy - w_new * ak, w_new)
        elif corner == "tr":
            fx, fy = self._x0, self._y0 + h_frac
            w_new = min(max(rel_x - fx, self._MIN_W_FRAC), 1.0 - fx,
                        fy / ak if ak > 0 else 1.0)
            self._set_geom(fx, fy - w_new * ak, w_new)
        else:
            fx, fy = self._x0 + self._w, self._y0
            w_new = min(max(fx - rel_x, self._MIN_W_FRAC), fx,
                        (1.0 - fy) / ak if ak > 0 else 1.0)
            self._set_geom(fx - w_new, fy, w_new)

    def mouseReleaseEvent(self, event) -> None:
        if self._drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag = None
            event.accept()
        else:
            event.ignore()

    def _set_geom(self, x0: float, y0: float, w: float) -> None:
        self._x0, self._y0, self._w = x0, y0, w
        self.update()
        self.geometry_changed.emit(x0, y0, w)


class PreviewWidget(QWidget):
    """Live-превью страницы (PDF) или изображения.

    Фильтры — в FilterPanel; виджет только отображает. Для изображения при
    включённом A4-режиме картинка композитится на белую
    A4-страницу ДО поворота (поворачивается вся страница, как в итоговом PDF).
    """

    error_occurred = Signal(str, str)
    signature_moved = Signal(int, float, float, float)
    signature_drag_started = Signal()

    _BASE_CACHE_LIMIT = 24

    def __init__(
        self,
        pdf_path: Optional[str] = None,
        page_num: int = 1,
        password: Optional[str] = None,
        parent: Optional[QWidget] = None,
        min_size: Tuple[int, int] = (480, 360),
        image_path: Optional[str] = None,
    ) -> None:
        super().__init__(parent)
        pal = self.palette()
        if not is_dark_palette(pal):
            pal.setColor(QPalette.ColorRole.Window, QColor(136, 136, 136))
            self.setPalette(pal)
        self.setAutoFillBackground(True)
        self._pdf_path = pdf_path
        self._image_path = image_path
        self._page_num = page_num
        self._password = password
        self._rotation = 0
        self._base_image: Optional[Image.Image] = None
        self._params: Dict[str, object] = {
            "grayscale": False, "brightness": 1.0, "contrast": 1.0,
            "saturation": 1.0, "sharpness": 1.0,
        }
        self._a4_on = False
        self._a4_orientation = "portrait"
        self._base_cache: Dict[int, Image.Image] = {}
        self._wm: Optional[Dict[str, object]] = None
        self._num_spec: Optional[Dict[str, object]] = None
        self._num = 1
        self._num_total = 1
        self._painted_once = False
        self._prefetch_worker: Optional[OperationWorker] = None
        self._prefetch_gen = 0
        self._zoom = 1.0
        self._last_full_size = QSize(0, 0)
        self._min_size = QSize(*min_size)
        self._syncing_zoom = False
        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setMinimumSize(*min_size)
        self._pixmap_label = QLabel()
        self._pixmap_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pixmap_label.setMinimumSize(0, 0)
        self._scroll.setWidget(self._pixmap_label)
        self._scroll.viewport().installEventFilter(self)
        self._sig_overlays: List[SignatureOverlay] = []
        self._pixmap_label.installEventFilter(self)

        root = QVBoxLayout(self)
        root.addWidget(self._scroll, 1)
        root.addLayout(self._build_zoom_bar())

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._update_preview)
        self.destroyed.connect(self._cancel_prefetch_on_destroy)

        self._load_base()


    def _load_base(self) -> None:
        try:
            if self._image_path is not None and (self._wm or self._num_spec):
                pix = render.image_to_pixmap_overlay(
                    self._image_path, dpi=PREVIEW_DPI,
                    watermark=self._wm, numbering=self._num_spec,
                    number=self._num, total=self._num_total,
                    rotation=self._rotation,
                )
                img = pixmap_to_image(pix)
            elif self._image_path is not None:
                from ..core import image_ops

                img = image_ops.load_image(self._image_path)
            elif self._wm or self._num_spec:
                pix = render.page_to_pixmap_overlay(
                    self._pdf_path, page_num=self._page_num, dpi=PREVIEW_DPI,
                    watermark=self._wm, numbering=self._num_spec,
                    number=self._num, total=self._num_total,
                    password=self._password,
                    rotation=self._rotation,
                )
                img = pixmap_to_image(pix)
            else:
                pix = render.page_to_pixmap(
                    self._pdf_path, page_num=self._page_num, dpi=PREVIEW_DPI,
                    password=self._password,
                )
                img = pixmap_to_image(pix)
        except Exception as exc:
            self.error_occurred.emit(
                getattr(exc, "message", str(exc)), self._pdf_path or self._image_path
            )
            return
        if img.width > PREVIEW_MAX_WIDTH:
            ratio = PREVIEW_MAX_WIDTH / float(img.width)
            img = img.resize(
                (PREVIEW_MAX_WIDTH, max(1, int(img.height * ratio))),
                Image.Resampling.LANCZOS,
            )
        self._base_image = img
        self._cache_put(self._page_num, img)
        self._paint_or_schedule()
        self._start_prefetch()

    def _paint_or_schedule(self) -> None:
        """Первый кадр виджета, вложенного в страницу, — ПОСЛЕ стабилизации
        layout'а (троттлинг-таймер перезапускается на каждом resize): иначе
        показывается кадр при промежуточном размере лейбла и превью «подгоняется».
        Standalone-виджет (без родителя) и дальнейшие листания — сразу."""
        if self.parent() is not None and not self._painted_once:
            self._schedule_update()
        else:
            self._update_preview()

    def _cache_put(self, num: int, img: Image.Image) -> None:
        if len(self._base_cache) >= self._BASE_CACHE_LIMIT:
            self._base_cache.clear()
        self._base_cache[num] = img

    def _start_prefetch(self) -> None:
        """Фоновая предзагрузка остальных страниц источника (только PDF):
        листание по кэшу без синхронного рендера. Повторный старт не нужен —
        первый прогон берёт ВСЕ страницы, незавершённый worker гонять дважды.

        При водяном знаке/нумерации prefetch ПРОПУСКАЕТСЯ: worker рендерит
        страницы без оверлеев, а номер страницы ({page}) зависит от позиции в
        итоговом порядке — предзагрузить корректные оверлеи для всех страниц
        здесь нельзя; страницы рендерятся синхронно при листании."""
        if (self._image_path is not None or self._prefetch_worker is not None
                or self._wm or self._num_spec):
            return
        try:
            total = render.pdf_page_count(self._pdf_path, password=self._password)
        except Exception:
            return
        missing = [n for n in range(1, total + 1) if n not in self._base_cache]
        if not missing:
            return
        self._prefetch_gen += 1
        gen = self._prefetch_gen
        worker = OperationWorker(
            _preview_prefetch_job, (self._pdf_path, self._password, missing), None,
            name="превью-страницы")
        worker.signals.finished_ok.connect(lambda items, g=gen: self._on_prefetched(g, items))
        self._prefetch_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_prefetched(self, gen: int, items: List[Tuple[int, Image.Image]]) -> None:
        if gen != self._prefetch_gen:
            return
        self._prefetch_worker = None
        for num, img in items:
            self._cache_put(num, img)

    def _cancel_prefetch_on_destroy(self, *_args) -> None:
        if self._prefetch_worker is not None:
            self._prefetch_worker.cancel()


    def set_page(self, page_num: int) -> None:
        """Сменить страницу превью (только PDF; фильтры — в FilterPanel).

        Кэшированная страница (prefetch) показывается сразу, без синхронного
        рендера; промах кэша — как раньше (синхронно + prefetch продолжается)."""
        self._page_num = page_num
        cached = self._base_cache.get(page_num)
        if cached is not None:
            self._base_image = cached
            self._paint_or_schedule()
            return
        self._load_base()

    def has_overlays(self) -> bool:
        """Активен ли водяной знак/нумерация в текущем рендере превью."""
        return bool(self._wm or self._num_spec)

    def set_overlays(self, watermark: Optional[Dict[str, object]],
                     numbering: Optional[Dict[str, object]],
                     number: int, total: int) -> None:
        """Водяной знак / нумерация для live-превью (in-memory fitz-наложение).

        number/total — глобальные номер страницы и общее число страниц для
        {page}/{total} (позицию страницы в итоговом порядке вычисляет PagesPage).
        Оверлеи меняют РЕНДЕР страницы — кэш базовых изображений сбрасывается,
        текущая страница перерендеривается. Оба None — рендер без оверлеев.
        Вызывается PagesPage когда оверлеи заданы ИЛИ сняты (undo — сброс
        запечённого оверлея из превью)."""
        self._wm = watermark
        self._num_spec = numbering
        self._num = number
        self._num_total = total
        self._base_cache.clear()
        if self._pdf_path is not None or self._image_path is not None:
            self._load_base()

    def set_params(self, params: Dict[str, object]) -> None:
        """Параметры фильтров из FilterPanel (live-обновление с троттлингом)."""
        self._params = dict(params)
        self._schedule_update()

    def set_rotation(self, deg: int) -> None:
        """Поворот страницы превью (градусы по часовой стрелке, как /Rotate в PDF).

        Без оверлеев — display-поворот _base_image (без перерендера страницы
        PDF). С оверлеями поворот ЗАПЕКАЕТСЯ в рендер (параметр rotation
        page_to_pixmap_overlay / image_to_pixmap_overlay — оверлей ложится в
        итоговой ориентации, как при сохранении), поэтому перерендериваем с
        новым углом; _update_preview при оверлеях поворот повторно не крутит
        (иначе двойной поворот)."""
        self._rotation = deg % 360
        if self._wm or self._num_spec:
            self._base_cache.clear()
            if self._pdf_path is not None or self._image_path is not None:
                self._load_base()
        else:
            self._schedule_update()

    def set_a4_mode(self, on: bool, orientation: str) -> None:
        """A4-режим для изображений: композитинг на белую A4-страницу."""
        self._a4_on = on
        self._a4_orientation = orientation
        self._schedule_update()


    def set_signatures(self, items: Optional[List[Dict[str, object]]]) -> None:
        """Подписи на странице: список {"id", "pixmap" (RGBA-QPixmap), "x0",
        "y0", "w"} (доли страницы); пусто/None — убрать все.

        Геометрия задаётся при установке; дальше меняется только
        перетаскиванием (сигнал signature_moved с id подписи)."""
        items = items or []
        for i, item in enumerate(items):
            if i < len(self._sig_overlays):
                ov = self._sig_overlays[i]
            else:
                ov = SignatureOverlay(self._pixmap_label)
                ov.geometry_changed.connect(
                    lambda x0, y0, w, o=ov: self.signature_moved.emit(
                        o._sig_id, x0, y0, w))
                ov.drag_started.connect(self.signature_drag_started.emit)
                self._sig_overlays.append(ov)
            pm = item.get("pixmap")
            if pm is None or pm.isNull():
                ov.setVisible(False)
                continue
            ov._sig_id = int(item["id"])
            ov.set_pixmap(pm)
            ov.set_geom(float(item["x0"]), float(item["y0"]), float(item["w"]))
            ov.setVisible(True)
        for ov in self._sig_overlays[len(items):]:
            ov.hide()
        self._place_signature_overlays()

    def _place_signature_overlays(self) -> None:
        """Рамка страницы для overlay'ев = pixmap, центрированный в лейбле."""
        if not self._sig_overlays:
            return
        pm = self._pixmap_label.pixmap()
        if pm.isNull():
            return
        ls = self._pixmap_label.size()
        x = (ls.width() - pm.width()) // 2
        y = (ls.height() - pm.height()) // 2
        for ov in self._sig_overlays:
            ov.setGeometry(0, 0, max(1, ls.width()), max(1, ls.height()))
            ov.set_page_rect(QRect(x, y, pm.width(), pm.height()))


    def _build_zoom_bar(self) -> QHBoxLayout:
        """Полоса зума под превью: [По высоте] [По ширине] <ползунок> <N%>."""
        bar = QHBoxLayout()
        self._fit_h_btn = QPushButton(tr("zoom.fit_height"))
        self._fit_w_btn = QPushButton(tr("zoom.fit_width"))
        self._fit_h_btn.clicked.connect(self.fit_height)
        self._fit_w_btn.clicked.connect(self.fit_width)
        bar.addWidget(self._fit_h_btn)
        bar.addWidget(self._fit_w_btn)
        self._zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self._zoom_slider.setRange(int(ZOOM_MIN * 100), int(ZOOM_MAX * 100))
        self._zoom_slider.setValue(100)
        self._zoom_slider.setToolTip(tr("zoom.slider"))
        self._zoom_slider.valueChanged.connect(self._on_zoom_slider)
        bar.addWidget(self._zoom_slider, 1)
        self._zoom_label = QLabel("100%")
        bar.addWidget(self._zoom_label)
        return bar

    def _on_zoom_slider(self, value: int) -> None:
        if not self._syncing_zoom:
            self.set_zoom(value / 100.0)

    def set_zoom(self, factor: float) -> None:
        """Абсолютный масштаб (1.0 = вся страница вписана); кладёт в [ZOOM_MIN, ZOOM_MAX]."""
        z = min(ZOOM_MAX, max(ZOOM_MIN, factor))
        if abs(z - self._zoom) < 1e-9:
            return
        self._zoom = z
        self._schedule_update()

    def current_zoom(self) -> float:
        return self._zoom

    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * ZOOM_STEP)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / ZOOM_STEP)

    def fit_height(self) -> None:
        """Вписать страницу по высоте области (ширина может выйти за неё — скролл)."""
        self.set_zoom(self._zoom_for_fit("height"))

    def fit_width(self) -> None:
        """Вписать страницу по ширине области (высота может выйти за неё — скролл)."""
        self.set_zoom(self._zoom_for_fit("width"))

    def _zoom_for_fit(self, dim: str) -> float:
        """Масштаб, при котором страница вписана по высоте/ширине viewport.

        Считается от _last_full_size (страница после A4/поворота) и текущего
        viewport; без валидных размеров — текущий масштаб."""
        full = self._last_full_size
        vp = self._scroll.viewport().size()
        if full.width() <= 0 or full.height() <= 0 or vp.width() <= 0 or vp.height() <= 0:
            return self._zoom
        fit = min(vp.width() / float(full.width()), vp.height() / float(full.height()))
        if dim == "height":
            z = (vp.height() / float(full.height())) / fit
        else:
            z = (vp.width() / float(full.width())) / fit
        return min(ZOOM_MAX, max(ZOOM_MIN, z))

    def _sync_zoom_controls(self) -> None:
        """Ползунок/%-лейбл отражают текущий _zoom (без обратного emit)."""
        percent = int(round(self._zoom * 100))
        self._syncing_zoom = True
        try:
            if self._zoom_slider.value() != percent:
                self._zoom_slider.setValue(percent)
            text = tr("zoom.level").format(percent=percent)
            if self._zoom_label.text() != text:
                self._zoom_label.setText(text)
        finally:
            self._syncing_zoom = False

    def eventFilter(self, obj, event):
        if obj is self._scroll.viewport() and event.type() == QEvent.Type.Wheel:
            delta = event.angleDelta().y()
            if delta and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                self.set_zoom(self._zoom * (ZOOM_STEP if delta > 0 else 1.0 / ZOOM_STEP))
                return True
        if obj is self._pixmap_label and event.type() == QEvent.Type.Resize:
            self._place_signature_overlays()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._schedule_update()


    def _schedule_update(self) -> None:
        """Троттлинг ~100 мс: частые движения ползунка не перегружают рендер."""
        if not self._timer.isActive():
            self._timer.start(THROTTLE_MS)

    def _fit_to_a4(self, img: Image.Image) -> Image.Image:
        """Изображение на белой A4-странице (правила core.image_ops.place_on_a4)."""
        from ..core import image_ops

        page_w_pt, page_h_pt = image_ops.a4_page_size(self._a4_orientation)
        scale, x0, y0 = image_ops.place_on_a4(img.width, img.height, page_w_pt, page_h_pt)
        page = Image.new("RGB", (int(page_w_pt * 2), int(page_h_pt * 2)), "white")
        w = max(1, int(img.width * scale * 2))
        h = max(1, int(img.height * scale * 2))
        fitted = img.resize((w, h), Image.Resampling.LANCZOS) if (w, h) != (img.width, img.height) else img
        page.paste(fitted, (int(x0 * 2), int(y0 * 2)))
        return page

    def _update_preview(self) -> None:
        if self._base_image is None:
            return
        from ..core import image_ops

        img = self._base_image
        if self._image_path is not None and self._a4_on:
            img = self._fit_to_a4(img)
        if self._rotation and not (self._wm or self._num_spec):
            img = img.rotate(-self._rotation, expand=True)
        params = self._params
        if params["grayscale"]:
            img = image_ops.to_grayscale(img)
        img = image_ops.adjust(
            img,
            brightness=params["brightness"],
            contrast=params["contrast"],
            saturation=params["saturation"],
            sharpness=params["sharpness"],
        )
        full_pm = image_to_pixmap(img)
        self._last_full_size = QSize(full_pm.width(), full_pm.height())
        self._show_zoomed(full_pm)
        self._painted_once = True
        self._sync_zoom_controls()

    def _show_zoomed(self, full_pm: QPixmap) -> None:
        """Страница в рабочем разрешении → pixmap на текущем зуме в область.

        100% (_zoom=1.0) — страница вписана целиком (KeepAspectRatio к viewport);
        больше — пропорционально крупнее, при переполнении области — скроллбары."""
        full_w, full_h = full_pm.width(), full_pm.height()
        if full_w <= 0 or full_h <= 0:
            return
        vp = self._scroll.viewport().size()
        if vp.width() <= 0 or vp.height() <= 0:
            vp = self._min_size
        fit = min(vp.width() / float(full_w), vp.height() / float(full_h))
        target_w = max(1, int(full_w * fit * self._zoom))
        pm = full_pm.scaledToWidth(target_w, Qt.TransformationMode.SmoothTransformation)
        self._pixmap_label.setPixmap(pm)
        if pm.width() > vp.width() or pm.height() > vp.height():
            self._pixmap_label.setMinimumSize(pm.size())
        else:
            self._pixmap_label.setMinimumSize(0, 0)
        self._place_signature_overlays()

    def preview_pixmap(self) -> QPixmap:
        """Текущее превью (для тестов)."""
        return self._pixmap_label.pixmap()


class PageViewer(QWidget):
    """Просмотр страниц PDF/изображений: [‹] [превью] [›] + «Страница N из M».

    Только отображение (как PreviewWidget в редакторе, но со своим листанием):
    список задаётся set_sources([(path, kind, password)]), kind — "pdf" | "image".
    Число страниц PDF и рендер текущей страницы — в worker-потоке (UI не
    подвешивается); отрендеренные страницы кэшируются. Пустое состояние —
    плейсхолдер в той же области превью. Ошибки — сигнал error_occurred.
    """

    error_occurred = Signal(str, str)

    _CACHE_LIMIT = 24
    _SCALED_CACHE_LIMIT = 8

    def __init__(self, parent: Optional[QWidget] = None,
                 empty_text: Optional[str] = None) -> None:
        super().__init__(parent)
        self._descs: List[Tuple[str, str, int, Optional[str]]] = []
        self._cache: Dict[Tuple[str, int], QPixmap] = {}
        self._current = 0
        self._busy = False
        self._worker: Optional[OperationWorker] = None
        self._gen = 0
        self._scaled_cache: Dict[Tuple[str, int], QPixmap] = {}
        self._scaled_size: Optional[QSize] = None
        self._empty_text = empty_text or tr("viewer.empty")

        self._pixmap_label = QLabel()
        self._pixmap_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pixmap_label.setMinimumSize(280, 140)
        self._pixmap_label.setText(self._empty_text)

        col = QVBoxLayout()
        col.addWidget(self._pixmap_label, 1)
        self._page_label = QLabel("")
        self._page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(self._page_label)

        row = QHBoxLayout(self)
        for attr, glyph, key, slot in (
                ("_prev_btn", "\u2039", "pages.prev_page", self._nav_prev),
                ("_next_btn", "\u203A", "pages.next_page", self._nav_next)):
            btn = QPushButton(glyph)
            f = btn.font()
            f.setPointSize(16)
            btn.setFont(f)
            btn.setFixedSize(32, 32)
            btn.setToolTip(tr(key))
            btn.clicked.connect(slot)
            setattr(self, attr, btn)
        row.addWidget(self._prev_btn)
        row.addLayout(col, 1)
        row.addWidget(self._next_btn)
        self._update_nav()
        self.destroyed.connect(self._cancel_worker_on_destroy)

    def _cancel_worker_on_destroy(self, *_args) -> None:
        if self._worker is not None:
            self._worker.cancel()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._descs and not self._busy:
            path, _kind, num, _pwd = self._descs[self._current]
            key = (path, num)
            cached = self._cache.get(key)
            if cached is not None:
                self._show_pixmap(cached, key)


    def page_count(self) -> int:
        return len(self._descs)

    def current_page(self) -> int:
        """Номер текущей страницы (1-based); 0 — список пуст."""
        return self._current + 1 if self._descs else 0

    def current_pixmap(self) -> QPixmap:
        """Текущее превью (для тестов)."""
        return self._pixmap_label.pixmap()

    def set_sources(self, sources: List[Tuple[str, str, Optional[str]]]) -> None:
        """Перестроить список страниц: [(path, kind, password)] (worker-поток)."""
        self._gen += 1
        gen = self._gen
        self._descs = []
        self._cache.clear()
        self._scaled_cache.clear()
        self._scaled_size = None
        self._current = 0
        self._pixmap_label.setText(self._empty_text)
        self._page_label.setText("")
        if not sources:
            self._set_busy(False)
            return
        self._set_busy(True)
        worker = OperationWorker(
            _viewer_count_job, (list(sources),), None, name="просмотр страниц")
        worker.signals.finished_ok.connect(
            lambda res, g=gen: self._on_descriptors(g, res))
        worker.signals.failed.connect(
            lambda msg, f, g=gen: self._on_list_failed(g, msg, f))
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def clear(self) -> None:
        self.set_sources([])


    def _nav_prev(self) -> None:
        if not self._busy and self._descs:
            self._current = (self._current - 1) % len(self._descs)
            self._render_current()

    def _nav_next(self) -> None:
        if not self._busy and self._descs:
            self._current = (self._current + 1) % len(self._descs)
            self._render_current()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_nav()

    def _update_nav(self) -> None:
        total = len(self._descs)
        self._prev_btn.setEnabled(not self._busy and total > 0)
        self._next_btn.setEnabled(not self._busy and total > 1)
        self._page_label.setText(
            tr("pages.page_of").format(page=self._current + 1, total=total) if total else ""
        )


    def _render_current(self) -> None:
        path, kind, num, pwd = self._descs[self._current]
        key = (path, num)
        cached = self._cache.get(key)
        if cached is not None:
            self._show_pixmap(cached, key)
            return
        self._gen += 1
        gen = self._gen
        self._set_busy(True)
        worker = OperationWorker(
            _viewer_page_job, (path, kind, num, pwd), None, name="страница превью")
        worker.signals.finished_ok.connect(
            lambda img, g=gen, k=key: self._on_page_rendered(g, k, img))
        worker.signals.failed.connect(
            lambda msg, f, g=gen: self._on_page_failed(g, msg, f))
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def _show_pixmap(self, pixmap: QPixmap, key: Tuple[str, int]) -> None:
        size = self._pixmap_label.size()
        if self._scaled_size is None or self._scaled_size != size:
            self._scaled_cache.clear()
            self._scaled_size = size
        cached_scaled = self._scaled_cache.get(key)
        if cached_scaled is None:
            if len(self._scaled_cache) >= self._SCALED_CACHE_LIMIT:
                self._scaled_cache.clear()
            cached_scaled = pixmap.scaled(
                size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._scaled_cache[key] = cached_scaled
        self._pixmap_label.setPixmap(cached_scaled)
        self._update_nav()


    def _on_descriptors(self, gen: int, descs: List[Tuple]) -> None:
        if gen != self._gen:
            return
        self._worker = None
        self._descs = list(descs)
        if not self._descs:
            self._set_busy(False)
            return
        self._current = 0
        self._set_busy(False)
        self._render_current()

    def _on_list_failed(self, gen: int, message: str, file_path: str) -> None:
        if gen != self._gen:
            return
        self._worker = None
        self._set_busy(False)
        self.error_occurred.emit(message, file_path)

    def _on_page_rendered(self, gen: int, key: Tuple[str, int], img: Image.Image) -> None:
        if gen != self._gen:
            return
        self._worker = None
        self._set_busy(False)
        if len(self._cache) >= self._CACHE_LIMIT:
            self._cache.clear()
        self._cache[key] = image_to_pixmap(img)
        self._show_pixmap(self._cache[key], key)

    def _on_page_failed(self, gen: int, message: str, file_path: str) -> None:
        if gen != self._gen:
            return
        self._worker = None
        self._set_busy(False)
        self.error_occurred.emit(message, file_path)


__all__ = [
    "PreviewWidget", "FilterPanel", "PageViewer", "SignatureOverlay",
    "pixmap_to_image", "image_to_pixmap", "image_to_rgba_pixmap",
]
