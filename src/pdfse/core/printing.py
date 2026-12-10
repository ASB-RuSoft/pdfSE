"""Отправка PDF на печать через CUPS (lp/lpstat) + опции из PPD очереди.

Внешние процессы, новых Python-зависимостей нет; lp/lpstat — клиент CUPS,
стоящий в AlterOS вместе с cups (как scanimage для SANE). Опции принтера
берутся из PPD очереди напрямую (файл / HTTP-ресурс сервера CUPS), а НЕ через
lpoptions: в CUPS 2.3.x `lpoptions -l` листит опции принтера ПО УМОЛЧАНИЮ
(-p при этом игнорируется), а `-d` переписывает user-default в
~/.cups/lpoptions — оба флага для чтения опций конкретной очереди негодны.
"""

import http.client
import logging
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Union
from urllib.parse import quote

from . import PdfStudioError

log = logging.getLogger(__name__)

PathLike = Union[str, Path]

LP_TIMEOUT_SEC = 30

_PPD_DIR = "/etc/cups/ppd"
_CUPS_TCP_HOST = "localhost"
_CUPS_TCP_PORT = 631
_CUPS_UNIX_SOCKET = "/run/cups/cups.sock"

_UNAVAILABLE_STATES = {"not ready", "disabled", "unavailable", "paused"}


def cups_available() -> bool:
    """Клиент CUPS (lp/lpstat) есть в PATH."""
    return shutil.which("lp") is not None and shutil.which("lpstat") is not None


def _run_lpstat(args: List[str], timeout: int):
    """lpstat с LC_ALL=C.

    Строка «system default destination: …» локализуется (в ru_RU — «назначение
    системы по умолчанию») — без C-локали её не распознать. Имена очередей CUPS
    локализацией не зависят, принудительный C на список имён не влияет.
    """
    env = dict(os.environ, LC_ALL="C")
    try:
        return subprocess.run(["lpstat"] + args, capture_output=True, text=True,
                              timeout=timeout, env=env)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


class _UnixCupsConnection(http.client.HTTPConnection):
    """HTTP-соединение CUPS через доменный сокет (TCP 631 может не слушаться).

    http.client сам по себе unix-сокеты не умеет — переопределяем connect().
    """

    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _fetch_ppd_http(printer: str, timeout: int) -> Optional[str]:
    """PPD очереди с сервера CUPS: GET /printers/<имя>.ppd.

    Сначала TCP localhost:631, затем доменный сокет (на нём cupsd слушает,
    когда TCP отключён). Ответ не 200/пустой — PPD у очереди нет.
    """
    resource = "/printers/{}.ppd".format(quote(printer, safe=""))
    conns: List[http.client.HTTPConnection] = [
        http.client.HTTPConnection(_CUPS_TCP_HOST, _CUPS_TCP_PORT, timeout=timeout)]
    if os.path.exists(_CUPS_UNIX_SOCKET):
        conns.append(_UnixCupsConnection(_CUPS_UNIX_SOCKET, float(timeout)))
    last_error: Optional[object] = None
    for conn in conns:
        try:
            conn.request("GET", resource)
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
            continue
        finally:
            conn.close()
        if resp.status == 200 and data:
            return data.decode("utf-8", "replace")
        log.warning("printer_options(%r): сервер CUPS не отдал PPD (HTTP %s)",
                    printer, resp.status)
        return None
    log.warning("printer_options(%r): сервер CUPS недоступен (%s)",
                printer, last_error)
    return None


def _fetch_ppd_text(printer: str, timeout: int) -> Optional[str]:
    """Текст PPD очереди: файл <serverroot>/ppd/<имя>.ppd (если читается),
    иначе — с сервера CUPS по HTTP."""
    path = Path(_PPD_DIR) / (printer + ".ppd")
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return _fetch_ppd_http(printer, timeout)


def _parse_ppd(text: str) -> List[Dict[str, object]]:
    """Опции из текста PPD (то же, что показывает `lpoptions -l`).

    Формат строк PPD различается по вендорам: *OpenUI *Имя/Подпись: тип и
    *OpenUI "Имя/Подпись": тип; значения — *Имя Значение/Подпись: команда.
    PageRegion (легаси-алиас PageSize) пропускается, как в lpoptions -l.
    """
    defaults: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("*Default"):
            continue
        body = line[1:]
        dname, sep, value = body.partition(":")
        if not sep:
            continue
        dname = dname[len("Default"):].strip()
        value = value.strip()
        if dname and value and dname not in defaults:
            defaults[dname] = value

    opts: List[Dict[str, object]] = []
    by_name: Dict[str, Dict[str, object]] = {}
    stack: List[Optional[str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("*"):
            continue
        body = line[1:]
        if body.startswith("OpenUI"):
            rest = body[len("OpenUI"):].lstrip()
            head: Optional[str] = None
            if rest.startswith('"'):
                end = rest.find('"', 1)
                if end > 0:
                    head = rest[1:end]
            else:
                head, _, _ = rest.partition(":")
                head = head.strip()
                if head.startswith("*"):
                    head = head[1:].strip()
            stack.append(None)
            if not head or "/" not in head:
                continue
            name, _, label = head.partition("/")
            name = name.strip().strip('"').strip()
            if not name or name.lower() == "pageregion":
                continue
            opt = by_name.get(name)
            if opt is None:
                opt = {"name": name, "label": label.strip() or name,
                       "values": [], "default": None}
                by_name[name] = opt
                opts.append(opt)
            stack[-1] = name
        elif body.startswith("CloseUI"):
            if stack:
                stack.pop()
        else:
            if not stack or stack[-1] is None:
                continue
            name, sep, tail = body.partition(" ")
            if not sep or not tail.strip():
                continue
            value, _, _label = tail.partition("/")
            value = value.split(":", 1)[0].strip()
            name = name.strip()
            if name != stack[-1] or not value:
                continue
            opt = by_name.get(name)
            if opt is None or value in opt["values"]:
                continue
            opt["values"].append(value)

    result: List[Dict[str, object]] = []
    for opt in opts:
        values = opt["values"]
        if not values:
            continue
        default = defaults.get(str(opt["name"]))
        if default not in values:
            default = values[0]
        opt["default"] = default
        result.append(opt)
    return result


def printer_options(printer: str, timeout: int = 15) -> List[Dict[str, object]]:
    """Опции принтера из PPD очереди — что реально можно настроить.

    Возвращает [{"name", "label", "values": [...], "default"}, ...] для
    динамического UI диалога печати: name — ключ для `-o name=value`, label —
    человекочитаемое имя, default — значение по умолчанию (первое, если в PPD
    не задано). Пусто — PPD недоступен / опций нет. Внешние процессы при этом
    не запускаются и конфиг CUPS не затрагивается.
    """
    text = _fetch_ppd_text(printer, timeout)
    if text is None:
        return []
    return _parse_ppd(text)


def default_printer(timeout: int = 10) -> Optional[str]:
    """Принтер системы по умолчанию (`lpstat -d`); None — не задан/нет CUPS."""
    if not cups_available():
        return None
    proc = _run_lpstat(["-d"], timeout)
    if proc is None or proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("system default destination:"):
            name = line.split(":", 1)[1].strip()
            return name or None
    return None


def _printer_states(timeout: int) -> Dict[str, str]:
    """Состояния принтеров из `lpstat -p`: {имя: состояние} (idle/busy/not ready/…).

    Строка вида «printer NAME is idle.  enabled since …»; имя может содержать
    пробелы — берём всё до « is ». Пусто — lpstat не дал состояний (тогда в
    list_printers ничего не скрываем).
    """
    proc = _run_lpstat(["-p"], timeout)
    states: Dict[str, str] = {}
    if proc is None or proc.returncode != 0:
        return states
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("printer "):
            continue
        name, sep, state_str = line[len("printer "):].partition(" is ")
        if not sep:
            continue
        state = state_str.split(".", 1)[0].strip().lower()
        states[name.strip()] = state
    return states


def _printer_devices(timeout: int) -> Dict[str, str]:
    """URI устройств из `lpstat -v`: {имя очереди: uri} (строка «device for NAME: URI»).

    Пусто — lpstat не дал (тогда list_printers дедупликацию не делает). Имя может
    содержать пробелы; URI пробелов не содержит, поэтому разделитель — первое
    «: » (имена очередей с «: » внутри — патология CUPS, не поддерживается).
    """
    proc = _run_lpstat(["-v"], timeout)
    devices: Dict[str, str] = {}
    if proc is None or proc.returncode != 0:
        return devices
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("device for "):
            continue
        name, sep, uri = line[len("device for "):].partition(": ")
        if not sep or not uri.strip():
            continue
        devices[name.strip()] = uri.strip()
    return devices


def _device_identity(uri: str) -> Optional[str]:
    """Идентификатор физического устройства по URI: IP (сетевые) или серийник (USB).

    cups-browsed авто-добавляет дублирующие очереди найденных по сети принтеров —
    они отвечают idle/ready, фильтр по состоянию их не скрывает, и в списке
    «больше принтеров, чем подключено». IP/serial извлекаются из query-параметров
    (hp:/net/…?ip=…, hp:/usb/…?serial=…), иначе — host из URI вида scheme://host:port;
    не извлечь — полное URI (дедупликация только по точному совпадению).
    """
    query = uri.split("?", 1)[1] if "?" in uri else ""
    for part in query.split("&"):
        for key in ("ip=", "serial="):
            if part.startswith(key) and len(part) > len(key):
                return part[len(key):].strip().lower()
    if "://" in uri:
        host = uri.split("://", 1)[1].split("/", 1)[0]
        host = host.rsplit("@", 1)[-1]
        if ":" in host:
            host = host.rsplit(":", 1)[0]
        if host:
            return host.lower()
    return uri or None


def _dedupe_by_device(printers: List[str], timeout: int,
                      prefer: Optional[str] = None) -> List[str]:
    """Одна очередь на физическое устройство (см. _device_identity).

    Среди дублей сохраняется prefer (принтер по умолчанию), если он есть, —
    иначе первый в списке. lpstat -v без URI — дедупликация невозможна, все как есть.
    """
    devices = _printer_devices(timeout)
    if not devices:
        return printers
    ordered = list(printers)
    if prefer in ordered:
        ordered.remove(prefer)
        ordered.insert(0, prefer)
    seen = set()
    result: List[str] = []
    for name in ordered:
        uri = devices.get(name)
        if uri is None:
            result.append(name)
            continue
        ident = _device_identity(uri)
        if ident in seen:
            continue
        seen.add(ident)
        result.append(name)
    return result


def _norm_printer_name(name: str) -> str:
    """Имя очереди для сравнения: нижний регистр, пробелы → подчёркивания.

    CUPS считает «HP LaserJet M609» и «HP_LaserJet_M609» РАЗНЫМИ очередями (пробел
    и подчёркивание — разные символы имени), а cups-browsed умеет авто-добавить
    дубль с подчёркиваниями; для человека это один и тот же принтер.
    """
    return name.strip().lower().replace(" ", "_")


def list_printers(timeout: int = 10) -> List[str]:
    """Принтеры системы для выбора: принтер по умолчанию (`lpstat -d`) первым,
    если он есть; остальные — по имени. Имена берутся только из `lpstat -p`
    (состояния) и `lpstat -v` (устройства): очередь без состояния и устройства —
    призрачная авто-очередь cups-browsed, печатать на неё нельзя; `lpstat -e` не
    используется (он листит ещё и классы печати). Скрываются недоступные
    (not ready/disabled/unavailable/paused) и дублирующие очереди одного
    физического устройства.

    Если системный принтер по умолчанию не в списке (например, он сам — призрачный
    дубль), первым выводится его «близнец» — очередь с тем же нормализованным именем
    (_norm_printer_name). Имена могут содержать пробелы. Пусто — принтеров нет,
    клиента CUPS нет или lpstat не ответил.
    """
    if not cups_available():
        return []
    states = _printer_states(timeout)
    devices = _printer_devices(timeout)
    printers: List[str] = []
    for name in list(states) + list(devices):
        if name and name not in printers:
            printers.append(name)
    if not printers:
        return []
    if states:
        available = [p for p in printers if states.get(p, "") not in _UNAVAILABLE_STATES]
        if available:
            printers = available
    default = default_printer(timeout)
    printers = _dedupe_by_device(printers, timeout, prefer=default)
    first = default if default in printers else None
    if first is None and default:
        nd = _norm_printer_name(default)
        first = next((p for p in printers if _norm_printer_name(p) == nd), None)
    if first is not None:
        return [first] + sorted(p for p in printers if p != first)
    return sorted(printers)


def print_pdf_options(
    pdf: PathLike,
    printer: str,
    options: Optional[Dict[str, str]] = None,
    copies: int = 1,
    page_ranges: Optional[str] = None,
    timeout: int = LP_TIMEOUT_SEC,
) -> None:
    """Отправить PDF на принтер с опциями (`lp -d PRINTER [-o k=v …] файл`).

    options — {имя PPD-опции: значение} (из printer_options; пусто/None — как
    есть), copies — копии (-n, 1 — флаг не ставится), page_ranges — диапазон
    («1-3,5»; None/пусто — все). Ошибки — PdfStudioError с первой строкой stderr.
    """
    if not cups_available():
        raise PdfStudioError("Клиент CUPS (lp) не найден")
    if not printer:
        raise PdfStudioError("Принтер не выбран")
    path = Path(pdf)
    if not path.is_file():
        raise PdfStudioError("Файл не найден: {}".format(path), file=str(path))
    cmd = ["lp", "-d", printer]
    for name, value in (options or {}).items():
        if value:
            cmd += ["-o", "{}={}".format(name, value)]
    if copies and copies > 1:
        cmd += ["-n", str(copies)]
    if page_ranges:
        cmd += ["-o", "page-ranges={}".format(page_ranges)]
    cmd.append(str(path))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise PdfStudioError("Клиент CUPS (lp) не найден") from exc
    except subprocess.TimeoutExpired as exc:
        raise PdfStudioError(
            "Запрос на печать превысил {} с".format(timeout), file=str(path)
        ) from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        first = err.splitlines()[0] if err else "неизвестная ошибка"
        raise PdfStudioError("Ошибка печати: {}".format(first), file=str(path))


def print_pdf(pdf: PathLike, printer: str, timeout: int = LP_TIMEOUT_SEC) -> None:
    """Отправить PDF на указанный принтер (`lp -d PRINTER файл`) — без опций."""
    print_pdf_options(pdf, printer, timeout=timeout)


__all__ = ["cups_available", "default_printer", "list_printers", "printer_options",
           "print_pdf", "print_pdf_options", "norm_printer_name"]


def norm_printer_name(name: str) -> str:
    return _norm_printer_name(name)
