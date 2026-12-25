"""File-backed messenger: the in-memory transport with an append-only JSONL ledger per run.

Semantics are those of ``InMemoryMessenger`` (posts are delivered back asynchronously, acks are stored on the
message), but every post and every ack is appended to ``<ledger_dir>/<run>.jsonl`` before it takes effect in
memory, so a restarted process rebuilds a run's history from the file (``load_run``, ``history``, ``list_runs``).

Records, one JSON object per line (UTF-8)::

    {"v": 1, "k": "msg", "seq": 7, "ts": "2026-10-16T09:00:00+00:00", "env": {<envelope>}}
    {"v": 1, "k": "ack", "ts": "2026-10-16T09:00:05+00:00", "env_id": "<envelope id>"}

A file is never rewritten: an ack is a record of its own. ``message_id`` is the ordinal of the ``msg`` record in
the file, stable across restarts. A truncated last line (a crash in the middle of a write) is dropped and the
file cut back to its last complete record; a corrupt line elsewhere is skipped with a warning. The one file
operation that is not an append is ``delete_run``, which removes a run's file when the operator deletes the run.

One serving process per ledger: ``start`` takes ``<ledger_dir>/.lock`` (an exclusive advisory lock, where the
platform has ``fcntl``). Unlike Discord, a second process's posts would never reach the serving runtime (there
is no gateway echo), so an observe-only messenger (the desktop application in observe mode) may
read the ledger but its ``post`` is refused while a serving process holds the lock. Only the process holding the
lock repairs a file; a reader beside it drops a partial last line in memory (it may be an append in progress)
and re-reads a run whenever its file has grown, since nothing else tells it about new records.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, NamedTuple

from src.clock import utc_now
from src.domain.envelope import SAFE_RUN_ID, Envelope, StoredMessage
from src.errors import RunDeletionRefused, SetupError
from src.explain import explain_read_failure
from src.i18n import t
from src.messaging.base import MessageHandler
from src.messaging.memory_transport import InMemoryMessenger

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: no advisory lock (documented)
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

LOCK_NAME = ".lock"
_LEDGER_VERSION = 1
LEDGER_SUFFIX = ".jsonl"  # a run's ledger file is <ledger_dir>/<run> plus this suffix
_KIND_MESSAGE = "msg"  # "k" of a record that carries an envelope
_KIND_ACK = "ack"  # "k" of a record that acks one
LEDGER_DIR_MODE = 0o700  # the ledger directory
_FILE_MODE = 0o600  # the lock file and the ledger files


class LedgerRead(NamedTuple):
    messages: list[StoredMessage]  # with acks applied
    records: int  # msg records that parsed (``count`` would shadow tuple.count)
    dropped: int  # unreadable lines
    consumed: int  # bytes the parse covered: what a reader may treat as "seen" (a partial tail is not)
    last_seq: int  # highest ordinal seen in the file: the next record takes last_seq + 1, never a taken one


def read_ledger(path: Path, *, repair: bool = True) -> LedgerRead:
    """Parse one run's ledger. A broken last line is dropped; with ``repair`` (the serving process only) the
    file is also truncated to its last complete record, so the next append starts a clean line. A reader beside
    the serving process must never truncate: the partial line it sees may be an append still in progress.
    ``consumed`` is measured on the bytes that were parsed, never on a later ``stat``: a record appended while
    the file was being read must count as unseen, so the reader picks it up on its next look."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return LedgerRead([], 0, 0, 0, 0)
    messages: list[StoredMessage] = []
    by_id: dict[str, StoredMessage] = {}
    count = dropped = last_seq = 0
    pos = good_end = 0
    last_bad = False
    for line in raw.splitlines(keepends=True):
        pos += len(line)
        if not line.endswith(b"\n"):  # partial last line: the write was cut short
            dropped += 1
            last_bad = True
            break
        text = line.strip()
        if not text:
            good_end = pos
            continue
        try:
            record = json.loads(text)
            if not isinstance(record, dict):
                raise ValueError("not an object")
            kind = record.get("k")
            if kind == _KIND_MESSAGE:
                seq = int(record.get("seq") or count + 1)
                msg = StoredMessage(envelope=Envelope.model_validate(record["env"]), message_id=str(seq))
                messages.append(msg)
                by_id[msg.envelope.id] = msg
                count += 1
                last_seq = max(last_seq, seq)
            elif kind == _KIND_ACK:
                target = by_id.get(str(record.get("env_id")))
                if target is None:
                    log.warning("%s: ack for an unknown message %s ignored", path, record.get("env_id"))
                else:
                    target.acked = True
            else:
                log.warning("%s: record kind %r ignored", path, kind)
        except (ValueError, KeyError, TypeError) as exc:
            dropped += 1
            last_bad = pos == len(raw)
            log.warning("%s: corrupt ledger line skipped (%s)", path, exc)
            continue
        good_end = pos
        last_bad = False
    consumed = len(raw)
    if last_bad and good_end < len(raw):
        if repair:
            log.warning("%s: truncating a broken last line (%d bytes)", path, len(raw) - good_end)
            os.truncate(path, good_end)
            consumed = good_end
        elif not raw.endswith(b"\n"):
            log.debug("%s: incomplete last line (%d bytes) ignored", path, len(raw) - good_end)
            consumed = good_end  # an append in progress: read it again once the line is complete
    return LedgerRead(messages, count, dropped, consumed, last_seq)


def _take_lock(directory: Path) -> int | None:
    """Exclusive advisory lock on ``<directory>/.lock``; ``SetupError`` when another process holds it."""
    directory.mkdir(parents=True, exist_ok=True, mode=LEDGER_DIR_MODE)
    fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, _FILE_MODE)
    if fcntl is None:
        return fd
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise SetupError(t("errors.messenger.ledger_in_use", path=directory)) from exc
    return fd


def _locked_elsewhere(directory: Path) -> bool:
    if fcntl is None or not (directory / LOCK_NAME).exists():
        return False
    fd = os.open(directory / LOCK_NAME, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


class FileMessenger(InMemoryMessenger):
    def __init__(self, ledger_dir: Path, *, fsync: bool = True, exclusive: bool = True) -> None:
        super().__init__()
        self.ledger_dir = Path(ledger_dir)
        self.fsync = fsync
        self.exclusive = exclusive  # the serving process; False for observe-only readers
        self._io = asyncio.Lock()  # serializes sequence numbers, appends and the in-memory lists
        self._loaded: set[str] = set()
        self._seq: dict[str, int] = {}
        self._sizes: dict[str, int] = {}  # file size at the last read (a reader re-reads a run that grew)
        self._lock_fd: int | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self, on_message: MessageHandler) -> None:
        if self.exclusive and self._lock_fd is None:
            self._lock_fd = _take_lock(self.ledger_dir)
            self._forget()  # the lock is the trust boundary: whatever happened to the files while it was free
                            # (another process's appends, a mirror restore into a wiped directory) is read back
        await super().start(on_message)

    def _forget(self) -> None:
        """Drop the per-run memory so every run is read from its file again on the next access."""
        self._runs.clear()
        self._loaded.clear()
        self._seq.clear()
        self._sizes.clear()

    async def close(self) -> None:
        await super().close()
        if self._lock_fd is not None:
            os.close(self._lock_fd)  # releases the advisory lock
            self._lock_fd = None

    # ------------------------------------------------------------------ ledger
    def _path(self, run: str) -> Path:
        if not SAFE_RUN_ID.fullmatch(run):
            raise ValueError(f"invalid run id {run!r}")
        return self.ledger_dir / f"{run}{LEDGER_SUFFIX}"

    @property
    def serving(self) -> bool:
        """This process holds the ledger lock: its own posts keep memory current and it may repair a file."""
        return self._lock_fd is not None

    async def _load_locked(self, run: str) -> None:
        """Read a run's file; the caller holds ``_io``. The serving process reads once (its posts keep ``_runs``
        current); a reader beside it has no other source of new records, so it reads again whenever the file
        has grown (append-only: the whole file is re-parsed and replaces what it held)."""
        path = self._path(run)
        if self._is_current(run):
            return
        read = await asyncio.to_thread(read_ledger, path, repair=self.serving)
        if read.dropped and self.serving:
            log.warning("%s: %d unreadable line(s) dropped", path, read.dropped)
        self._take(run, read)
        self._loaded.add(run)

    def _take(self, run: str, read: LedgerRead) -> None:
        if read.messages:  # the file is the truth: every post is appended to it before memory
            self._runs[run] = read.messages
        else:
            self._runs.pop(run, None)  # a missing or empty file is not a run (list_runs)
        self._seq[run] = read.last_seq  # the highest ordinal in the file, not the count: a skipped line is not reused
        self._sizes[run] = read.consumed  # the bytes parsed, not a fresh stat: an append during the read stays unseen

    @staticmethod
    def _size(path: Path) -> int:
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    def _is_current(self, run: str) -> bool:
        """Memory holds the run as its file is now: the serving process reads a run once, a reader beside it
        holds it until the file's size differs from the bytes it parsed."""
        return run in self._loaded and (self.serving or self._sizes.get(run) == self._size(self._path(run)))

    async def _ensure_run(self, run: str) -> None:
        if self._is_current(run):
            return
        async with self._io:
            await self._load_locked(run)

    def _append(self, path: Path, record: dict[str, Any]) -> None:
        """One ``write`` of the whole line on an ``O_APPEND`` descriptor: a text-mode file object would split a
        record over its 8 KiB buffer into several writes, each visible to a concurrent reader as a partial line."""
        path.parent.mkdir(parents=True, exist_ok=True, mode=LEDGER_DIR_MODE)
        data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _FILE_MODE)
        try:
            view = memoryview(data)
            while view:  # a regular file takes it whole; the loop only guards against a short write
                view = view[os.write(fd, view):]
            if self.fsync:
                os.fsync(fd)
        finally:
            os.close(fd)

    async def _store(self, msg: StoredMessage) -> None:
        run = msg.envelope.run
        async with self._io:
            await self._load_locked(run)
            if not self.serving:
                if _locked_elsewhere(self.ledger_dir):
                    raise SetupError(t("errors.messenger.ledger_in_use_here"))
                # No process holds the lock, so this post is the only writer: a torn last line (a crash in the
                # middle of a write) is cut back now, or the new record would land behind those bytes and merge
                # with them into one unparseable line. A reader never does this (the tail may be an append in
                # progress); a writer without a serving process beside it must.
                path = self._path(run)
                self._take(run, await asyncio.to_thread(read_ledger, path, repair=True))
            seq = self._seq.get(run, 0) + 1
            msg.message_id = str(seq)
            record = {"v": _LEDGER_VERSION, "k": _KIND_MESSAGE, "seq": seq, "ts": utc_now(),
                      "env": msg.envelope.model_dump(mode="json")}
            await asyncio.to_thread(self._append, self._path(run), record)
            self._seq[run] = seq
            await super()._store(msg)

    async def ack(self, run: str, env_id: str) -> None:
        await self._ensure_run(run)
        for msg in self._runs.get(run, []):
            if msg.envelope.id != env_id:
                continue
            if not msg.acked:
                async with self._io:
                    if not msg.acked:  # the record first: a failed write leaves the message unacked
                        record = {"v": _LEDGER_VERSION, "k": _KIND_ACK, "ts": utc_now(), "env_id": env_id}
                        await asyncio.to_thread(self._append, self._path(run), record)
                        msg.acked = True
            return

    async def history(self, run: str) -> list[StoredMessage]:
        await self._ensure_run(run)
        return await super().history(run)

    async def load_run(self, run: str) -> None:
        await self._ensure_run(run)

    async def list_runs(self) -> list[str]:
        names = set(self._runs)
        if self.ledger_dir.is_dir():
            names |= {p.stem for p in self.ledger_dir.glob(f"*{LEDGER_SUFFIX}") if SAFE_RUN_ID.fullmatch(p.stem)}
        return sorted(names)  # run ids sort chronologically (rYYYYMMDD-HHMMSS-xxxx)

    def _refuse_beside_server(self) -> None:
        """A run is not deleted beside a serving process: its memory would keep the run, and its next post
        would write the file again."""
        if not self.serving and _locked_elsewhere(self.ledger_dir):
            raise RunDeletionRefused(t("errors.messenger.ledger_in_use_here"))

    async def check_deletable(self, run: str) -> None:
        self._refuse_beside_server()

    async def delete_run(self, run: str) -> None:
        """Remove the run's file and what memory holds of the run."""
        path = self._path(run)
        async with self._io:
            self._refuse_beside_server()
            try:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            except OSError as exc:  # e.g. Windows: another program holds the file open
                raise RunDeletionRefused(t("errors.messenger.file_not_deleted", path=path, reason=explain_read_failure(exc))) from exc
            await super().delete_run(run)
            self._loaded.discard(run)
            self._seq.pop(run, None)
            self._sizes.pop(run, None)
