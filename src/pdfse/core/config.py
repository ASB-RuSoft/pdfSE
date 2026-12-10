"""Конфигурация приложения: JSON-хранилище <data_dir>/config.json.

Язык (``lang``) здесь НЕ хранится — он в ведении i18n (см. pdfse.i18n). Ядро
не знает про UI: модуль даёт загрузку/сохранение настроек и генерацию имени
файла результата (``render_name``). Отсутствующий или битый файл конфигурации
не фатален: load_config() всегда возвращает dict с дефолтами, файл чинится
первым save_config().
"""

import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Dict, Iterable, Optional

from pdfse import data_dir

__all__ = [
    "DEFAULTS",
    "config_path",
    "load_config",
    "save_config",
    "get_setting",
    "set_setting",
    "reset_config",
    "render_name",
]

DEFAULTS: Dict[str, Any] = {
    "save_naming": "default",
    "name_mask": "{name}_{date}",
    "default_dir": "",
    "theme": "system",
    "remember_state": True,
    "print_default": "dialog",
    "print_printer": "",
}

_ENUMS: Dict[str, tuple] = {
    "theme": ("system", "light", "dark"),
    "print_default": ("dialog", "direct"),
}

_MAX_BASE_LEN = 120

_TOKEN_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

_BAD_CHARS_RE = re.compile(r"[/\x00]")


def config_path() -> str:
    """Путь к файлу конфигурации."""
    return os.path.join(data_dir(), "config.json")


def load_config() -> Dict[str, Any]:
    """Загрузить конфигурацию; всегда dict со всеми ключами DEFAULTS.

    Нет файла / битый JSON / корень не dict — возвращаются дефолты (без
    исключения). Неверный тип известного ключа → дефолт по этому ключу.
    Файл при этом не меняется: чинится первым save_config().
    """
    cfg = dict(DEFAULTS)
    try:
        with open(config_path(), encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key in DEFAULTS:
        if key not in raw or type(raw[key]) is not type(DEFAULTS[key]):
            continue
        value = raw[key]
        if key in _ENUMS and value not in _ENUMS[key]:
            continue
        cfg[key] = value
    for key, value in raw.items():
        if key not in cfg:
            cfg[key] = value
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    """Сохранить конфигурацию атомарно (temp-файл в том же каталоге + os.replace).

    Неперечислимые значения — заглушка ``str``, чтобы не падать на записи.
    """
    path = config_path()
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_setting(key: str, default: Any = None) -> Any:
    """Значение настройки из config.json; нет ключа — ``default``."""
    return load_config().get(key, default)


def set_setting(key: str, value: Any) -> None:
    """Записать настройку в config.json (load → правка → save)."""
    cfg = load_config()
    cfg[key] = value
    save_config(cfg)


def reset_config() -> None:
    """Удалить config.json (молча, если нет). Язык (файл lang) не трогает."""
    try:
        os.unlink(config_path())
    except FileNotFoundError:
        pass


def _sanitize(base: str) -> str:
    """Вычистить из имени недопустимое: '/', NUL, пробелы по краям, точки в конце."""
    base = _BAD_CHARS_RE.sub("", base)
    return base.strip().rstrip(".")


def render_name(
    mask: str,
    first_file: Optional[str],
    ext: str,
    taken: Optional[Iterable[str]] = None,
    out_dir: Optional[str] = None,
) -> str:
    """Сгенерировать имя файла результата по маске. Файлы НЕ создаются.

    Токены: ``{name}`` — basename первого файла без расширения (None/пусто →
    "result"), ``{date}`` — YYYY-MM-DD, ``{time}`` — HH-MM-SS, ``{seq}`` —
    счётчик с 1. Неизвестные токены сохраняются в строке как есть.

    Санитизация POSIX: вычищаются '/' и NUL, пробелы по краям и точки в
    конце; пустой результат → "result"; базовое имя ≤ 120 символов (обрезка
    справа). ``ext`` без точки, регистр сохраняется; пустой ext — без
    расширения. Коллизия (файл на диске или имя в ``taken``) → перед
    расширением "_1", "_2", ...; при явном ``{seq}`` в маске увеличивается
    он сам.

    Возвращается ИМЯ без каталога — путь склеивает вызывающий. Проверка на
    диске: ``out_dir`` задан → os.path.exists(os.path.join(out_dir, имя)),
    иначе — по cwd (имя относительное). ``taken`` — всегда голые имена.

    Подстановка токенов идёт ДО санитизации и обрезки, иначе дата/время не
    влезут в лимит 120 символов. При авто-суффиксе "_N" основа укорачивается
    с запасом под суффикс — иначе имя упиралось бы в лимит и коллизия не
    разрешалась бы никогда (бесконечный цикл).
    """
    stem = ""
    if first_file:
        stem = os.path.splitext(os.path.basename(str(first_file)))[0]

    def _base(seq: int) -> str:
        m = datetime.now()
        tokens = {
            "name": stem or "result",
            "date": m.strftime("%Y-%m-%d"),
            "time": m.strftime("%H-%M-%S"),
            "seq": str(seq),
        }
        s = _TOKEN_RE.sub(lambda mo: tokens.get(mo.group(1), mo.group(0)), mask)
        return _sanitize(s)[:_MAX_BASE_LEN] or "result"

    suffix = "" if not ext else ".{}".format(ext)
    used = set(taken) if taken is not None else set()

    def _clash(candidate: str) -> bool:
        if candidate in used:
            return True
        path = os.path.join(out_dir, candidate) if out_dir else candidate
        return os.path.exists(path)

    seq_token = "{seq}" in mask
    if not seq_token:
        base = _base(0)
        if not _clash(base + suffix):
            return base + suffix
    else:
        base = _base(0)

    seq = 1
    tag_len = 0
    while True:
        if seq_token:
            candidate = _base(seq) + suffix
        else:
            tag = "_{}".format(seq)
            if len(tag) != tag_len:
                tag_len = len(tag)
                base = _base(0)[: _MAX_BASE_LEN - tag_len] or "result"
            candidate = base + tag + suffix
        if not _clash(candidate):
            return candidate
        seq += 1
