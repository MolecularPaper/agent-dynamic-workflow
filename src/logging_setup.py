"""Log handlers of the ADW processes: stderr as always, plus an optional file (``logging.file``).

The file handler takes this package's records only (loggers named ``src.*``), at ``logging.level``, and redacts
the values of secret-named environment variables (a provider error can quote a URL that carries a key). The
stderr handler keeps the level the command line chose: enabling the file never makes the terminal more verbose.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# every module logs under its own name (``logging.getLogger(__name__)``), so the package name is their common root
_PACKAGE_LOGGER = __name__.partition(".")[0]
_files: dict[Path, logging.Handler] = {}


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, redact: Callable[[str], str]) -> None:
        super().__init__(fmt)
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        return self._redact(super().format(record))


def configure_stderr(verbose: bool) -> None:
    """``basicConfig`` as before, with the stderr handler's level pinned so that a file handler that lowers the
    root level (``enable_file``) changes nothing on the terminal."""
    level = logging.INFO if verbose else logging.WARNING
    logging.basicConfig(level=level, format=FORMAT)
    for handler in logging.getLogger().handlers:
        if handler.level == logging.NOTSET and not isinstance(handler, logging.FileHandler):
            handler.setLevel(level)


def enable_file(path: Path | None, level: str = "INFO") -> logging.Handler | None:
    """Add (once per path) a redacting ``FileHandler`` for this package's records; returns it for
    ``disable_file``."""
    if path is None:
        return None
    # late import: src.secrets imports src.config, and the entry point imports this module to set up stderr first
    from src.secrets import redact

    path = path.resolve()
    if path in _files:
        return _files[path]
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setLevel(getattr(logging, level))
    handler.addFilter(logging.Filter(_PACKAGE_LOGGER))
    handler.setFormatter(RedactingFormatter(FORMAT, redact))
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > handler.level:
        root.setLevel(handler.level)
    _files[path] = handler
    return handler


def disable_file(handler: logging.Handler | None) -> None:
    if handler is None:
        return
    logging.getLogger().removeHandler(handler)
    handler.close()
    for path, known in list(_files.items()):
        if known is handler:
            del _files[path]
