"""Фоновые операции: QRunnable/QThreadPool, прогресс, отмена.

OperationWorker оборачивает чистую функцию core:
- выполняется в worker-потоке (UI не подвешивается на больших документах);
- сигнал progress(stage, percent) — если функция принимает on_progress(done, total);
- отмена через threading.Event — передаётся функции как cancel_event, если она его
  принимает (core проверяет событие между страницами/файлами);
- ошибки: PdfStudioError → failed(message, file), прочие → failed(str(exc), "");
- логирование start/finish/duration.

Важно: QPixmap/QImage создаются только в GUI-потоке — worker возвращает
не-Qt-объекты (пути, fitz.Pixmap и т.п.).
"""

import inspect
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from PySide6.QtCore import QObject, QRunnable, Signal

from ..core import PdfStudioError

log = logging.getLogger(__name__)


class WorkerSignals(QObject):
    """Сигналы фоновой операции."""

    progress = Signal(str, int)
    finished_ok = Signal(object)
    failed = Signal(str, str)
    cancelled = Signal()


class OperationWorker(QRunnable):
    """Обёртка над функцией core для выполнения в QThreadPool."""

    def __init__(
        self,
        func: Callable[..., Any],
        args: Tuple[Any, ...] = (),
        kwargs: Optional[Dict[str, Any]] = None,
        name: str = "операция",
    ) -> None:
        super().__init__()
        self.func = func
        self.args = tuple(args)
        self.kwargs: Dict[str, Any] = dict(kwargs or {})
        self.name = name
        self.signals = WorkerSignals()
        self._cancel_event = threading.Event()
        self.setAutoDelete(True)

    def cancel(self) -> None:
        """Запросить отмену (core-функции проверяют событие между шагами)."""
        self._cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        log.info("worker start: %s", self.name)
        t0 = time.monotonic()
        if self.cancelled:
            log.info("worker skipped (cancelled before start): %s", self.name)
            self._emit(self.signals.cancelled)
            return
        params = inspect.signature(self.func).parameters
        if "cancel_event" in params and "cancel_event" not in self.kwargs:
            self.kwargs["cancel_event"] = self._cancel_event
        if "on_progress" in params and "on_progress" not in self.kwargs:
            self.kwargs["on_progress"] = self._emit_progress
        try:
            result = self.func(*self.args, **self.kwargs)
        except PdfStudioError as exc:
            log.error("worker failed: %s (%.3f s): %s", self.name, time.monotonic() - t0, exc.message)
            if not self.cancelled:
                self._emit(self.signals.failed, exc.message, exc.file or "")
        except Exception as exc:
            log.exception("worker failed: %s (%.3f s)", self.name, time.monotonic() - t0)
            if not self.cancelled:
                self._emit(self.signals.failed, str(exc), "")
        else:
            log.info("worker finish: %s (%.3f s)", self.name, time.monotonic() - t0)
            if not self.cancelled:
                self._emit(self.signals.finished_ok, result)
        finally:
            if self.cancelled:
                self._emit(self.signals.cancelled)

    def _emit(self, signal, *args: Any) -> None:
        """Эмит сигнала. Окно-приёмник могло быть разрушено, пока операция ещё
        выполняется в worker-потоке (скан/запрос опций): emit на удалённый QObject
        бросает RuntimeError — глотаем, сигнал некуда слать."""
        try:
            signal.emit(*args)
        except RuntimeError:
            log.debug("signal emit skipped (receiver gone): %s", self.name)

    def _emit_progress(self, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else 100
        self.signals.progress.emit(self.name, min(100, max(0, percent)))


__all__ = ["OperationWorker", "WorkerSignals"]
