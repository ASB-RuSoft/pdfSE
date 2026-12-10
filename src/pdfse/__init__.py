"""pdfSE (PDF Simple Editor) — локальный PDF-редактор для AlterOS."""

import os
from pathlib import Path

__version__ = "0.2.97"
__release__ = "1"


def full_version() -> str:
    """Версия с релизом, как в NEVRA пакета."""
    return "{}-{}".format(__version__, __release__)


def data_dir() -> str:
    """~/.local/share/pdfse (или $XDG_DATA_HOME/pdfse)."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share"
    )
    return os.path.join(base, "pdfse")
