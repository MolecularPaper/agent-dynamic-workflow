"""Build the messenger named by ``messenger.type`` in the configuration.

The transports are imported lazily: ``discord.py`` is only loaded when a Discord messenger is asked for, so
the tests and a project on another messenger stay fast and free of the gateway dependency.
"""

from __future__ import annotations

from pathlib import Path

from src.config import MESSENGER_DISCORD, MESSENGER_FILE, MESSENGER_MEMORY, AdwConfig
from src.errors import SetupError
from src.i18n import t
from src.messaging.base import CommandSink, Messenger


def build_messenger(cfg: AdwConfig, *, commands: CommandSink | None = None, observe_only: bool = False,
                    project_root: Path | None = None) -> Messenger:
    """``observe_only`` builds a transport that reads and posts but registers no user commands: for a second
    process (the desktop application in observe mode) beside a serving runtime.
    ``commands`` is the runtime that serves user commands; it may also be assigned to
    ``messenger.commands`` after construction, as ``build_app`` does once the runtime exists. ``project_root``
    resolves the file messenger's relative ``messenger.file.dir`` and its default ``<project>`` name."""
    kind = cfg.messenger.type
    if kind == MESSENGER_DISCORD:
        from src.messaging.discord_transport import DiscordMessenger

        return DiscordMessenger(cfg.messenger.discord, commands, category=cfg.discord_category(),
                                register_commands=not observe_only)
    if kind == MESSENGER_MEMORY:
        from src.messaging.memory_transport import InMemoryMessenger

        return InMemoryMessenger()
    if kind == MESSENGER_FILE:
        from src.messaging.file_transport import FileMessenger

        root = project_root or Path(cfg.project)
        return FileMessenger(cfg.ledger_dir(root), fsync=cfg.messenger.file.fsync, exclusive=not observe_only)
    raise SetupError(t("errors.messenger.unknown_type", value=kind, discord=MESSENGER_DISCORD, file=MESSENGER_FILE,
                       memory=MESSENGER_MEMORY))
