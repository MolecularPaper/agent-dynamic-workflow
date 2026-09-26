"""Messenger port. The messenger is the only channel between agents and the only ledger."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from adw.domain.envelope import Envelope, StoredMessage

MessageHandler = Callable[[StoredMessage], Awaitable[None]]


class Messenger(ABC):
    @abstractmethod
    async def start(self, on_message: MessageHandler) -> None:
        """Begin delivering every observed protocol message (including our own posts)."""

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

    async def close(self) -> None:
        """Release transport resources."""
        return None
