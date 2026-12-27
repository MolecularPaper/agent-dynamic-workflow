"""Messaging behaviour that depends on a rule or a fixed value used in more than one place."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import discord
import pytest

from src.config import DiscordConfig
from src.domain.envelope import Envelope, MsgType
from src.errors import RunDeletionRefused, SetupError
from src.messaging.discord_transport import (
    DiscordMessenger,
    resolve_destination,
    run_of_thread,
    undeletable_channels,
)
from src.messaging.envelope_codec import ATTACHMENT_NAME, display_name, encode, header
from src.messaging.file_transport import FileMessenger
from src.messaging.ratelimit import RateLimiter

BOT_ID = 42
CATEGORY_ID = 7  # the category of the project under test
OTHER_CATEGORY_ID = 8  # the category of another project on the same server


def env(**kw) -> Envelope:
    base = {"run": "r1", "type": MsgType.WORK_ORDER, "sender": "director", "to": "div:engineering"}
    return Envelope(**{**base, **kw})


class Hook(SimpleNamespace):
    """A channel webhook: who created it, and what was sent through it."""

    def __init__(self, hook_id: int, name: str = "adw", owner: int | None = BOT_ID) -> None:
        super().__init__(id=hook_id, name=name, user=None if owner is None else SimpleNamespace(id=owner), sent=[])

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=555)


class Channel:
    """A text channel as far as the messenger uses one: its category, its webhooks and its threads."""

    def __init__(self, channel_id: int, hooks: list[Hook], name: str = "",
                 category_id: int | None = CATEGORY_ID) -> None:
        self.id = channel_id
        self.name = name
        self.category_id = category_id
        self.hooks = hooks
        self.threads: list = []
        self.created: list[Hook] = []
        self.thread_requests: list[dict] = []

    async def webhooks(self) -> list[Hook]:
        return list(self.hooks)

    async def create_webhook(self, name: str) -> Hook:
        self.created.append(Hook(900 + self.id, name))
        return self.created[-1]

    async def archived_threads(self, limit=None):
        for thread in ():
            yield thread

    async def create_thread(self, **kwargs):
        self.thread_requests.append(kwargs)
        return SimpleNamespace(id=77, name=kwargs["name"], parent=self)


class Category(discord.CategoryChannel):
    """A category: the messenger tells one from the other channels by its class."""

    def __init__(self, category_id: int, name: str) -> None:
        self.id, self.name, self.category_id = category_id, name, None


class TextChannel(discord.TextChannel):
    """A text channel for ``load_run``, which reads the threads of text and forum channels only."""

    def __init__(self, channel_id: int, name: str, category_id: int | None) -> None:
        self.id, self.name, self.category_id = channel_id, name, category_id
        self.listed: list = []
        self.scanned = False  # its threads were read

    @property
    def threads(self) -> list:
        self.scanned = True
        return self.listed

    async def archived_threads(self, limit=None):
        for thread in ():
            yield thread


class ForumChannel(discord.ForumChannel):
    """The forum of the runs: a post of it is the thread that lists a run."""

    def __init__(self, channel_id: int, name: str, category_id: int | None) -> None:
        self.id, self.name, self.category_id = channel_id, name, category_id
        self.listed: list = []
        self.archived: list = []

    @property
    def threads(self) -> list:
        return self.listed

    async def archived_threads(self, limit=None):
        for thread in self.archived:
            yield thread


class Uncached(discord.PartialMessageable):
    """The channel of a message when the gateway cache does not hold it: an id and nothing else."""

    def __init__(self, channel_id: int) -> None:
        self.id = channel_id


class Guild:
    """The server: its channels and threads, what the messenger created there and what it had to fetch."""

    id = 1

    def __init__(self, channels: list | None = None, threads: list | None = None, cached: bool = True) -> None:
        self.channels = list(channels or [])
        self.threads = list(threads or [])
        self.cached = cached  # False: the gateway cache holds no channel, each one is fetched
        self.made: list[tuple[str, str, int | None]] = []  # (kind, name, id of its category)
        self.fetched: list[int] = []

    async def fetch_channels(self) -> list:
        return list(self.channels)

    def get_channel(self, channel_id: int):
        return next((c for c in self.channels if c.id == channel_id), None) if self.cached else None

    async def fetch_channel(self, channel_id: int):
        self.fetched.append(channel_id)
        return next(c for c in [*self.channels, *self.threads] if c.id == channel_id)

    async def webhooks(self) -> list:
        return []

    def _add(self, kind: str, channel):
        self.channels.append(channel)
        self.made.append((kind, channel.name, channel.category_id))
        return channel

    async def create_category(self, name: str) -> Category:
        return self._add("category", Category(100 + len(self.channels), name))

    async def create_forum(self, name: str, category: Category) -> Channel:
        return self._add("forum", Channel(100 + len(self.channels), [], name, category.id))

    async def create_text_channel(self, name: str, category: Category) -> Channel:
        return self._add("text", Channel(100 + len(self.channels), [], name, category.id))


def thread_of(parent, thread_id: int, name: str = "", messages: list | None = None) -> SimpleNamespace:
    """A thread of ``parent`` with the posts ``history`` returns."""

    async def history(limit=None, oldest_first=False):
        for message in messages or []:
            yield message

    return SimpleNamespace(id=thread_id, name=name, parent_id=parent.id, history=history)


def deletable(thread: SimpleNamespace, deleted: list[str], *, allowed: bool = True,
              error: Exception | None = None) -> SimpleNamespace:
    """``thread`` as far as a deletion uses it: its parent channel, whether a member may delete threads there,
    and ``delete``, which names the thread in ``deleted`` or raises ``error``."""

    async def delete():
        if error is not None:
            raise error
        deleted.append(thread.name)

    thread.delete = delete
    thread.permissions_for = lambda member: SimpleNamespace(manage_threads=allowed)
    return thread


def posted(e: Envelope, message_id: int, channel) -> SimpleNamespace:
    """``e`` as the gateway delivers it: posted in ``channel`` through the webhook ``1`` of this bot."""
    return SimpleNamespace(guild=SimpleNamespace(id=1), webhook_id=1, id=message_id, content=encode(e).content,
                           reactions=[], channel=channel, attachments=[])


def foreign_hooks() -> list[Hook]:
    """Webhooks that are not this bot's ``adw`` webhook: another creator, another name, no creator."""
    return [Hook(2, owner=99), Hook(3, name="other"), Hook(4, owner=None)]


def discord_messenger(bot_id: int | None = BOT_ID) -> DiscordMessenger:
    """A messenger that is ready in the guild ``1``, with ``CATEGORY_ID`` as the category of its project."""
    m = DiscordMessenger(DiscordConfig(guild_id=1), category="demo", register_commands=False)
    m.client = SimpleNamespace(user=None if bot_id is None else SimpleNamespace(id=bot_id))
    m._guild = SimpleNamespace(id=1)
    m._category_channel = SimpleNamespace(id=CATEGORY_ID)
    m._ready.set()
    return m


# ---------------------------------------------------------------------- discord: own webhooks
async def test_only_the_adw_webhooks_of_this_bot_are_trusted_at_start():
    async def webhooks():
        return [*foreign_hooks(), Hook(1)]

    m = discord_messenger()
    m._guild = SimpleNamespace(webhooks=webhooks)
    await m._load_trusted_webhooks()
    assert m._trusted_webhooks == {1}
    anonymous = discord_messenger(bot_id=None)  # no bot user: no webhook can be attributed to it
    anonymous._guild = SimpleNamespace(webhooks=webhooks)
    await anonymous._load_trusted_webhooks()
    assert anonymous._trusted_webhooks == set()


async def test_the_channel_webhook_of_this_bot_is_reused_and_a_missing_one_is_created():
    m = discord_messenger()
    mixed = Channel(10, [*foreign_hooks(), Hook(1), Hook(5)])
    assert (await m._webhook_for(mixed)).id == 1 and mixed.created == []  # the first one this bot created
    foreign = Channel(11, foreign_hooks())
    made = await m._webhook_for(foreign)
    assert foreign.created == [made] and made.name == "adw"  # nobody else's webhook is taken over
    assert m._trusted_webhooks == {1, made.id}  # the same webhooks whose posts are accepted
    assert await m._webhook_for(foreign) is made and len(foreign.created) == 1  # kept per channel


async def test_start_and_post_agree_on_which_webhooks_belong_to_this_bot():
    hooks = [*foreign_hooks(), Hook(1)]

    async def webhooks():
        return hooks

    at_start = discord_messenger()
    at_start._guild = SimpleNamespace(webhooks=webhooks)
    await at_start._load_trusted_webhooks()
    at_post = discord_messenger()
    await at_post._webhook_for(Channel(10, hooks))
    assert at_start._trusted_webhooks == at_post._trusted_webhooks == {1}


# ---------------------------------------------------------------------- discord: posts
async def test_only_the_envelope_attachment_of_a_post_is_read():
    m = discord_messenger()
    m._trusted_webhooks.add(1)
    e = env(payload={"plan": "x" * 5000})
    wire = encode(e)
    read: list[str] = []

    def attachment(name: str, data: bytes) -> SimpleNamespace:
        async def fetch() -> bytes:
            read.append(name)
            return data

        return SimpleNamespace(filename=name, read=fetch)

    message = SimpleNamespace(
        guild=SimpleNamespace(id=1), webhook_id=1, id=500, content=wire.content, reactions=[],
        channel=SimpleNamespace(id=9, category_id=CATEGORY_ID),
        attachments=[attachment("notes.txt", b"x"), attachment(ATTACHMENT_NAME, wire.attachments[ATTACHMENT_NAME])],
    )
    stored = await m._ingest(message, deliver=False)
    assert stored is not None and stored.envelope == e and read == ["envelope.json"]


async def test_a_department_post_opens_its_thread_and_speaks_through_the_adw_webhook():
    m = discord_messenger()
    channel = Channel(10, [])
    m._channels["adw-dept-develop"] = channel
    sender = "wkr:develop/core/" + "a" * 100
    assert await m.post(env(work_item="W1/develop/core/K1", sender=sender, to="ldr:develop/core")) == "555"
    (request,) = channel.thread_requests
    assert request["name"] == "r1 · W1/develop" and request["auto_archive_duration"] == 10080  # 7 days
    (hook,) = channel.created
    assert hook.name == "adw"
    (sent,) = hook.sent
    assert sent["username"] == display_name(sender)[:80] and len(sent["username"]) == 80
    assert sent["thread"].name == "r1 · W1/develop"


async def test_only_the_run_destination_is_created_as_a_forum():
    m = discord_messenger()
    m._guild = guild = Guild()
    for e in (env(work_item="W1"), env(type=MsgType.ORG_PROPOSAL, sender="hr", to="director"),
              env(work_item="W1/develop/core/K1")):
        await m._thread_for(e.run, resolve_destination(e, m.cfg))
    assert guild.made == [("forum", "adw-runs", CATEGORY_ID), ("text", "adw-org", CATEGORY_ID),
                          ("text", "adw-dept-develop", CATEGORY_ID)]


def test_a_thread_name_is_parsed_back_to_the_run_it_was_built_from():
    cfg = DiscordConfig(guild_id=1)
    org = resolve_destination(env(type=MsgType.ORG_PROPOSAL, sender="hr", to="director"), cfg)
    run = resolve_destination(env(work_item="W1"), cfg)
    dept = resolve_destination(env(work_item="W1/develop/core/K1"), cfg)
    assert [d.kind for d in (org, run, dept)] == ["org", "run", "dept"]
    assert [d.thread_name for d in (org, run, dept)] == ["r1 · org", "r1", "r1 · W1/develop"]
    assert [run_of_thread(d.thread_name) for d in (org, run, dept)] == ["r1", "r1", "r1"]
    assert run_of_thread("r1 · a · b") == "r1" and run_of_thread(" r1 ") == "r1"


# ---------------------------------------------------------------------- discord: the category of a project
async def test_the_category_of_a_project_is_found_by_its_name_or_created():
    """Of several categories with the name the oldest is the project's. Capitals and spacing do not tell two
    names apart, and only a category counts."""
    m = discord_messenger()
    m.category = "My Project"
    m._guild = guild = Guild([Category(30, "my  project"), Category(20, "MY PROJECT"), Category(5, "other"),
                              Channel(4, [], "my project", None)])
    assert (await m._own_category()).id == 20 and guild.made == []
    m._guild = empty = Guild([Category(5, "other"), Channel(4, [], "my project", None)])
    created = await m._own_category()
    assert empty.made == [("category", "My Project", None)] and isinstance(created, Category)


async def test_two_processes_that_create_the_category_together_settle_on_the_same_one():
    """Neither process of a project finds the category, so each creates one: both must end up in the one
    created first, or each would read and post in a category the other ignores."""

    class RacingGuild(Guild):
        """Another process creates its category, with ``rival_id``, while this one creates its own."""

        def __init__(self, rival_id: int) -> None:
            super().__init__()
            self.rival_id = rival_id

        async def create_category(self, name: str) -> Category:
            own = await super().create_category(name)
            self.channels.append(Category(self.rival_id, name))
            return own

    m = discord_messenger()
    m._guild = created_second = RacingGuild(rival_id=50)  # the other process was first: ids grow with time
    assert (await m._own_category()).id == 50 and len(created_second.made) == 1
    m._guild = created_first = RacingGuild(rival_id=900)
    own = await m._own_category()
    assert own.id < 900 and created_first.made == [("category", "demo", None)]  # its own is the older one


async def test_start_prepares_the_category_and_only_a_serving_process_makes_the_command_channel(monkeypatch):
    async def start(guild: Guild, register_commands: bool) -> tuple[DiscordMessenger, list[int]]:
        m = DiscordMessenger(DiscordConfig(guild_id=1), category="demo", register_commands=register_commands)
        synced: list[int] = []

        async def sync(guild=None) -> None:
            synced.append(guild.id)

        monkeypatch.setattr(m.client, "get_guild", lambda guild_id: guild)
        monkeypatch.setattr(m.tree, "sync", sync)
        await m.client.on_ready()
        assert m._startup_error is None and m._ready.is_set()
        return m, synced

    serving_guild = Guild()
    serving, synced = await start(serving_guild, register_commands=True)
    (category,) = [c for c in serving_guild.channels if isinstance(c, Category)]
    assert serving._category_channel is category and synced == [1]
    assert serving_guild.made == [("category", "demo", None), ("text", "adw-control", category.id)]
    observing_guild = Guild()
    observing, synced = await start(observing_guild, register_commands=False)
    assert observing_guild.made == [("category", "demo", None)] and synced == []  # the commands are not its own
    again, _ = await start(serving_guild, register_commands=True)  # a restart: nothing is made twice
    assert again._category_channel is category and len(serving_guild.made) == 2


async def test_a_channel_is_looked_up_and_created_in_the_category_of_the_project_only():
    """A channel with the same name in the category of another project, or in none, is not this project's."""
    m = discord_messenger()
    runs = Channel(10, [], "adw-runs")
    m._guild = guild = Guild([Channel(11, [], "adw-org", OTHER_CATEGORY_ID), Channel(12, [], "adw-org", None), runs])
    assert await m._channel("adw-runs", forum=True) is runs and guild.made == []
    org = await m._channel("adw-org")
    assert guild.made == [("text", "adw-org", CATEGORY_ID)] and org.category_id == CATEGORY_ID
    assert await m._channel("adw-org") is org and len(guild.made) == 1  # kept by name


async def test_a_post_outside_the_category_of_the_project_is_not_read():
    """Every process on the server receives every post: one in another category belongs to another project."""
    m = discord_messenger()
    m._trusted_webhooks.add(1)
    own, other, loose = Channel(10, []), Channel(11, [], category_id=OTHER_CATEGORY_ID), Channel(12, [], category_id=None)
    m._guild = Guild([own, other, loose])
    in_thread = await m._ingest(posted(env(summary="a"), 1, thread_of(own, 100)), deliver=False)
    in_channel = await m._ingest(posted(env(summary="b"), 2, own), deliver=False)
    assert in_thread is not None and in_channel is not None
    assert await m._ingest(posted(env(summary="c"), 3, thread_of(other, 110)), deliver=False) is None
    assert await m._ingest(posted(env(summary="d"), 4, thread_of(loose, 120)), deliver=False) is None
    assert [s.message_id for s in await m.history("r1")] == ["1", "2"]


async def test_the_category_of_a_post_is_asked_from_discord_when_its_channel_is_not_cached():
    m = discord_messenger()
    m._trusted_webhooks.add(1)
    own, other = Channel(10, []), Channel(11, [], category_id=OTHER_CATEGORY_ID)
    threads = [thread_of(own, 100), thread_of(other, 110)]
    m._guild = guild = Guild([own, other], threads, cached=False)
    assert await m._ingest(posted(env(summary="a"), 1, Uncached(100)), deliver=False) is not None
    assert await m._ingest(posted(env(summary="b"), 2, Uncached(110)), deliver=False) is None
    assert guild.fetched == [100, 10, 110, 11]  # the thread, then its parent channel


async def test_a_slash_command_is_run_only_where_the_category_of_the_project_is():
    """The serving processes of all projects receive the command: the others must stay silent."""
    m = DiscordMessenger(DiscordConfig(guild_id=1), category="demo")
    own, other = Channel(10, [], "adw-control"), Channel(11, [], "adw-control", OTHER_CATEGORY_ID)

    async def typed_in(channel) -> bool:
        return await m.tree.interaction_check(SimpleNamespace(channel=channel))

    assert await typed_in(own) is False  # before the guild is ready the category is not known
    m._guild, m._category_channel = Guild([own, other]), SimpleNamespace(id=CATEGORY_ID)
    assert await typed_in(own) is True and await typed_in(thread_of(own, 100)) is True  # e.g. in the post of a run
    assert await typed_in(other) is False and await typed_in(thread_of(other, 110)) is False
    assert await typed_in(None) is False  # Discord sent no channel with the interaction


async def test_a_run_is_reloaded_from_the_threads_of_the_category_of_the_project_only():
    m = discord_messenger()
    m._trusted_webhooks.add(1)
    own = TextChannel(10, "adw-dept-develop", CATEGORY_ID)
    other = TextChannel(11, "adw-dept-develop", OTHER_CATEGORY_ID)
    posts: list = []
    of_the_run = thread_of(own, 100, "r1 · W1/develop", posts)
    posts += [posted(env(summary="second"), 2, of_the_run), posted(env(summary="first"), 1, of_the_run)]
    of_another_run = thread_of(own, 101, "r2 · W1/develop", [posted(env(run="r2"), 3, own)])
    own.listed = [of_the_run, of_another_run]
    other.listed = [thread_of(other, 110, "r1 · W1/develop")]
    m._guild = Guild([Category(CATEGORY_ID, "demo"), own, other])
    await m.load_run("r1")
    assert [s.envelope.summary for s in await m.history("r1")] == ["first", "second"]  # in the order of the ids
    assert await m.history("r2") == []
    assert own.scanned is True and other.scanned is False  # the channels of another project are not scanned


def _run_on_discord(deleted: list[str], **dept_thread) -> tuple[DiscordMessenger, SimpleNamespace, SimpleNamespace]:
    """A messenger that holds run ``r1`` as Discord does: a post in the forum of the runs (archived) and a
    thread in a department channel, beside a thread of run ``r2``. Returns the messenger, the post and the
    department thread of ``r1``."""
    m = discord_messenger()
    m._trusted_webhooks.add(1)
    forum = ForumChannel(20, "adw-runs", CATEGORY_ID)
    dept = TextChannel(10, "adw-dept-develop", CATEGORY_ID)
    post = deletable(thread_of(forum, 200, "r1"), deleted)
    post.parent = forum
    forum.archived = [post]
    posts: list = []
    in_dept = thread_of(dept, 100, "r1 · W1/develop", posts)
    posts.append(posted(env(summary="work"), 1, in_dept))
    in_dept.parent = dept
    other = deletable(thread_of(dept, 101, "r2 · W1/develop", [posted(env(run="r2"), 2, dept)]), deleted)
    other.parent = dept
    dept.listed = [deletable(in_dept, deleted, **dept_thread), other]
    m._guild = Guild([Category(CATEGORY_ID, "demo"), forum, dept])
    m._guild.me = SimpleNamespace(id=BOT_ID)
    return m, post, in_dept


async def test_the_threads_of_a_run_are_deleted_with_the_post_that_lists_the_run_last():
    deleted: list[str] = []
    m, post, in_dept = _run_on_discord(deleted)
    for run in ("r1", "r2"):
        await m.load_run(run)
    m._threads[("r1", in_dept.name)] = in_dept
    await m.check_deletable("r1")
    assert deleted == []  # the check deletes nothing
    await m.delete_run("r1")
    assert deleted == ["r1 · W1/develop", "r1"]  # the forum post is what lists the run: it goes last
    assert await m.history("r1") == [] and ("r1", in_dept.name) not in m._threads
    assert len(await m.history("r2")) == 1  # the threads of another run are left alone


async def test_a_run_is_not_deleted_where_the_bot_may_not_delete_threads():
    deleted: list[str] = []
    m, _, _ = _run_on_discord(deleted, allowed=False)
    await m.load_run("r1")
    for refused in (m.check_deletable, m.delete_run):
        with pytest.raises(RunDeletionRefused) as error:
            await refused("r1")
        assert "삭제할 수 없는 채널이 있습니다(adw-dept-develop)." in str(error.value)
        assert "스레드 관리(Manage Threads) 권한을 허용한 뒤" in str(error.value)
    assert deleted == [] and len(await m.history("r1")) == 1  # nothing is deleted, the forum post included


async def test_a_thread_discord_refuses_to_delete_leaves_the_run_listed():
    deleted: list[str] = []
    response = SimpleNamespace(status=403, reason="Forbidden")
    m, _, _ = _run_on_discord(deleted, error=discord.Forbidden(response, "Missing Permissions"))
    with pytest.raises(RunDeletionRefused, match="adw-dept-develop"):
        await m.delete_run("r1")
    assert deleted == []  # the post in the forum of the runs was not reached


async def test_a_thread_that_is_already_gone_does_not_stop_the_deletion():
    deleted: list[str] = []
    response = SimpleNamespace(status=404, reason="Not Found")
    m, _, _ = _run_on_discord(deleted, error=discord.NotFound(response, "Unknown Channel"))
    await m.delete_run("r1")
    assert deleted == ["r1"]


def test_permissions_that_cannot_be_resolved_leave_the_answer_to_the_deletion():
    forum = SimpleNamespace(id=20, name="adw-runs")

    def uncached(member):
        raise discord.ClientException("Parent channel not found")

    known = SimpleNamespace(parent=forum, parent_id=20, permissions_for=lambda member: SimpleNamespace(manage_threads=False))
    orphan = SimpleNamespace(parent=None, parent_id=30, permissions_for=uncached)
    me = SimpleNamespace(id=BOT_ID)
    assert undeletable_channels([known, known, orphan], me) == ["adw-runs"]  # a channel is named once
    assert undeletable_channels([known], None) == []  # the bot's own member is not cached


# ---------------------------------------------------------------------- discord: limits
@pytest.mark.parametrize(("sections", "messages"), [
    (["progress", "document"], ["progress\n\ndocument"]),
    (["p" * 988, "d" * 1000], ["p" * 988 + "\n\n" + "d" * 1000]),  # 1990 characters: the last that fit in one
    (["p" * 989, "d" * 1000], ["p" * 989, "d" * 1000]),
    (["progress", "d" * 3000], ["progress", "d" * 1990]),  # the document keeps the room it had on its own
    (["d" * 3000], ["d" * 1990]),
])
async def test_a_status_reply_is_split_by_its_sections_below_the_discord_content_limit(sections, messages):
    class Sink:
        async def status(self, run):
            return sections

    sent: list[str] = []

    async def defer(thinking: bool = False) -> None:
        return None

    async def send(text: str, *, allowed_mentions: discord.AllowedMentions) -> None:
        assert allowed_mentions.to_dict() == {"parse": []}  # a text an agent wrote notifies nobody
        sent.append(text)

    m = DiscordMessenger(DiscordConfig(guild_id=1), Sink(), category="demo")
    interaction = SimpleNamespace(response=SimpleNamespace(defer=defer), followup=SimpleNamespace(send=send))
    await m.tree.get_command("adw").get_command("status").callback(interaction)
    assert sent == messages


async def test_discord_start_gives_up_when_the_gateway_is_not_ready_in_time(monkeypatch):
    monkeypatch.setenv("ADW_TEST_TOKEN", "t")
    m = DiscordMessenger(DiscordConfig(guild_id=1, token_env="ADW_TEST_TOKEN"), category="demo",
                         register_commands=False)

    async def never_ready(token):
        await asyncio.Event().wait()

    async def handler(stored):
        return None

    timeouts: list[float | None] = []
    real_wait = asyncio.wait

    async def short_wait(tasks, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        timeouts.append(timeout)
        return await real_wait(tasks, timeout=0.01, return_when=return_when)

    monkeypatch.setattr(m.client, "start", never_ready)
    monkeypatch.setattr(asyncio, "wait", short_wait)
    with pytest.raises(SetupError, match="Discord가 60초 안에 연결되지 않았습니다"):
        await m.start(handler)
    assert timeouts == [60]
    m._client_task.cancel()


def test_the_rate_limiter_defaults_stay_below_the_discord_limits():
    defaults = {name: p.default for name, p in inspect.signature(RateLimiter).parameters.items()}
    assert defaults == {"global_rate": 45.0, "global_burst": 45, "per_key_rate": 0.5, "per_key_burst": 5}
    limiter = RateLimiter()
    assert (limiter.global_bucket.rate, limiter.global_bucket.capacity) == (45.0, 45.0)


# ---------------------------------------------------------------------- codec
def test_an_inline_post_carries_the_envelope_in_an_adw_fence_after_the_summary():
    e = env(summary="build it")
    assert encode(e).content == f"{header(e)}\nbuild it\n```adw\n{e.model_dump_json(exclude_none=True)}\n```"
    bare = env()
    assert encode(bare).content == f"{header(bare)}\n```adw\n{bare.model_dump_json(exclude_none=True)}\n```"
    quoted = encode(env(summary="a ```adw b ``` c")).content
    assert quoted.split("\n```adw")[0] == f"{header(e)}\na '''adw b ''' c"  # the summary opens no fence


def test_the_attachment_fallback_cuts_the_summary_to_its_budget():
    long = env(payload={"plan": "x" * 5000}, summary="s" * 3000)
    head = header(long)
    kept = 2000 - len(head) - 64 - 1  # the last character of the budget is the ellipsis
    assert encode(long).content == f"{head}\n{'s' * kept}…\n(envelope attached: envelope.json)"
    short = env(payload={"plan": "x" * 5000}, summary="brief")
    assert encode(short).content == f"{head}\nbrief\n(envelope attached: envelope.json)"


# ---------------------------------------------------------------------- file ledger
async def test_a_run_is_read_again_only_by_a_reader_whose_file_has_changed(tmp_path, monkeypatch):
    import src.messaging.file_transport as ft

    reads: list[tuple[str, bool]] = []
    real = ft.read_ledger

    def counting(path, *, repair=True):
        reads.append((path.name, repair))
        return real(path, repair=repair)

    monkeypatch.setattr(ft, "read_ledger", counting)
    ledger = tmp_path / "ledger"
    serving = FileMessenger(ledger, fsync=False)
    await serving.observe()
    first = env(type=MsgType.STATUS)
    await serving.post(first)
    await serving.history("r1")
    await serving.load_run("r1")
    await serving.post(env(type=MsgType.STATUS))
    await serving.ack("r1", first.id)
    assert reads == [("r1.jsonl", True)]  # the serving process reads a run once: its posts keep memory current

    reads.clear()
    reader = FileMessenger(ledger, fsync=False, exclusive=False)
    assert len(await reader.history("r1")) == 2
    await reader.load_run("r1")
    await reader.ack("r1", first.id)  # already acked: nothing is appended
    assert len(await reader.history("r1")) == 2
    assert reads == [("r1.jsonl", False)]  # an unchanged file is served from memory
    await serving.post(env(type=MsgType.STATUS))
    assert len(await reader.history("r1")) == 3
    await reader.load_run("r1")
    assert reads == [("r1.jsonl", False)] * 2  # the file grew: read again, once
    await serving.close()
    await reader.close()
