"""Импорт из сканера (SANE/scanimage) и камеры (V4L2 через ffmpeg).

Оба устройства вызываются внешними процессами — новых Python-зависимостей нет;
RPM требует sane-backends (scanimage) и ffmpeg (камера). Результат — PNG-файл,
который GUI кладёт в список файлов редактора.
"""

import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]

SCAN_TIMEOUT_SEC = 300
BATCH_TIMEOUT_SEC = 1800
CAMERA_TIMEOUT_SEC = 60
CAMERA_WARMUP_SEC = 0.75
SCAN_MAX_ATTEMPTS = 3
SCAN_RETRY_DELAY_SEC = 3

_QUOTE_CHARS = "`\"'"


def _strip_shell_quotes(name: str) -> str:
    """Снять одну пару окружающих shell-кавычек (backtick/апостроф/двойные)."""
    if len(name) >= 2 and name[0] in _QUOTE_CHARS and name[-1] in _QUOTE_CHARS:
        return name[1:-1]
    return name


def scanimage_available() -> bool:
    """Бинарник scanimage (SANE) есть в PATH."""
    return shutil.which("scanimage") is not None


def ffmpeg_available() -> bool:
    """Бинарник ffmpeg есть в PATH (нужен для камеры)."""
    return shutil.which("ffmpeg") is not None


def list_scanner_devices(timeout: int = 30) -> List[str]:
    """Список устройств SANE (разбор вывода `scanimage -L`).

    Формат строки: "device <имя> is a <описание>" или "no devices are found."
    Возвращает имена устройств (без описаний); пусто — сканеров нет.
    """
    if not scanimage_available():
        return []
    try:
        proc = subprocess.run(
            ["scanimage", "-L"], capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.warning("scanimage -L не выполнен: %s", exc)
        return []
    devices = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("device "):
            continue
        name = line[len("device "):]
        if " is a " in name:
            name = name.split(" is a ", 1)[0]
        name = _strip_shell_quotes(name.strip())
        if not name:
            continue
        if name.startswith("v4l:"):
            continue
        devices.append(name)
    return devices


_MODE_ALIASES = {
    "color": "color",
    "colour": "color",
    "gray": "gray",
    "grey": "gray",
    "lineart": "lineart",
    "black and white": "lineart",
    "white and black": "lineart",
    "bw": "lineart",
}


def device_options(device: str, timeout: int = 60) -> Dict[str, object]:
    """Возможности устройства SANE:
    {"resolutions": [int], "modes": ["color"|...], "batch": bool}.

    Парсит `scanimage --help -d DEVICE` (строки «--resolution 100|200|300dpi»,
    «--mode Color|Gray» и наличие «--batch» — автоподатчик). Пустые значения —
    определить не удалось (нет устройства/бинарника/таймаут): GUI оставляет
    значения по умолчанию.
    """
    empty: Dict[str, object] = {"resolutions": [], "modes": [], "batch": False}
    if not device or not scanimage_available():
        return empty
    try:
        proc = subprocess.run(
            ["scanimage", "--help", "-d", device],
            capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        log.warning("scanimage --help -d %s не выполнен: %s", device, exc)
        return empty
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        log.warning("scanimage --help -d %s rc=%s: %s", device, proc.returncode,
                    err[0] if err else "")
        return empty

    resolutions: List[int] = []
    modes: List[str] = []
    batch = False
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        m = re.match(r"^--resolution\s+(\S+)", stripped)
        if m:
            for part in m.group(1).split("|"):
                num = re.match(r"^(\d+)", part)
                if num:
                    value = int(num.group(1))
                    if value not in resolutions:
                        resolutions.append(value)
            continue
        m = re.match(r"^--mode\s+(\S+)", stripped)
        if m:
            for part in m.group(1).split("|"):
                key = _MODE_ALIASES.get(part.strip().lower())
                if key and key not in modes:
                    modes.append(key)
            continue
        if re.match(r"^--batch\b", stripped):
            batch = True
    return {"resolutions": resolutions, "modes": modes, "batch": batch}


def _same_scanner_name(saved: str, fresh: str) -> bool:
    """Одно и то же устройство SANE под разными именами?

    airscan WSD: префикс wN/dN в имени — номер СЛОТА устройства в списке
    zeroconf-обнаружения ЭТОГО ПРОЦЕССА (порядок, в котором avahi зарегистрировал
    записи MDNS/WSD). Между запусками scanimage порядок другой — тот же сканер
    получает другой префикс, и сохранённое имя не открывается («device not
    found» → «Invalid argument»). Сравниваем по части после последнего двоеточия
    (само имя устройства)."""
    if saved == fresh:
        return True
    tail = saved.rsplit(":", 1)[-1]
    return bool(tail) and fresh.endswith(":" + tail)


def _run_scan_attempt(cmd: List[str], out: Optional[Path], timeout: int):
    """Одна попытка scanimage; возвращает (ok, текст stderr).

    out=None — batch-режим: scanimage сам пишет файлы в каталог, stdout не нужен."""
    try:
        if out is None:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=timeout)
        else:
            with open(str(out), "wb") as fh:
                proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE,
                                      timeout=timeout)
    except FileNotFoundError as exc:
        raise PdfStudioError(
            "scanimage не найден (установите пакет sane-backends)") from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfStudioError(
            "Сканирование превысило {} с".format(timeout),
            file=str(out) if out is not None else "") from exc
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or b"").decode("utf-8", "replace").strip()


def _scan_with_retry(base_cmd: List[str], out: Optional[Path], device: str,
                     timeout: int) -> Tuple[bool, str]:
    """(ok, текст stderr): одна попытка без -d либо повторные с -d.

    Открытие может упасть с «Invalid argument»/«device not found»: у airscan WSD
    префикс wN в имени меняется между запусками (см. _same_scanner_name). Тогда
    список устройств запрашивается заново (новый процесс — новые номера слотов) и
    пробуются варианты с тем же именем; вариант не найден — повтор с тем же
    именем после паузы (транзиентный сбой open).
    """
    if not device:
        return _run_scan_attempt(base_cmd, out, timeout)
    candidates: List[str] = [device]
    ok = False
    last_err = ""
    for attempt in range(1, SCAN_MAX_ATTEMPTS + 1):
        if not candidates:
            break
        name = candidates.pop(0)
        ok, last_err = _run_scan_attempt(base_cmd + ["-d", name], out, timeout)
        if ok:
            break
        first = last_err.splitlines()[0] if last_err else ""
        if not ("Invalid argument" in last_err or "device not found" in last_err):
            break
        added = False
        for fresh in list_scanner_devices():
            if fresh != name and fresh not in candidates \
                    and _same_scanner_name(device, fresh):
                candidates.append(fresh)
                added = True
        if added:
            log.warning("сканер %s не открылся (%s), вариант из нового списка: %s",
                        device, first, ", ".join(candidates))
        else:
            candidates.append(name)
            log.warning("сканер %s не открылся (%s), попытка %d из %d",
                        device, first, attempt, SCAN_MAX_ATTEMPTS)
            if attempt < SCAN_MAX_ATTEMPTS:
                time.sleep(SCAN_RETRY_DELAY_SEC)
    return ok, last_err


def scan_page(
    device: str,
    out_path: PathLike,
    dpi: int = 300,
    mode: str = "color",
    timeout: int = SCAN_TIMEOUT_SEC,
) -> Path:
    """Отсканировать страницу → PNG (scanimage --format=png).

    mode: "color" | "gray" | "lineart" (чёрно-белый). device — имя из
    list_scanner_devices(); пустая строка — устройство по умолчанию. Повторные
    попытки при сбое открытия — см. _scan_with_retry.
    """
    if not scanimage_available():
        raise PdfStudioError("scanimage не найден (установите пакет sane-backends)")
    if mode not in ("color", "gray", "lineart"):
        raise PdfStudioError(
            "Неизвестный режим сканирования: {} (допустимы color, gray, lineart)".format(mode)
        )
    if dpi < 1 or dpi > 1200:
        raise PdfStudioError("Разрешение вне диапазона 1…1200 dpi: {}".format(dpi))
    out = Path(out_path)
    base_cmd = ["scanimage", "--format=png", "--mode={}".format(mode),
                "--resolution={}".format(dpi)]
    ok, last_err = _scan_with_retry(base_cmd, out, device, timeout)
    if not ok:
        first = last_err.splitlines()[0] if last_err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка сканера: {}".format(first), file=str(out))
    if not out.is_file() or out.stat().st_size == 0:
        raise PdfStudioError("Сканер не вернул изображение", file=str(out))
    return out


def _batch_sort_key(path: Path):
    """Файлы пачки — по номеру в имени (page-001.png, page-002.png, …); бэкенды
    SANE пишут фиксированную ширину счётчика, но на всякий случай сортируем по
    числу, а не строкой (page-10 < page-2 лексикографически)."""
    m = re.search(r"(\d+)\D*$", path.name)
    return (int(m.group(1)) if m else 0, path.name)


def scan_batch(
    device: str,
    out_dir: PathLike,
    dpi: int = 300,
    mode: str = "color",
    timeout: int = BATCH_TIMEOUT_SEC,
) -> List[Path]:
    """Пачка страниц из автоподатчика → PNG в каталог (scanimage --batch).

    Один процесс проглатывает все листы лотка и пишет page-001.png, page-002.png,
    … по порядку; возвращает отсортированный список файлов. Каталог должен быть
    свежим (вызывающий передаёт уникальное имя) — иначе чужие файлы попадут в
    результат. mode/device/повторные попытки — как в scan_page.
    """
    if not scanimage_available():
        raise PdfStudioError("scanimage не найден (установите пакет sane-backends)")
    if mode not in ("color", "gray", "lineart"):
        raise PdfStudioError(
            "Неизвестный режим сканирования: {} (допустимы color, gray, lineart)".format(mode)
        )
    if dpi < 1 or dpi > 1200:
        raise PdfStudioError("Разрешение вне диапазона 1…1200 dpi: {}".format(dpi))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base_cmd = ["scanimage", "--format=png", "--mode={}".format(mode),
                "--resolution={}".format(dpi), "--batch={}".format(str(out / "page"))]
    ok, last_err = _scan_with_retry(base_cmd, None, device, timeout)
    if not ok:
        first = last_err.splitlines()[0] if last_err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка сканера: {}".format(first), file=str(out))
    files = sorted((p for p in out.iterdir() if p.is_file()), key=_batch_sort_key)
    if not files:
        raise PdfStudioError("Сканер не вернул изображения", file=str(out))
    return files


def capture_camera_frame(
    device: str,
    out_path: PathLike,
    timeout: int = CAMERA_TIMEOUT_SEC,
) -> Path:
    """Кадр с камеры V4L2 → PNG.

    ffmpeg держит устройство открытым и выбрасывает первые CAMERA_WARMUP_SEC
    кадров: автоэкспозиция UVC-камеры сходится не мгновенно, и первый кадр
    после открытия тусклее/ярче последующих (см. CAMERA_WARMUP_SEC).
    """
    if not ffmpeg_available():
        raise PdfStudioError("ffmpeg не найден (установите пакет ffmpeg)")
    dev = Path(device)
    if not dev.exists():
        raise PdfStudioError("Устройство камеры не найдено: {}".format(device))
    out = Path(out_path)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "v4l2", "-i", str(dev),
           "-vf", "select=gt(t\\,{})".format(CAMERA_WARMUP_SEC),
           "-frames:v", "1", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise PdfStudioError("ffmpeg не найден (установите пакет ffmpeg)") from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfStudioError(
            "Съёмка с камеры превысила {} с".format(timeout), file=str(out)
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        first = err.splitlines()[0] if err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка камеры: {}".format(first), file=str(out))
    if not out.is_file() or out.stat().st_size == 0:
        raise PdfStudioError("Камера не вернула изображение", file=str(out))
    return out


__all__ = [
    "scanimage_available", "ffmpeg_available", "list_scanner_devices",
    "device_options", "scan_page", "scan_batch",
    "capture_camera_frame",
]
