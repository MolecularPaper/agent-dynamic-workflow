"""Messaging behaviour that depends on a rule or a fixed value used in more than one place."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from src.config import DiscordConfig
from src.domain.envelope import Envelope, MsgType
from src.errors import SetupError
from src.messaging.discord_transport import DiscordMessenger, resolve_destination, run_of_thread
from src.messaging.envelope_codec import ATTACHMENT_NAME, display_name, encode, header
from src.messaging.file_transport import FileMessenger
from src.messaging.ratelimit import RateLimiter

BOT_ID = 42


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
    """A text channel as far as the messenger uses one: its webhooks and its threads."""

    def __init__(self, channel_id: int, hooks: list[Hook]) -> None:
        self.id = channel_id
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


def foreign_hooks() -> list[Hook]:
    """Webhooks that are not this bot's ``adw`` webhook: another creator, another name, no creator."""
    return [Hook(2, owner=99), Hook(3, name="other"), Hook(4, owner=None)]


def discord_messenger(bot_id: int | None = BOT_ID) -> DiscordMessenger:
    m = DiscordMessenger(DiscordConfig(guild_id=1), register_commands=False)
    m.client = SimpleNamespace(user=None if bot_id is None else SimpleNamespace(id=bot_id))
    m._guild = SimpleNamespace(id=1)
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
        channel=SimpleNamespace(id=9),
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
    made: list[tuple[str, str]] = []

    class Guild:
        id = 1

        async def fetch_channels(self) -> list:
            return []

        async def create_forum(self, name: str) -> Channel:
            made.append(("forum", name))
            return Channel(len(made), [])

        async def create_text_channel(self, name: str) -> Channel:
            made.append(("text", name))
            return Channel(len(made), [])

    m = discord_messenger()
    m._guild = Guild()
    for e in (env(work_item="W1"), env(type=MsgType.ORG_PROPOSAL, sender="hr", to="director"),
              env(work_item="W1/develop/core/K1")):
        await m._thread_for(e.run, resolve_destination(e, m.cfg))
    assert made == [("forum", "adw-runs"), ("text", "adw-org"), ("text", "adw-dept-develop")]


def test_a_thread_name_is_parsed_back_to_the_run_it_was_built_from():
    cfg = DiscordConfig(guild_id=1)
    org = resolve_destination(env(type=MsgType.ORG_PROPOSAL, sender="hr", to="director"), cfg)
    run = resolve_destination(env(work_item="W1"), cfg)
    dept = resolve_destination(env(work_item="W1/develop/core/K1"), cfg)
    assert [d.kind for d in (org, run, dept)] == ["org", "run", "dept"]
    assert [d.thread_name for d in (org, run, dept)] == ["r1 · org", "r1", "r1 · W1/develop"]
    assert [run_of_thread(d.thread_name) for d in (org, run, dept)] == ["r1", "r1", "r1"]
    assert run_of_thread("r1 · a · b") == "r1" and run_of_thread(" r1 ") == "r1"


# ---------------------------------------------------------------------- discord: limits
async def test_a_long_status_reply_is_cut_below_the_discord_content_limit():
    class Sink:
        async def status(self, run):
            return "x" * 3000

    sent: list[str] = []

    async def defer(thinking: bool = False) -> None:
        return None

    async def send(text: str) -> None:
        sent.append(text)

    m = DiscordMessenger(DiscordConfig(guild_id=1), Sink())
    interaction = SimpleNamespace(response=SimpleNamespace(defer=defer), followup=SimpleNamespace(send=send))
    await m.tree.get_command("adw").get_command("status").callback(interaction)
    assert sent == ["x" * 1990]


async def test_discord_start_gives_up_when_the_gateway_is_not_ready_in_time(monkeypatch):
    monkeypatch.setenv("ADW_TEST_TOKEN", "t")
    m = DiscordMessenger(DiscordConfig(guild_id=1, token_env="ADW_TEST_TOKEN"), register_commands=False)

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
    with pytest.raises(SetupError, match="Discord did not become ready within 60s"):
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
