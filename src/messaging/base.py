"""Messenger port. The messenger is the only channel between agents and the only ledger."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Protocol

from src.domain.envelope import Envelope, StoredMessage

MessageHandler = Callable[[StoredMessage], Awaitable[None]]


class CommandSink(Protocol):
    """What a transport needs from the runtime to serve user commands (slash commands, the dashboard).

    Defined here, next to the port, so a transport never has to import the runtime and the runtime never
    has to import a transport.
    """

    async def start_run(self, base_branch: str, instruction: str, requested_by: str) -> str: ...
    async def answer(self, run: str | None, text: str, budget_usd: float | None) -> str: ...
    async def cancel(self, run: str) -> str: ...
    async def status(self, run: str | None) -> list[str]: ...  # the sections of the reply
    async def resume_command(self, run: str) -> str: ...


async def _ignore_message(_: StoredMessage) -> None:
    """Handler for a process that only reads and posts (the desktop application in observe mode)."""


class Messenger(ABC):
    #: The runtime serving user commands, when this transport exposes any (Discord slash commands). Set by the
    #: process that owns the runtime once it exists; transports without user commands simply ignore it.
    commands: CommandSink | None = None
    #: Whether ``start`` may be called again after ``close`` on the same object (the desktop app then keeps the
    #: transport, and its history, across runtime restarts). A Discord client cannot restart after closing.
    reusable: bool = False
    #: Whether ``load_run``/``history`` read a local store (a file, this process's memory): cheap enough for the
    #: runtime to look at many runs at start. Discord's history is a scan of the project's category per run.
    local_history: bool = False

    @abstractmethod
    async def start(self, on_message: MessageHandler) -> None:
        """Begin delivering every observed protocol message (including our own posts)."""

    async def observe(self) -> None:
        """``start`` without processing anything: the transport connects, loads and posts, no agent runs."""
        await self.start(_ignore_message)

    @abstractmethod
    async def post(self, env: Envelope) -> str:
        """Publish an envelope; returns the transport message id."""

    @abstractmethod
    async def ack(self, run: str, env_id: str) -> None:
        """Mark a message as processed by its recipient (Discord: ✅ reaction)."""

    @abstractmethod
    async def history(self, run: str) -> list[StoredMessage]:
        """All protocol messages of a run observed so far, in posting order."""

    async def load_run(self, run: str) -> None:
        """Fetch the run's history from the server (used when resuming)."""
        return None

    async def list_runs(self) -> list[str]:
        return []

    async def check_deletable(self, run: str) -> None:
        """Raise ``RunDeletionRefused`` when the transport can tell beforehand that ``delete_run`` would fail.
        Asked before anything of the run is deleted."""
        return None

    @abstractmethod
    async def delete_run(self, run: str) -> None:
        """Delete the run's history for good: the operator deleted the run. Raises ``RunDeletionRefused`` when
        the history cannot be deleted; the run is then still listed, so the deletion can be asked for again."""

    async def notify(self, text: str) -> None:
        """Tell the operator ``text`` in the place the operator types the commands (Discord: the control
        channel). It is not a protocol message: no agent receives it and no run's history holds it. A transport
        without such a place does nothing."""
        return None

    async def close(self) -> None:
        """Release transport resources."""
        return None
