"""In-memory messenger used as a test double.

It mimics the relevant Discord behaviour: posts are delivered back to the
subscriber asynchronously (like gateway echoes), history survives a runtime
restart (the "server" keeps it), and acks are stored on the message. Posts are
encoded/decoded with the real codec so the wire format is exercised.
"""

from __future__ import annotations

import asyncio
import itertools

from src.domain.envelope import Envelope, StoredMessage
from src.messaging.base import MessageHandler, Messenger
from src.messaging.envelope_codec import decode, encode


class InMemoryMessenger(Messenger):
    reusable = True  # close() only detaches: start() may be called again on the same object
    local_history = True

    def __init__(self) -> None:
        self._runs: dict[str, list[StoredMessage]] = {}
        self._ids = itertools.count(1)
        self._queue: asyncio.Queue[StoredMessage] = asyncio.Queue()
        self._handler: MessageHandler | None = None
        self._pump: asyncio.Task | None = None
        self.posts: list[str] = []  # raw rendered posts, for inspection
        self.deliver = True
        # test hook: stop delivering (simulated runtime crash) right after a matching post
        self.pause_after = None

    async def start(self, on_message: MessageHandler) -> None:
        self._handler = on_message
        self.deliver = True
        if self._pump is None or self._pump.done():
            self._pump = asyncio.create_task(self._deliver())

    async def _deliver(self) -> None:
        while True:
            msg = await self._queue.get()
            try:
                if self._handler is not None:
                    await self._handler(msg)
            finally:
                self._queue.task_done()

    async def post(self, env: Envelope) -> str:
        wire = encode(env)
        self.posts.append(wire.content)
        decoded = decode(wire.content, wire.attachments)
        assert decoded is not None and decoded.id == env.id
        msg = StoredMessage(envelope=decoded, message_id=str(next(self._ids)))
        await self._store(msg)
        if self.deliver:
            await self._queue.put(msg)
        if self.pause_after is not None and self.pause_after(decoded):
            self.deliver = False
            self.pause_after = None
        return msg.message_id

    async def _store(self, msg: StoredMessage) -> None:
        """Keep a posted message; the file transport persists it here before it is delivered."""
        self._runs.setdefault(msg.envelope.run, []).append(msg)

    async def ack(self, run: str, env_id: str) -> None:
        for msg in self._runs.get(run, []):
            if msg.envelope.id == env_id:
                msg.acked = True

    async def history(self, run: str) -> list[StoredMessage]:
        return list(self._runs.get(run, []))

    async def list_runs(self) -> list[str]:
        return list(self._runs)

    async def delete_run(self, run: str) -> None:
        self._runs.pop(run, None)

    async def detach(self) -> None:
        """Simulate a runtime crash: stop delivering; the server keeps history."""
        self._handler = None
        if self._pump is not None:
            self._pump.cancel()
            self._pump = None
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    async def close(self) -> None:
        await self.detach()
