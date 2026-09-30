"""Build the messenger named by ``messenger.type`` in the configuration.

The transports are imported lazily: ``discord.py`` is only loaded when a Discord messenger is asked for, so
message-free commands and the tests stay fast and free of the gateway dependency.
"""

from __future__ import annotations

from adw.config import AdwConfig
from adw.errors import SetupError
from adw.messaging.base import CommandSink, Messenger


def build_messenger(cfg: AdwConfig, *, commands: CommandSink | None = None, observe_only: bool = False) -> Messenger:
    """``observe_only`` builds a transport that reads and posts but registers no user commands: for a second
    process (``adw status``, ``adw cancel``, the dashboard in observe mode) beside a serving runtime.
    ``commands`` is the runtime that serves user commands; it may also be assigned to
    ``messenger.commands`` after construction, as the CLI does once the runtime exists."""
    kind = cfg.messenger.type
    if kind == "discord":
        from adw.messaging.discord_transport import DiscordMessenger

        return DiscordMessenger(cfg.messenger.discord, commands, register_commands=not observe_only)
    if kind == "memory":
        from adw.messaging.memory_transport import InMemoryMessenger

        return InMemoryMessenger()
    raise SetupError(f"messenger.type: unknown messenger {kind!r}")
