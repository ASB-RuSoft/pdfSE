"""Точка входа pdfSE: аргументы, логирование, инициализация (в т.ч. HEIF), GUI.

Запуск:  python -m pdfse [--version] [--smoke] [-v] [файлы…]
"""

import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import List, Optional

from . import full_version, data_dir
from .core import heif
from .i18n import load_language, set_language, tr


def _rotate_log_on_new_build() -> None:
    """Ротация лога при смене сборки (вызывается ДО setup_logging).

    На анализ присылают ~/.local/share/pdfse/log — он не должен смешивать
    записи разных сборок. Если последняя строка «запуск» в логе написана
    другой версией, файл уходит в log.prev (одна копия, дальше перезаписывается),
    а каталог diag/ (в нём старая сборка писала отдельный диагностический лог)
    удаляется целиком. %post для этого не подходит: любой %post + .so Qt в
    venv даёт rpmlint postin-without-ldconfig (ошибки), поэтому чистка при
    старте, от имени пользователя.
    """
    import re
    import shutil

    try:
        path = data_dir()
        log_file = os.path.join(path, "log")
        if not os.path.isfile(log_file):
            return
        last_launch = None
        with open(log_file, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.search(r"pdfSE (\S+) запуск", line)
                if m:
                    last_launch = m.group(1)
        if last_launch is None or last_launch == full_version():
            return
        os.replace(log_file, log_file + ".prev")
        diag_dir = os.path.join(path, "diag")
        if os.path.isdir(diag_dir):
            shutil.rmtree(diag_dir, ignore_errors=True)
    except OSError:
        pass


def setup_logging(verbose: bool = False) -> None:
    """Логирование: файл <data_dir>/log с ротацией + stderr.

    Ротация обязательна: приложение живёт годами, обычный FileHandler растёт
    бесконечно и захламляет рабочие станции пользователей. Лимит — 1 МБ на
    файл, 3 бэкапа (итого ≤ ~4 МБ). ОДИН файл: в него попадают события работы
    (воркеры, диалоги, загрузка источников) и необработанные исключения — это
    единственный диагностический артефакт приложения.
    """
    try:
        path = data_dir()
        os.makedirs(path, exist_ok=True)
        handlers: List[logging.Handler] = [
            RotatingFileHandler(
                os.path.join(path, "log"),
                maxBytes=1_000_000,
                backupCount=3,
                encoding="utf-8",
            ),
            logging.StreamHandler(sys.stderr),
        ]
    except OSError:
        handlers = [logging.StreamHandler(sys.stderr)]
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _excepthook(exc_type: type, exc_value: BaseException, exc_tb) -> None:
    """Необработанные исключения — в лог (а не только в stderr).

    Без этого трейсбек виден только при запуске из терминала; пользователь,
    запустивший приложение из меню, его не увидит, а в присланном логе будет
    просто «тишина» — о сбое в логе нет ни одной строки.
    """
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    logging.getLogger("pdfse").error(
        "необработанное исключение: %s", exc_value,
        exc_info=(exc_type, exc_value, exc_tb))


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pdfse", description=tr("app.name"))
    parser.add_argument("--version", action="store_true", help="показать версию и выйти")
    parser.add_argument(
        "--smoke", action="store_true", help="дымовой тест GUI (offscreen-совместимо) и выход"
    )
    parser.add_argument(
        "--screenshot", metavar="FILE",
        help="рендер окна в PNG (offscreen-совместимо) и выход; экран — через --tile"
    )
    parser.add_argument(
        "--tile", metavar="KEY",
        help="экран для --screenshot: pages, pdf2img, compress, password "
              "(без него — стартовый экран)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="отладочный уровень лога")
    parser.add_argument("files", nargs="*", help="входные файлы")
    return parser.parse_args(argv)


def run_smoke() -> int:
    """Создаёт окно, обрабатывает события, закрывает. Возвращает 0 при успехе."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QLabel, QMainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    win = QMainWindow()
    win.setWindowTitle(tr("hello.window.title"))
    label = QLabel(tr("hello.label"))
    win.setCentralWidget(label)
    win.resize(520, 120)
    win.show()
    QTimer.singleShot(150, app.quit)
    app.exec()
    return 0


def run_screenshot(out_path: str, tile: Optional[str] = None) -> int:
    """Рендерит главное окно (или указанный экран) в PNG и выходит.

    Работает с QT_QPA_PLATFORM=offscreen — дисплей не нужен (визуальные тесты,
    приёмка). tile — ключ из TILES (pages, pdf2img, …); без него — стартовый экран.
    """
    from PySide6.QtWidgets import QApplication

    from .ui.main_window import TILES, MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow()
    if tile is not None:
        keys = [key for key, _t, _d in TILES]
        if tile not in keys:
            print("unknown screen: {} (available: {})".format(tile, ", ".join(keys)), file=sys.stderr)
            return 2
        win.open_operation(tile)
    win.resize(1024, 720)
    win.show()
    app.processEvents()
    if not win.grab().save(out_path):
        print("failed to save screenshot: {}".format(out_path), file=sys.stderr)
        return 1
    print(out_path)
    return 0


def run_gui(initial_files: Optional[List[str]] = None) -> int:
    """Запуск GUI-мастера операций."""
    from PySide6.QtWidgets import QApplication

    from .core import config as core_config
    from .ui import theme
    from .ui.common import app_icon
    from .ui.main_window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    cfg = core_config.load_config()
    theme.apply_theme(app, cfg["theme"])
    initial_page = None
    if not initial_files and cfg.get("remember_state", True):
        last = cfg.get("last_page")
        if isinstance(last, str) and last:
            initial_page = last
    app.setWindowIcon(app_icon())
    win = MainWindow(initial_files=initial_files, initial_page=initial_page)
    win.show()
    return app.exec()


def main(argv: Optional[List[str]] = None) -> int:
    set_language(load_language())
    args = parse_args(argv)
    if args.version:
        print(full_version())
        return 0
    _rotate_log_on_new_build()
    setup_logging(args.verbose)
    sys.excepthook = _excepthook
    log = logging.getLogger("pdfse")
    log.info("pdfSE %s запуск (pid=%d)", full_version(), os.getpid())
    heif.init_heif()
    if args.smoke:
        return run_smoke()
    if args.screenshot:
        return run_screenshot(args.screenshot, tile=args.tile)
    return run_gui(initial_files=args.files or None)


if __name__ == "__main__":
    sys.exit(main())
