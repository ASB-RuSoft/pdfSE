"""Общие UI-компоненты: drag&drop-список файлов, диалоги ошибок и выбора результата.

Все строки — через i18n.tr. Ошибки показывают message как есть
+ путь файла, если он есть.
"""

import atexit
import glob
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QPalette, QStandardItem
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QHeaderView,
                                QHBoxLayout, QInputDialog, QLabel, QListWidget, QListWidgetItem,
                                QMessageBox, QPushButton, QSplitter, QTreeView, QVBoxLayout, QWidget)

from .. import i18n
from ..core import config as core_config
from ..i18n import tr

_ICON_DIR = Path(__file__).resolve().parent.parent / "icons"
_ICON_SIZES = [16, 24, 32, 48, 64, 128, 256]


def app_icon() -> QIcon:
    """Иконка приложения (QIcon со всеми размерами; Qt сам выбирает нужный).

    Используется для окна (левый верхний угол/панель задач), диалогов и
    стартового экрана. Если файлы package_data не установлены — пустой QIcon
    (приложение работает, просто без картинки).
    """
    icon = QIcon()
    for size in _ICON_SIZES:
        path = _ICON_DIR / "pdfse_{}.png".format(size)
        if path.is_file():
            icon.addFile(str(path))
    return icon


def app_icon_label(pixels: int = 80, parent: Optional[QWidget] = None) -> QLabel:
    """QLabel с иконкой приложения заданного размера (для стартового экрана)."""
    label = QLabel(parent)
    pm = app_icon().pixmap(QSize(pixels, pixels))
    if not pm.isNull():
        label.setPixmap(pm)
    return label


def tile_icon_path(key: str, dark: bool) -> Path:
    """Путь к иконке плитки стартового экрана (package_data).

    key — ключ из TILES; вариант по теме (light/dark). Файл может отсутствовать
    (неустановленный package_data) — проверяет вызывающий.
    """
    return _ICON_DIR / "tile_icons" / "{}-{}.png".format(key, "dark" if dark else "light")


def is_dark_palette(palette: QPalette) -> bool:
    """Тема по яркости цвета Window: < 128 — тёмная палитра."""
    c = palette.color(QPalette.ColorRole.Window)
    return 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue() < 128


def _app_is_dark() -> bool:
    app = QApplication.instance()
    return app is not None and is_dark_palette(app.palette())


def hint_color() -> str:
    """Цвет предупредительного текста: тёмно-красный #b00 виден только на светлом
    фоне; на тёмной палитре — светлый красный."""
    return "#e57373" if _app_is_dark() else "#b00"


def muted_color() -> str:
    """Цвет второстепенного текста (ранее жёсткий 'gray' — на тёмном фоне темнел)."""
    return "#9aa0a8" if _app_is_dark() else "#808080"


_ACTION_ICON_DIR = _ICON_DIR / "action_icons"
_action_icon_cache: dict = {}


def action_icon(key: str, dark: bool = False) -> QIcon:
    """Иконка действия из пакета (key — имя глифа make_icons.ACTION_GLYPHS или
    "scan" — переиспользуется PNG плитки стартового экрана). Без файлов — пустой
    QIcon; вызывающий решает про фолбэк. Кэш на процесс и на тему (QIcon
    cheap-copy, но disk I/O один раз).

    dark=True — светлый вариант рисованных глифов (add/folder/rotate_*): они
    генерируются в двух темах, т.к. монохромный графит нечитаем на тёмном Window.
    Замороженные из шрифтов PNG (эмодзи) цветовые — одна тема для всех."""
    cache_key = key if not dark else key + "#dark"
    icon = _action_icon_cache.get(cache_key)
    if icon is None:
        icon = QIcon()
        if key == "scan":
            for theme in ("light", "dark"):
                path = tile_icon_path("scan", theme == "dark")
                if path.is_file():
                    icon.addFile(str(path))
        else:
            suffix = "_dark" if dark else "_light"
            for size in _ICON_SIZES:
                path = _ACTION_ICON_DIR / "action_{}{}_{}.png".format(key, suffix, size)
                if not path.is_file():
                    path = _ACTION_ICON_DIR / "action_{}_{}.png".format(key, size)
                if path.is_file():
                    icon.addFile(str(path))
        _action_icon_cache[cache_key] = icon
    return icon


def themed_action_icon(key: str, widget) -> QIcon:
    """Иконка действия с выбором варианта по теме палитры виджета (рисованные
    глифы двухтемные; вызывается при создании кнопки — тема за время работы не меняется)."""
    return action_icon(key, is_dark_palette(widget.palette()))


_CYRILLIC_TTF_GLOBS = [
    "/usr/share/fonts/**/DejaVuSans.ttf",
    "/usr/share/fonts/**/NotoSans-Regular.ttf",
    "/usr/share/fonts/**/LiberationSans-Regular.ttf",
    "/usr/share/fonts/**/FreeSans.ttf",
]


def has_non_latin(text: str) -> bool:
    """Есть ли в тексте символы вне базового латинского набора (кириллица и пр.).

    Порог 0x250 — покрывает кириллицу и прочие несcp437-символы, но не трогает
    обычную латиницу/цифры/пунктуацию (для них достаточно base-14 "helv")."""
    return any(ord(ch) > 0x250 for ch in text)


def font_for_text(text: str) -> str:
    """Шрифт для вставки текста в PDF: base-14 "helv" для латиницы, путь к
    системному TTF с кириллицей — для не-latin текста. Если подходящего TTF на
    машине нет — возвращаем "helv" (о кириллице сообщит ядро при вставке)."""
    if not has_non_latin(text):
        return "helv"
    for pattern in _CYRILLIC_TTF_GLOBS:
        for path in sorted(glob.glob(pattern, recursive=True)):
            if os.path.isfile(path):
                return path
    return "helv"


_CONV_DIRS: List[Path] = []


def conv_dir() -> Path:
    if not _CONV_DIRS:
        d = Path(tempfile.mkdtemp(prefix="pdfse-conv-"))
        _CONV_DIRS.append(d)
        atexit.register(shutil.rmtree, str(d), ignore_errors=True)
    return _CONV_DIRS[0]


class _RaiseOnShow:
    """Mixin — делает модальный диалог видимым и сфокусированным.

    Модальный диалог (exec) блокирует главное окно; если WM не поднял его,
    пользователь видит «зависание приложения». Две меры:
    1. WindowStaysOnTopHint — на этом хосте Muffin (Cinnamon) кладёт НОВОЕ
       модальное окно НИЖЕ активного главного окна (воспроизведено минимальным
       Qt-репро и zenity — не специфика pdfSE). raise_() из showEvent WM
       игнорирует; только _NET_WM_STATE_ABOVE гарантирует, что диалог сверху.
    2. showEvent → raise_()+activateWindow() — фокус и страховка на других WM.
    ВАЖНО: именно override, а не event-фильтр — фильтр без Python-ссылы
    зомбируется PySide6'ом (wrapper GC'ится, C++-объект живёт) и роняет приложение.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)

    def showEvent(self, event):
        super().showEvent(event)
        self.raise_()
        self.activateWindow()



_XDG_DIR_KEYS = ("DESKTOP", "DOWNLOAD", "DOCUMENTS", "MUSIC", "PICTURES", "VIDEOS")
_BOOKMARK_CANDIDATES = (
    Path(".config") / "gtk-3.0" / "bookmarks",
    Path(".local") / "share" / "nemo" / "bookmarks",
    Path(".local") / "share" / "nautilus" / "bookmarks",
    Path(".config") / "nemo" / "bookmarks",
    Path(".config") / "nautilus" / "bookmarks",
)
_sidebar_config = None
log = logging.getLogger(__name__)


def parse_xdg_user_dirs(content: str, home: Optional[str] = None) -> List[str]:
    """Содержимое ~/.config/user-dirs.dirs → существующие стандартные папки.

    Формат XDG_XXX_DIR="$HOME/yyy" или "/yyy": $HOME раскрывается, кавычки сняты.
    Порядок — как в Nemo (Рабочий стол…Видео); отсутствующие на диске пропускаются.
    """
    home_path = Path(home) if home else Path.home()
    found: dict = {}
    for match in re.finditer(r'^XDG_(\w+)_DIR="([^"]*)"\s*$', content, re.MULTILINE):
        found[match.group(1)] = Path(match.group(2).replace("$HOME", str(home_path)))
    return [str(found[k]) for k in _XDG_DIR_KEYS if found.get(k) is not None and found[k].is_dir()]


def gvfs_share_path(uri: str) -> Optional[str]:
    """smb:// URI → локальный путь под GVFS-маунтом, если шар подключён.

    Nemo сетевые шары подключает через GVFS (не cifs): «подключённый» шар —
    обычный каталог $XDG_RUNTIME_DIR/gvfs/smb-share:server=...,share=... и в него
    заходит QFileDialog. Не подключён (или не smb://) — None.
    """
    if not uri.startswith("smb://"):
        return None
    from PySide6.QtCore import QUrl

    url = QUrl(uri)
    server = url.host()
    share_path = url.path().lstrip("/")
    if not server or not share_path:
        return None
    share, _, sub = share_path.partition("/")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/{}".format(os.getuid())
    base = Path(runtime) / "gvfs" / "smb-share:server={},share={}".format(server, share)
    if sub:
        base = base / sub
    return str(base) if base.is_dir() else None


def bookmark_local_path(uri: str) -> Optional[str]:
    """URI закладки → существующий локальный каталог (или None).

    file:// — напрямую; smb:// — через GVFS-маунт (gvfs_share_path); другие
    схемы файл-диалог открыть не сможет.
    """
    if uri.startswith("file://"):
        from PySide6.QtCore import QUrl

        path = QUrl(uri).toLocalFile()
        return path if path and Path(path).is_dir() else None
    if uri.startswith("smb://"):
        return gvfs_share_path(uri)
    return None


def parse_bookmarks(content: str) -> List[str]:
    """Закладки Nemo/Nautilus (~/.local/share/{nemo,nautilus}/bookmarks) → пути.

    Формат — по строке на запись: URI [название] (XDG-формат закладок файлового
    менеджера; в «Закладках» Nemo лежат и смонтированные сетевые диски, и шары,
    куда зашли «руками»). file:// — локальный путь; smb:// — только если шар
    подключён через GVFS (gvfs_share_path); остальные схемы пропускаются.
    Отсутствующие каталоги пропускаются.
    """
    paths: List[str] = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        path = bookmark_local_path(line.split()[0])
        if path and path not in paths:
            paths.append(path)
    return paths


def _bookmark_label(line: str) -> str:
    """Метка smb://-закладки — часть строки после URI (формат Nemo); если её нет —
    «<share> на <server>» (i18n)."""
    parts = line.split(None, 1)
    if len(parts) > 1 and parts[1].strip():
        return parts[1].strip()
    from PySide6.QtCore import QUrl

    url = QUrl(parts[0])
    share = url.path().lstrip("/").partition("/")[0]
    return tr("sidebar.smb_label").format(share=share, server=url.host())


_NETWORK_FSTYPES = frozenset(("cifs", "nfs", "nfs4", "9p", "fuse.sshfs", "glusterfs"))
_LOCAL_DISK_FSTYPES = frozenset(("vfat", "exfat", "ntfs", "f2fs"))
_DISK_PREFIXES = ("/mnt/", "/media/")


def parse_mount_points(content: str) -> List[Tuple[str, str]]:
    """/proc/mounts → [(точка монтирования, fstype)]; строки короче 3 полей — мимо."""
    mounts: List[Tuple[str, str]] = []
    for line in content.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            mounts.append((parts[1], parts[2]))
    return mounts


def read_mount_points(path: str = "/proc/mounts") -> List[Tuple[str, str]]:
    """Таблица монтирований для классификации закладок; нечитаемая — пустой список.

    UTF-8 с errors="replace": точки монтирования могут содержать кириллицу
    (реальный /proc/mounts пользователя ронял ascii-декодирование UnicodeDecodeError'ом
    в конструкторе файл-диалога). Ядро не экранирует валидный UTF-8 в /proc/mounts.
    """
    try:
        return parse_mount_points(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        log.warning("sidebar: таблица монтирований %s не читается: %s", path, exc)
        return []


def classify_disk(path: str, mounts: List[Tuple[str, str]]) -> Optional[str]:
    """Закладка → "net" / "local" / None (не диск).

    Точка монтирования закладки — по самому длинному совпадающему префиксу
    (корневая "/" диском не считается). Сетевой fstype — сетевой диск; иначе —
    диск только при переносном fstype или под /mnt//media/; всё остальное —
    обычная папка.
    """
    p = str(Path(path))
    best: Optional[Tuple[str, str]] = None
    for mp, fstype in mounts:
        if mp == "/":
            continue
        if p == mp or p.startswith(mp.rstrip("/") + "/"):
            if best is None or len(mp) > len(best[0]):
                best = (mp, fstype)
    if best is None:
        return None
    _, fstype = best
    if fstype in _NETWORK_FSTYPES:
        return "net"
    if fstype in _LOCAL_DISK_FSTYPES or p.startswith(_DISK_PREFIXES):
        return "local"
    return None


_DRIVE_ICON_THEMES = {"drive": "drive-harddisk", "net": "network-server"}
_drive_icon_cache: dict = {}


def disk_icon(kind: str) -> QIcon:
    """Иконка диска для сайдбара (kind: "drive"/"net"): иконка системной темы,
    fallback — PNG из package_data (make_icons.py). Обе недоступны — пустой
    QIcon; вызывающий тогда не трогает дефолтную иконку строки.

    Строка с NULL-иконкой в QUrlModel::flags() становится НЕактивной (нет
    ItemIsEnabled) и её нельзя кликнуть — поэтому иконку подставляем только
    непустую.
    """
    icon = _drive_icon_cache.get(kind)
    if icon is None:
        icon = QIcon.fromTheme(_DRIVE_ICON_THEMES[kind])
        if icon.isNull():
            icon = QIcon()
            for size in _ICON_SIZES:
                path = _ICON_DIR / "{}_{}.png".format(kind, size)
                if path.is_file():
                    icon.addFile(str(path))
        _drive_icon_cache[kind] = icon
    return icon


def _sidebar_model(dialog: "QFileDialog"):
    """Модель сайдбара диалога (writable QStandardItemModel; список закладок —
    QListView, первый виджет QSplitter)."""
    from PySide6.QtWidgets import QSplitter

    for splitter in dialog.findChildren(QSplitter):
        if splitter.count() == 0:
            continue
        return splitter.widget(0).model()
    return None


def _row_local_path(model, idx) -> str:
    """Локальный путь строки сайдбара ("" — у строки нет URL, это заголовок).

    URL строки Qt кладёт в UserRole+1 (внутренности биндинга не гарантированы,
    поэтому смотрим несколько ролей подряд).
    """
    from PySide6.QtCore import QUrl

    for role in (Qt.UserRole, Qt.UserRole + 1, Qt.UserRole + 2, Qt.UserRole + 3):
        value = model.data(idx, role)
        if isinstance(value, QUrl):
            return value.toLocalFile()
    return ""


def _apply_sidebar_overrides(dialog: "QFileDialog", labels: dict, icons: dict) -> None:
    """Текст smb://-закладок в сайдбаре — метки Nemo (labels: путь → метка),
    дискам — иконки диска (icons: путь → "drive"/"net").

    Qt выводит последний компонент пути (имя GVFS-маунта нечитаемое) и папочную
    иконку, публичного API для своих имён/иконок нет; модель — writable
    QStandardItemModel — заменяем текст/иконки подходящих строк после
    setSidebarUrls. setData только при расхождении: вызов идёт и из
    dataChanged-обработчика, без гвардии это бесконечная рекурсия (наш setData
    тоже шлёт dataChanged).
    """
    model = _sidebar_model(dialog)
    if model is None or (not labels and not icons):
        return
    for r in range(model.rowCount()):
        idx = model.index(r, 0)
        local = _row_local_path(model, idx)
        if not local:
            continue
        label = labels.get(local)
        if label and model.data(idx, Qt.DisplayRole) != label:
            model.setData(idx, label, Qt.DisplayRole)
        kind = icons.get(local)
        if kind:
            icon = disk_icon(kind)
            if not icon.isNull():
                current = model.data(idx, Qt.DecorationRole)
                if current is None or current.cacheKey() != icon.cacheKey():
                    model.setData(idx, icon, Qt.DecorationRole)


def _install_sidebar_guard(dialog: "QFileDialog", labels: dict, icons: dict) -> None:
    """Держать метки smb://-закладок и иконки дисков после асинхронной
    перестройки сайдбара.

    Подвох PySide6/Qt: non-native QFileDialog в МОДАЛЬНОМ цикле (exec()) между
    первыми итерациями event loop ПЕРЕЗАПИСЫВАЕТ строки модели сайдбара (тот же
    объект модели, signal dataChanged; show() так не делает) — подставленные
    метки/иконки сбрасываются в basename пути и папочную иконку. Перезапись
    идёт ПО ПУТИ URL строки (не по индексу) — заголовочные строки без URL Qt
    не трогает. Следим за dataChanged и восстанавливаем.
    """
    if not labels and not icons:
        return
    model = _sidebar_model(dialog)
    if model is None:
        return
    model.dataChanged.connect(
        lambda *_args: _apply_sidebar_overrides(dialog, labels, icons))


def _insert_section_headers(model, sections: List[Tuple[str, int]]) -> None:
    """Заголовки секций сайдбара (sections: [(заголовок, число строк)], сверху вниз).

    Заголовок — строка БЕЗ иконки и без URL: QUrlModel::flags() сам её
    отключает (нет DecorationRole → нет ItemIsEnabled) — её нельзя выбрать и
    кликнуть, рисуется серой. Вставка снизу вверх — индексы не сдвигаются.
    """
    pos = model.rowCount()
    for title, count in reversed(sections):
        pos -= count
        item = QStandardItem(title)
        font = QFont(item.font())
        font.setBold(True)
        item.setFont(font)
        model.insertRow(pos, item)


def _compute_sidebar_config() -> dict:
    """Закладки сайдбара: домашняя + XDG-папки + закладки файлового менеджера,
    сгруппированные секциями. Считается один раз на процесс (см. _sidebar_config).

    Секции Домашняя/Папки/Диски/Сеть; дискам — иконка диска вместо папки
    (disk_icon). Классификация дисков — по точке монтирования закладки в
    /proc/mounts (classify_disk): сетевой fstype — «Сеть», иначе под
    /mnt//media/ или переносной fstype — «Диски»; smb://-закладки всегда «Сеть»
    и только если шар подключён через GVFS (gvfs_share_path). Точки /proc/mounts
    как записи не добавляются. smb://-строки получают метку Nemo, т.к. Qt выводит
    последний компонент пути, а имя GVFS-маунта нечитаемое
    (smb-share:server=...,share=...).
    ВАЖНО: биндинг PySide6 6.10 без параметра override ЗАМЕНЯЕТ стандартные
    закладки Qt («Компьютер», домашняя) — поэтому домашнюю папку добавляем сами
    (первой, как в Nemo). Ошибки чтения файлов не фатальны: диалог работает с
    закладками по умолчанию. Что найдено/пропущено — логируется в <data_dir>/log.
    """
    sections: List[Tuple[str, List[str]]] = [
        (tr("sidebar.home"), []),
        (tr("sidebar.folders"), []),
        (tr("sidebar.disks"), []),
        (tr("sidebar.network"), []),
    ]
    seen = set()
    smb_labels: dict = {}
    disk_kinds: dict = {}

    def add(section: int, p: str) -> None:
        key = str(Path(p).resolve())
        if key not in seen:
            seen.add(key)
            sections[section][1].append(p)

    mounts = read_mount_points()
    home = Path.home()
    add(0, str(home))
    try:
        user_dirs = home / ".config" / "user-dirs.dirs"
        if user_dirs.is_file():
            for p in parse_xdg_user_dirs(user_dirs.read_text(encoding="utf-8")):
                add(1, p)
        for rel in _BOOKMARK_CANDIDATES:
            candidate = home / rel
            if not candidate.is_file():
                continue
            content = candidate.read_text(encoding="utf-8")
            raw_lines = [l.strip() for l in content.splitlines() if l.strip()]
            kept_count = 0
            for line in raw_lines:
                uri = line.split()[0]
                local = bookmark_local_path(uri)
                if local is None:
                    continue
                if uri.startswith("smb://"):
                    smb_labels.setdefault(local, _bookmark_label(line))
                    add(3, local)
                    disk_kinds[local] = "net"
                else:
                    kind = classify_disk(local, mounts)
                    if kind == "net":
                        add(3, local)
                        disk_kinds[local] = "net"
                    elif kind == "local":
                        add(2, local)
                        disk_kinds[local] = "drive"
                    else:
                        add(1, local)
                kept_count += 1
            log.info("sidebar: закладки %s: строк=%d принято=%d",
                     candidate, len(raw_lines), kept_count)
    except OSError as exc:
        log.warning("sidebar: ошибка чтения закладок: %s", exc)

    paths = [p for _, entries in sections for p in entries]
    return {
        "paths": paths,
        "labels": smb_labels,
        "icons": disk_kinds,
        "sections": [(title, len(entries)) for title, entries in sections if entries],
    }


def ensure_file_dialog_sidebar(dialog: "QFileDialog") -> None:
    """Применить закладки сайдбара к диалогу (для КАЖДОГО нового диалога).

    Конфигурация (_compute_sidebar_config) считается один раз, но применяется к
    каждому диалогу: Qt строит сайдбар второго и далее диалогов сам — из
    QSettings (restoreWidgetState → setUrls сохранённых URL), без наших меток,
    иконок и секций. setSidebarUrls при этом ЗАМЕНЯЕТ стандартные закладки Qt
    («Компьютер», домашняя) — биндинг PySide6 6.10 без параметра override.
    """
    global _sidebar_config
    if _sidebar_config is None:
        _sidebar_config = _compute_sidebar_config()
    cfg = _sidebar_config
    paths = cfg["paths"]
    if not paths:
        return
    from PySide6.QtCore import QUrl

    dialog.setSidebarUrls([QUrl.fromLocalFile(p) for p in paths])
    model = _sidebar_model(dialog)
    if model is not None:
        _insert_section_headers(model, cfg["sections"])
    _apply_sidebar_overrides(dialog, cfg["labels"], cfg["icons"])
    _install_sidebar_guard(dialog, cfg["labels"], cfg["icons"])


class RaisedFileDialog(_RaiseOnShow, QFileDialog):
    """QFileDialog, который гарантированно виден сверху и сфокусирован.

    На этом хосте Qt открывает файл-диалоги через xdg-desktop-portal-gtk — видимое
    окно принадлежит ПРОЦЕССУ ПОРТАЛА (WM_WINDOW_ROLE=GtkFileChooserDialog, свой
    _NET_WM_PID), а наш виджет с WindowStaysOnTopHint остаётся unmapped (100x30);
    Muffin кладёт модальное окно портала НИЖЕ главного окна (невидимо = «зависание»).
    DontUseNativeDialog заставляет показать НАШ диалог с _NET_WM_STATE_ABOVE,
    который Muffin уважает.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        self.setOption(QFileDialog.Option.HideNameFilterDetails, True)
        ensure_file_dialog_sidebar(self)
        for splitter in self.findChildren(QSplitter):
            if splitter.count() > 0:
                splitter.widget(0).setMinimumWidth(150)
        for tree in self.findChildren(QTreeView):
            header = tree.header()
            header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            header.setSectionsMovable(True)
        for combo in self.findChildren(QComboBox):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(25)
            combo.setMaximumWidth(480)
        hint = self.sizeHint()
        if self.width() > hint.width():
            self.resize(hint)
        screen = self.screen().availableGeometry() if self.screen() else None
        if screen is not None:
            want_w = min(900, max(640, screen.width() - 40))
            want_h = min(580, max(420, screen.height() - 60))
            self.resize(max(self.width(), want_w), max(self.height(), want_h))


class RaisedMessageBox(_RaiseOnShow, QMessageBox):
    """QMessageBox, который гарантированно виден сверху и сфокусирован."""


class RaisedInputDialog(_RaiseOnShow, QInputDialog):
    """QInputDialog, который гарантированно виден сверху и сфокусирован."""


class DropArea(QListWidget):
    """Список файлов с drag&drop из файлового менеджера и перестановкой мышью.

    Путь хранится в UserRole (канонический), текст — человекочитаемый путь.
    """

    files_changed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.model().rowsMoved.connect(self._on_rows_moved)

    def _on_rows_moved(self, *args) -> None:
        self.files_changed.emit()

    def add_paths(self, paths: List[str]) -> int:
        """Добавить файлы (дубликаты по каноническому пути игнорируются)."""
        existing = {self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())}
        added = 0
        for p in paths:
            key = str(Path(p).resolve())
            if key not in existing:
                item = QListWidgetItem(str(p))
                item.setData(Qt.ItemDataRole.UserRole, key)
                self.addItem(item)
                existing.add(key)
                added += 1
        if added:
            self.files_changed.emit()
        return added

    def paths(self) -> List[str]:
        """Пути файлов в текущем порядке списка."""
        return [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]

    def remove_path(self, path: str) -> bool:
        """Убрать файл из списка по (каноническому) пути; True — если нашёлся.

        files_changed срабатывает при удалении — обработчики сверки должны быть
        идемпотентны (источник, связанный с путём, убирают ДОЗВЫВАЮЩИЙ).
        """
        key = str(Path(path).resolve())
        for i in range(self.count() - 1, -1, -1):
            if self.item(i).data(Qt.ItemDataRole.UserRole) == key:
                self.takeItem(i)
                self.files_changed.emit()
                return True
        return False

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Delete and self.selectedItems():
            for item in self.selectedItems():
                self.takeItem(self.row(item))
            self.files_changed.emit()
            return
        super().keyPressEvent(event)

    def _is_url_drag(self, event) -> bool:
        return event.mimeData() is not None and event.mimeData().hasUrls()

    def dragEnterEvent(self, event) -> None:
        if self._is_url_drag(event):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if self._is_url_drag(event):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if self._is_url_drag(event):
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                self.add_paths(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


def build_file_buttons(area: DropArea, on_add: callable, layout: QHBoxLayout) -> None:
    """Кнопки «Добавить файлы…» / «Очистить» рядом со списком."""
    add_btn = QPushButton(tr("op.add_files"))
    add_btn.clicked.connect(on_add)
    clear_btn = QPushButton(tr("op.clear"))

    def _clear() -> None:
        area.clear()
        area.files_changed.emit()

    clear_btn.clicked.connect(_clear)
    layout.addWidget(add_btn)
    layout.addWidget(clear_btn)


def show_error(parent: Optional[QWidget], message: str, file_path: str = "") -> None:
    """Диалог ошибки: причина (как есть) + путь файла, если задан."""
    box = RaisedMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle(tr("error.title"))
    if file_path:
        box.setText("{}\n\n{}".format(message, tr("error.file").format(path=file_path)))
    else:
        box.setText(message)
    box.exec()


def default_result_name(ext: str = ".pdf") -> str:
    """Имя результата в стиле сканера: result_YYYY-MM-DD_HH-MM-SS<ext>.

    ext может быть пустым (OCR: расширение определяется выбранным форматом и
    дописывается pick_output_file из текущего фильтра).
    """
    return "result_{}{}".format(datetime.now().strftime("%Y-%m-%d_%H-%M-%S"), ext)


def default_out_dir() -> str:
    """Каталог сохранения по умолчанию из настроек ("" — не задан).

    Несуществующий каталог (удалён вручную) — как «не задан»: диалог
    открывается в обычной стартовой позиции.
    """
    d = core_config.get_setting("default_dir", "") or ""
    return d if d and os.path.isdir(d) else ""


def suggested_name(ext: str, first_file: Optional[str] = None) -> str:
    """Имя файла результата по настройке save_naming.

    Режим "mask" — core.config.render_name по маске из настроек; пустая маска
    фолбэкается на default-режим (иначе render_name вернёт "result"). ext —
    БЕЗ точки ("" — имя без расширения, как у OCR где формат выбирает фильтр).
    """
    mode = core_config.get_setting("save_naming", "default")
    if mode == "mask":
        mask = core_config.get_setting("name_mask", "") or ""
        if mask:
            return core_config.render_name(mask, first_file, ext)
    return default_result_name("." + ext if ext and not ext.startswith(".") else ext)


def pick_output_file(
    parent: Optional[QWidget],
    suggested: Optional[str] = None,
    file_filter: Optional[str] = None,
    start_dir: Optional[str] = None,
) -> Optional[str]:
    """Диалог «куда сохранить PDF» (None — отмена).

    suggested — предзаполненное имя (None — по настройке save_naming в
    default-режиме result_YYYY-MM-DD_HH-MM-SS.pdf); file_filter — фильтр
    диалога (по умолчанию PDF; OCR передаёт .txt). Каталог открытия: start_dir
    (например, папка открытого файла), иначе default_dir из настроек, если
    задан и существует.
    """
    if suggested is None:
        suggested = suggested_name("pdf")
    dlg = RaisedFileDialog(parent, tr("dialog.save_as"),
                           start_dir or default_out_dir(),
                           file_filter or tr("dialog.pdf_filter"))
    dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    dlg.selectFile(suggested)
    if not dlg.exec():
        return None
    files = dlg.selectedFiles()
    out = files[0] if files else None
    if out and not Path(out).suffix:
        flt = (dlg.selectedNameFilter()
               if hasattr(dlg, "selectedNameFilter") else dlg.currentFilter()) or ""
        m = re.search(r"\*\.(?P<ext>[A-Za-z0-9]+)", flt)
        if m:
            out = "{}.{}".format(out, m.group("ext").lower())
    return out


def pick_output_dir(parent: Optional[QWidget], title_key: str = "dialog.save_to_dir") -> Optional[str]:
    """Диалог «в какой каталог сохранить» (None — отмена).

    Стартовый каталог — default_dir из настроек, если задан и существует.
    """
    dlg = RaisedFileDialog(parent, tr(title_key), default_out_dir())
    dlg.setFileMode(QFileDialog.FileMode.Directory)
    if not dlg.exec():
        return None
    files = dlg.selectedFiles()
    return files[0] if files else None


def mark_converted(area: DropArea, src_path: str, pdf_path: str) -> None:
    """Заменяет документ в списке на сконвертированный PDF (метка «конвертировано»).

    Позиция элемента сохраняется; fires files_changed (страницы операций
    перестраивают превью/миниатюры под новый PDF).
    """
    key = str(Path(src_path).resolve())
    for i in range(area.count()):
        item = area.item(i)
        if item.data(Qt.ItemDataRole.UserRole) == key:
            item.setText("{}{}".format(Path(src_path).name, tr("file.converted_suffix")))
            item.setData(Qt.ItemDataRole.UserRole, str(Path(pdf_path).resolve()))
            break
    area.files_changed.emit()


def single_pdf_widget() -> DropArea:
    """DropArea для операций с одним PDF (лишние файлы заменяют предыдущие)."""
    area = DropArea()

    def _keep_single(*args) -> None:
        while area.count() > 1:
            area.takeItem(0)

    area.files_changed.connect(_keep_single)
    return area



_RECENT_KEY = "recent_files"
_RECENT_LIMIT = 10


def recent_files() -> List[str]:
    """Список недавних файлов (самый свежий первым); нет ключа/битый — []."""
    value = core_config.get_setting(_RECENT_KEY, [])
    return list(value) if isinstance(value, list) else []


def add_recent_file(path: str) -> None:
    """Записать файл в начало списка недавних.

    Канонический абсолютный путь (Path.resolve()), дедуп по нему, не более
    RECENT_LIMIT записей. Битый config/get_setting не должен ронять добавление
    файла в редактор — ошибка записи только логируется."""
    try:
        key = str(Path(path).resolve())
        files = [p for p in recent_files() if p != key]
        files.insert(0, key)
        core_config.set_setting(_RECENT_KEY, files[:_RECENT_LIMIT])
    except OSError:
        log.warning("recent files: запись не удалась", exc_info=True)


def clear_recent_files() -> None:
    """Очистить список недавних файлов."""
    try:
        core_config.set_setting(_RECENT_KEY, [])
    except OSError:
        log.warning("recent files: очистка не удалась", exc_info=True)


__all__ = [
    "DropArea",
    "RaisedFileDialog",
    "RaisedInputDialog",
    "RaisedMessageBox",
    "action_icon",
    "add_recent_file",
    "app_icon",
    "app_icon_label",
    "build_file_buttons",
    "clear_recent_files",
    "conv_dir",
    "is_dark_palette",
    "recent_files",
    "show_error",
    "default_result_name",
    "default_out_dir",
    "suggested_name",
    "pick_output_file",
    "pick_output_dir",
    "single_pdf_widget",
]
