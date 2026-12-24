"""Discord transport: the production messenger.

Layout (all names configurable in ``DiscordConfig``), inside one category per project:
    <category>            named by ``category`` (default: the project name)
      #adw-control        slash commands (/adw run|answer|cancel|status|resume)
      #adw-org            one thread per run for HR ↔ Director organization messages
      adw-runs (forum)    one post per run for Director ↔ Division messages
      #adw-dept-<dept>    one thread per department work order for everything below a Division

Several projects share a server and a bot: each process creates, reads and answers only inside the
category of its project, so a post or a slash command in another category belongs to another process.

Agents speak through channel webhooks with ``username``/``avatar_url`` overrides, so
dynamically created agents do not need their own bot accounts. Every protocol
message (including our own webhook posts, echoed by the gateway) is decoded and
delivered to the runtime; processed messages are marked with a ✅ reaction.

Discord references:
- rate limits: https://discord.com/developers/docs/topics/rate-limits
- privileged MESSAGE_CONTENT intent: https://support-dev.discord.com/hc/en-us/articles/4404772028055
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import discord
from discord import app_commands

from src.config import DiscordConfig
from src.domain.address import DIRECTOR, HR
from src.domain.envelope import Envelope, StoredMessage, is_run_id
from src.domain.work import child_item, department_of, is_root_item, root_item
from src.errors import SetupError
from src.messaging.base import CommandSink, MessageHandler, Messenger
from src.messaging.envelope_codec import ATTACHMENT_NAME, decode, display_name, encode
from src.messaging.ratelimit import RateLimiter
from src.problems import (
    DISCORD_GUILD_UNREACHABLE,
    DISCORD_INTENT_DISABLED,
    DISCORD_TOKEN_MISSING,
    DISCORD_TOKEN_REJECTED,
)

log = logging.getLogger(__name__)
_ACK_EMOJI = "✅"
_WEBHOOK_NAME = "adw"  # the webhook this bot creates in a channel and posts through
_THREAD_SEPARATOR = " · "  # between the run id and the rest of a thread name
_ORG_THREAD = "org"  # follows the run id in the name of a run's organization thread
_KIND_ORG = "org"  # Destination.kind
_KIND_RUN = "run"
_KIND_DEPT = "dept"
_READY_TIMEOUT = 60  # seconds start() waits for the gateway
_REPLY_LIMIT = 1990  # characters of a slash-command reply that are sent
_USERNAME_LIMIT = 80  # characters of the sender's display name used as the webhook username
_AUTO_ARCHIVE_MINUTES = 10080  # 7 days


@dataclass(frozen=True)
class Destination:
    """Where an envelope is posted: a container channel and a thread inside it."""

    kind: str  # _KIND_ORG | _KIND_RUN | _KIND_DEPT
    channel_name: str
    thread_name: str


def _thread_name(run: str, rest: str) -> str:
    """Name of a thread of ``run``; ``run_of_thread`` reads the run id back from it."""
    return f"{run}{_THREAD_SEPARATOR}{rest}"


def resolve_destination(env: Envelope, cfg: DiscordConfig) -> Destination:
    """Pure routing rule from envelope to channel/thread (unit tested)."""
    wi = env.work_item
    if wi is None and HR in (env.sender, env.to) and DIRECTOR in (env.sender, env.to):
        return Destination(_KIND_ORG, cfg.org_channel, _thread_name(env.run, _ORG_THREAD))
    if wi is None or is_root_item(wi):
        return Destination(_KIND_RUN, cfg.runs_forum, env.run)
    dept = department_of(wi)
    return Destination(_KIND_DEPT, f"{cfg.dept_channel_prefix}{dept}",
                       _thread_name(env.run, child_item(root_item(wi), dept)))


def is_trusted_origin(guild_id: int | None, webhook_id: int | None, expected_guild: int | None,
                      trusted_webhooks: set[int]) -> bool:
    """Only envelopes posted through ADW's own webhooks in the configured guild are protocol messages.

    Humans interact exclusively through the slash commands, so any other message carrying an
    ``adw`` block (typed by a user, another bot or a foreign webhook) is ignored to prevent forged
    instructions, approvals or cancellations.
    """
    return guild_id is not None and guild_id == expected_guild and webhook_id is not None \
        and webhook_id in trusted_webhooks


def _is_own_webhook(hook: Any, bot_user: Any) -> bool:
    """``hook`` is the ``adw`` webhook that ``bot_user`` (this bot; ``None`` before login) created."""
    return (hook.name == _WEBHOOK_NAME and hook.user is not None and bot_user is not None
            and hook.user.id == bot_user.id)


# Why the client could not log in or prepare the guild: the exception, the problem it is, and what the
# operator does about it.
_STARTUP_FAILURES: tuple[tuple[type[BaseException], str, str], ...] = (
    (discord.LoginFailure, DISCORD_TOKEN_REJECTED,
     "Discord가 봇 토큰을 거부했습니다. Discord 개발자 포털의 Bot 메뉴에서 토큰을 다시 발급받아 설정의 'API 키·토큰'에 "
     "저장하세요."),
    (discord.PrivilegedIntentsRequired, DISCORD_INTENT_DISABLED,
     "봇이 메시지 내용을 읽도록 허용되어 있지 않습니다. Discord 개발자 포털의 Bot 메뉴에서 Message Content Intent를 "
     "켜세요."),
    (discord.NotFound, DISCORD_GUILD_UNREACHABLE,
     "설정한 Discord 서버를 찾을 수 없습니다. 설정의 '서버(길드) id'가 맞는지 확인하세요."),
    (discord.Forbidden, DISCORD_GUILD_UNREACHABLE,
     "Discord가 봇의 요청을 거부했습니다. 봇을 '서버(길드) id'의 서버에 초대했는지와, 초대할 때 bot과 "
     "applications.commands 범위, 채널 관리(Manage Channels)와 웹후크 관리(Manage Webhooks) 권한을 선택했는지 "
     "확인하세요."),
)


def _startup_error(exc: BaseException | None) -> SetupError:
    """The error ``start`` raises when the client could not log in or prepare the guild."""
    for kind, problem, text in _STARTUP_FAILURES:
        if isinstance(exc, kind):
            return SetupError(text, problem=problem)
    return SetupError(f"Discord 연결을 준비하지 못했습니다({exc!r}).")


def require_guild(cfg: DiscordConfig) -> int:
    """The id of the configured guild; refused when the settings name none."""
    if cfg.guild_id is None:
        raise SetupError("Discord 서버 id가 없습니다. 설정의 메신저 메뉴에서 '서버(길드) id'를 입력하세요.",
                         problem=DISCORD_GUILD_UNREACHABLE)
    return cfg.guild_id


def require_token(cfg: DiscordConfig) -> str:
    """The saved bot token; refused when there is none."""
    token = cfg.token()
    if not token:
        # without the variable name: a hand-edited file may hold the token itself there
        raise SetupError("Discord 봇 토큰이 없습니다. 설정의 'API 키·토큰'에서 봇 토큰을 저장하세요.",
                         problem=DISCORD_TOKEN_MISSING)
    return token


def run_of_thread(thread_name: str) -> str:
    return thread_name.split(_THREAD_SEPARATOR, 1)[0].strip()


def _name_key(name: str) -> str:
    """A category name without regard to case and spacing: a category the operator created by hand with other
    capitals or spaces is used instead of creating a second one."""
    return " ".join(name.split()).casefold()


class _CategoryCommandTree(app_commands.CommandTree):
    """Runs a slash command only when it was typed where ``in_category`` says this project's channels are.

    The processes of several projects share the bot, and Discord delivers an interaction to each of them:
    the others stay silent, so the process whose category the command was typed in answers alone.
    """

    def __init__(self, client: discord.Client, in_category: Callable[[Any], Awaitable[bool]]):
        super().__init__(client)
        self._in_category = in_category

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await self._in_category(interaction.channel)


class DiscordMessenger(Messenger):
    def __init__(self, cfg: DiscordConfig, commands: CommandSink | None = None, *, category: str,
                 register_commands: bool = True):
        """``category`` names the Discord category that holds this project's channels.
        ``register_commands=False`` for a process that only observes and posts (the desktop application
        in observe mode): it registers no ``/adw`` commands, so the interactions Discord also delivers
        to this gateway session are ignored here and answered by the serving process alone."""
        require_guild(cfg)
        if not category:
            raise SetupError("Discord 카테고리 이름이 없습니다. 설정의 메신저 메뉴에서 '카테고리'를 입력하세요.")
        self.cfg = cfg
        self.commands = commands
        self.category = category
        self.register_commands = register_commands
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guild_messages = True
        self.client = discord.Client(intents=intents)
        self.tree = _CategoryCommandTree(self.client, self._in_category)
        self._handler: MessageHandler | None = None
        self._ready = asyncio.Event()
        self._startup_error: BaseException | None = None
        self._client_task: asyncio.Task | None = None
        self._guild: discord.Guild | None = None
        self._category_channel: discord.CategoryChannel | None = None
        self._webhooks: dict[int, discord.Webhook] = {}
        self._trusted_webhooks: set[int] = set()
        self._threads: dict[tuple[str, str], discord.Thread] = {}
        self._archived: dict[int, ArchiveSnapshot] = {}  # channel id -> archived threads by name
        self._channels: dict[str, discord.abc.GuildChannel] = {}
        self._cache: dict[str, list[StoredMessage]] = {}
        self._channel_of: dict[str, int] = {}  # envelope id -> channel/thread id of its message
        self._seen: set[str] = set()
        self._limiter = RateLimiter()
        self._thread_lock = asyncio.Lock()
        self._register_events()
        if register_commands:
            self._register_commands()

    # ------------------------------------------------------------------ lifecycle
    async def start(self, on_message: MessageHandler) -> None:
        self._handler = on_message
        token = require_token(self.cfg)
        # Keep a reference: an unreferenced task may be garbage-collected while it runs.
        self._client_task = asyncio.create_task(self.client.start(token))
        ready = asyncio.create_task(self._ready.wait())
        done, _ = await asyncio.wait({ready, self._client_task}, timeout=_READY_TIMEOUT,
                                     return_when=asyncio.FIRST_COMPLETED)
        if ready not in done:
            ready.cancel()
            if self._client_task.done():  # login failed or the gateway closed before on_ready
                exc = None if self._client_task.cancelled() else self._client_task.exception()
                raise _startup_error(exc) from exc
            raise SetupError(f"Discord가 {_READY_TIMEOUT:g}초 안에 연결되지 않았습니다. 네트워크 연결을 확인한 뒤 다시 "
                             "시작하세요.")
        if self._startup_error is not None:
            raise _startup_error(self._startup_error) from self._startup_error

    async def close(self) -> None:
        await self.client.close()

    def _register_events(self) -> None:
        @self.client.event
        async def on_ready() -> None:
            if self._ready.is_set():  # on_ready fires again after a gateway reconnect
                return
            try:
                guild_id = require_guild(self.cfg)
                self._guild = self.client.get_guild(guild_id) or await self.client.fetch_guild(guild_id)
                self._category_channel = await self._own_category()
                if self.register_commands:
                    guild_obj = discord.Object(id=guild_id)
                    self.tree.copy_global_to(guild=guild_obj)
                    await self.tree.sync(guild=guild_obj)
                    await self._channel(self.cfg.control_channel)  # where the user types the commands
                await self._load_trusted_webhooks()
            except Exception as exc:  # noqa: BLE001 - surfaced by start() instead of a silent timeout
                self._startup_error = exc
            self._ready.set()
            log.info("discord messenger ready in guild %s", self._guild)

        @self.client.event
        async def on_message(message: discord.Message) -> None:
            await self._ingest(message, deliver=True)

    def _register_commands(self) -> None:
        group = app_commands.Group(name="adw", description="Agent Dynamic Workflow")

        @group.command(name="run", description="Start a workflow run")
        async def run_cmd(interaction: discord.Interaction, base: str, instruction: str) -> None:
            await interaction.response.defer(thinking=True)
            run_id = await self._require_commands().start_run(base, instruction, str(interaction.user))
            await interaction.followup.send(f"run `{run_id}` started on base `{base}`")

        @group.command(name="answer", description="Answer the pending question of a run")
        async def answer_cmd(interaction: discord.Interaction, text: str, run: str | None = None,
                             budget_usd: float | None = None) -> None:
            await interaction.response.defer(thinking=True)
            await interaction.followup.send(await self._require_commands().answer(run, text, budget_usd))

        @group.command(name="cancel", description="Cancel a run")
        async def cancel_cmd(interaction: discord.Interaction, run: str) -> None:
            await interaction.response.defer(thinking=True)
            await interaction.followup.send(await self._require_commands().cancel(run))

        @group.command(name="resume", description="Re-dispatch the unprocessed messages of a run")
        async def resume_cmd(interaction: discord.Interaction, run: str) -> None:
            await interaction.response.defer(thinking=True)
            await interaction.followup.send(await self._require_commands().resume_command(run))

        @group.command(name="status", description="Show run status")
        async def status_cmd(interaction: discord.Interaction, run: str | None = None) -> None:
            await interaction.response.defer(thinking=True)
            text = await self._require_commands().status(run)
            await interaction.followup.send(text[:_REPLY_LIMIT])

        self.tree.add_command(group)

        @self.tree.error
        async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
            await report_command_error(interaction, error)

    def _require_commands(self) -> CommandSink:
        if self.commands is None:
            raise RuntimeError("no command sink attached")
        return self.commands

    # ------------------------------------------------------------------ inbound
    async def _load_trusted_webhooks(self) -> None:
        """Trust the ``adw`` webhooks this bot created (needed after a restart, before we post)."""
        assert self._guild is not None
        me = self.client.user
        for hook in await self._guild.webhooks():
            if _is_own_webhook(hook, me):
                self._trusted_webhooks.add(hook.id)

    async def _in_category(self, channel: Any) -> bool:
        """``channel`` is in this project's category; a thread is where its parent channel is."""
        if self._guild is None or self._category_channel is None:  # an event that arrived before on_ready finished
            return False
        if isinstance(channel, discord.PartialMessageable):  # not in the gateway cache: ask Discord what it is
            channel = await self._guild.fetch_channel(channel.id)
        parent_id = getattr(channel, "parent_id", None)  # only a thread has one
        if parent_id is not None:
            channel = self._guild.get_channel(parent_id) or await self._guild.fetch_channel(parent_id)
        return getattr(channel, "category_id", None) == self._category_channel.id

    async def _ingest(self, message: discord.Message, deliver: bool) -> StoredMessage | None:
        guild_id = message.guild.id if message.guild is not None else None
        if not is_trusted_origin(guild_id, message.webhook_id, self.cfg.guild_id, self._trusted_webhooks):
            return None
        if not await self._in_category(message.channel):  # a post of another project on this server
            return None
        attachments: dict[str, bytes] = {}
        for att in message.attachments:
            if att.filename == ATTACHMENT_NAME:
                attachments[att.filename] = await att.read()
        env = decode(message.content, attachments)
        if env is None:
            return None
        acked = any(str(r.emoji) == _ACK_EMOJI and r.me for r in message.reactions)
        stored = StoredMessage(envelope=env, message_id=str(message.id), acked=acked)
        self._channel_of[env.id] = message.channel.id
        if env.id not in self._seen:
            self._seen.add(env.id)
            self._cache.setdefault(env.run, []).append(stored)
        else:
            for existing in self._cache.get(env.run, []):
                if existing.envelope.id == env.id:
                    existing.message_id = stored.message_id
                    existing.acked = existing.acked or acked
                    stored = existing
        if deliver and self._handler is not None:
            await self._handler(stored)
        return stored

    # ------------------------------------------------------------------ outbound
    async def post(self, env: Envelope) -> str:
        await self._ready.wait()
        dest = resolve_destination(env, self.cfg)
        thread = await self._thread_for(env.run, dest)
        parent = thread.parent
        webhook = await self._webhook_for(parent)
        wire = encode(env)
        files = [discord.File(io.BytesIO(data), filename=name) for name, data in wire.attachments.items()]
        await self._limiter.acquire(str(webhook.id))
        avatar = f"{self.cfg.avatar_base_url.rstrip('/')}/{env.sender.split(':')[0]}.png" if self.cfg.avatar_base_url else None
        sent = await webhook.send(
            content=wire.content,
            username=display_name(env.sender)[:_USERNAME_LIMIT],
            avatar_url=avatar,
            thread=thread,
            files=files or discord.utils.MISSING,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        stored = StoredMessage(envelope=env, message_id=str(sent.id))
        if env.id not in self._seen:
            self._seen.add(env.id)
            self._cache.setdefault(env.run, []).append(stored)
        self._channel_of[env.id] = thread.id
        return str(sent.id)

    async def ack(self, run: str, env_id: str) -> None:
        for msg in self._cache.get(run, []):
            if msg.envelope.id == env_id and not msg.acked:
                channel_id = self._channel_of.get(env_id)
                if channel_id is None:
                    return
                channel = self.client.get_channel(channel_id) or await self.client.fetch_channel(channel_id)
                partial = channel.get_partial_message(int(msg.message_id))  # type: ignore[union-attr]
                await self._limiter.acquire(f"ack:{channel_id}")
                await partial.add_reaction(_ACK_EMOJI)
                msg.acked = True

    async def history(self, run: str) -> list[StoredMessage]:
        return list(self._cache.get(run, []))

    async def list_runs(self) -> list[str]:
        await self._ready.wait()
        forum = await self._channel(self.cfg.runs_forum, forum=True)
        names = [t.name for t in forum.threads]  # type: ignore[union-attr]
        async for t in forum.archived_threads(limit=None):  # type: ignore[union-attr]
            names.append(t.name)
        # The forum is an ordinary channel: a post a person created there is not a run (and must not become the
        # "newest run" of a run-less /adw answer or /adw status).
        return sorted({run for run in (run_of_thread(n) for n in names) if is_run_id(run)})

    async def load_run(self, run: str) -> None:
        """Rebuild the run cache from every thread of this project's category that belongs to the run (resume)."""
        await self._ready.wait()
        assert self._guild is not None and self._category_channel is not None
        threads: list[discord.Thread] = []
        for channel in await self._guild.fetch_channels():
            if channel.category_id != self._category_channel.id:
                continue
            if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                continue
            candidates = list(channel.threads)
            async for t in channel.archived_threads(limit=None):
                candidates.append(t)
            threads.extend(t for t in candidates if run_of_thread(t.name) == run)
        messages: list[discord.Message] = []
        for thread in threads:
            async for m in thread.history(limit=None, oldest_first=True):
                messages.append(m)
        messages.sort(key=lambda m: m.id)  # snowflakes are time ordered
        for old in self._cache.get(run, []):
            self._seen.discard(old.envelope.id)
        self._cache[run] = []
        for m in messages:
            await self._ingest(m, deliver=False)

    # ------------------------------------------------------------------ helpers
    async def _named_categories(self) -> list[discord.CategoryChannel]:
        """The guild's categories named ``self.category``."""
        assert self._guild is not None
        wanted = _name_key(self.category)
        return [ch for ch in await self._guild.fetch_channels()
                if isinstance(ch, discord.CategoryChannel) and _name_key(ch.name) == wanted]

    async def _own_category(self) -> discord.CategoryChannel:
        """The category named ``self.category``, created when the guild has none. Of several, the oldest.

        Two processes of a project that start together on a guild without the category each create one. The
        guild is read again after the creation, so both settle on the one created first; the other stays empty.
        """
        assert self._guild is not None
        named = await self._named_categories()
        if not named:
            created = await self._guild.create_category(name=self.category)
            named = [created, *await self._named_categories()]
        return min(named, key=lambda ch: ch.id)  # snowflake ids are time ordered

    async def _channel(self, name: str, forum: bool = False) -> discord.abc.GuildChannel:
        """The channel named ``name`` in this project's category, created there when it has none."""
        if name in self._channels:
            return self._channels[name]
        assert self._guild is not None and self._category_channel is not None
        for ch in await self._guild.fetch_channels():
            if ch.category_id == self._category_channel.id:
                self._channels.setdefault(ch.name, ch)
        if name not in self._channels:
            create = self._guild.create_forum if forum else self._guild.create_text_channel
            self._channels[name] = await create(name=name, category=self._category_channel)
        return self._channels[name]

    async def _thread_for(self, run: str, dest: Destination) -> discord.Thread:
        key = (run, dest.thread_name)
        async with self._thread_lock:
            if key in self._threads:
                return self._threads[key]
            channel = await self._channel(dest.channel_name, forum=dest.kind == _KIND_RUN)
            found = await find_thread(channel, dest.thread_name, self._archived)
            if found is not None:
                self._threads[key] = found
                return found
            if isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(name=dest.thread_name, content=f"ADW run `{run}`")
                thread = created.thread
            else:
                thread = await channel.create_thread(  # type: ignore[union-attr]
                    name=dest.thread_name, type=discord.ChannelType.public_thread,
                    auto_archive_duration=_AUTO_ARCHIVE_MINUTES,
                )
            self._threads[key] = thread
            return thread

    async def _webhook_for(self, channel: discord.abc.GuildChannel | None) -> discord.Webhook:
        if channel is None:
            raise RuntimeError("thread without parent channel")
        if channel.id in self._webhooks:
            return self._webhooks[channel.id]
        hooks = await channel.webhooks()  # type: ignore[union-attr]
        me = self.client.user
        own = [h for h in hooks if _is_own_webhook(h, me)]
        hook = own[0] if own else await channel.create_webhook(name=_WEBHOOK_NAME)  # type: ignore[union-attr]
        self._webhooks[channel.id] = hook
        self._trusted_webhooks.add(hook.id)
        return hook


async def report_command_error(interaction: Any, error: Exception) -> None:
    """Tell the user a slash command failed: the commands defer ("thinking...") first, so without a
    follow-up the failure would leave that indicator hanging with no explanation."""
    cause = getattr(error, "original", error)  # CommandInvokeError wraps the handler's exception
    log.error("slash command failed: %r", cause, exc_info=cause)
    text = f"error: {cause}"[:_REPLY_LIMIT]
    if interaction.response.is_done():
        await interaction.followup.send(text)
    else:
        await interaction.response.send_message(text, ephemeral=True)


@dataclass
class ArchiveSnapshot:
    """A channel's archived threads by name, and the names that were still active when it was taken."""

    threads: dict[str, Any]
    active: set[str]


async def _snapshot(channel: Any) -> ArchiveSnapshot:
    return ArchiveSnapshot({t.name: t async for t in channel.archived_threads(limit=None)},
                           {t.name for t in getattr(channel, "threads", [])})


async def find_thread(channel: Any, name: str, archived: dict[int, ArchiveSnapshot]) -> Any:
    """Existing thread of ``channel`` named ``name``, active or archived (an archived one is reopened),
    so a run keeps one thread per destination after Discord auto-archives it.

    The archive is scanned once per channel and kept in ``archived``: a new run looks up threads
    that do not exist yet, and rescanning an ever-growing archive for each would slow every run
    down (the caller holds the messenger-wide thread lock). It is rescanned only when the missing
    thread was active at the last scan, i.e. Discord archived it since (a run resumed after days).
    """
    for t in getattr(channel, "threads", []):
        if t.name == name:
            return t
    snapshot = archived.get(channel.id)
    if snapshot is None or (name not in snapshot.threads and name in snapshot.active):
        snapshot = archived[channel.id] = await _snapshot(channel)
    found = snapshot.threads.pop(name, None)
    if found is not None:
        await found.edit(archived=False)
    return found

