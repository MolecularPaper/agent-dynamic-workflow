from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.config import DiscordConfig
from src.domain.envelope import Envelope, MsgType, Usage
from src.i18n import t
from src.messaging.discord_transport import resolve_destination, run_of_thread
from src.messaging.envelope_codec import ATTACHMENT_NAME, decode, display_name, encode
from src.messaging.memory_transport import InMemoryMessenger
from src.messaging.ratelimit import TokenBucket


def env(**kw) -> Envelope:
    base = {"run": "r1", "type": MsgType.WORK_ORDER, "sender": "director", "to": "div:engineering"}
    return Envelope(**{**base, **kw})


def test_codec_roundtrip_inline():
    e = env(work_item="W1", summary="build it", payload={"objective": "x"})
    wire = encode(e)
    assert not wire.attachments and len(wire.content) <= 2000
    assert "[Director → engineering · Division] WORK_ORDER `W1`" in wire.content
    assert decode(wire.content) == e


def test_codec_large_payload_goes_to_attachment():
    e = env(payload={"plan": "x" * 5000}, summary="s" * 3000)
    wire = encode(e)
    assert ATTACHMENT_NAME in wire.attachments and len(wire.content) <= 2000
    assert decode(wire.content, wire.attachments) == e


def test_usage_keeps_its_subscription_part_through_sums_and_the_codec():
    login = Usage(model="opus", input_tokens=10, output_tokens=2, usd=0.3, subscription_usd=0.3)
    key = Usage(model="gpt", input_tokens=5, output_tokens=1, usd=0.2)
    total = login + key + login
    assert (total.usd, total.subscription_usd, total.billed_usd) == (0.8, 0.6, 0.2)
    assert (login.billed_usd, key.billed_usd, Usage().billed_usd) == (0.0, 0.2, 0.0)
    e = env(usage=login)
    assert decode(encode(e).content) == e and decode(encode(e).content).usage.subscription_usd == 0.3


def test_a_record_written_before_the_subscription_part_is_billed_in_full():
    """The histories of earlier versions carry no ``subscription_usd``: their cost stays in the run budget."""
    old = encode(env(usage=Usage(model="opus", usd=0.5))).content.replace(',"subscription_usd":0.0', "")
    assert "subscription_usd" not in old
    usage = decode(old).usage
    assert (usage.usd, usage.subscription_usd, usage.billed_usd) == (0.5, 0.0, 0.5)


def test_decode_ignores_plain_messages():
    assert decode("hello there") is None
    assert decode("```adw\nnot json\n```") is None


def test_display_name():
    assert display_name("ldr:develop/backend") == "develop/backend · Leader"
    assert display_name("director") == "Director"


def test_discord_routing():
    cfg = DiscordConfig(guild_id=1)
    org = resolve_destination(env(type=MsgType.ORG_PROPOSAL, sender="hr", to="director"), cfg)
    assert (org.kind, org.channel_name, org.thread_name) == ("org", "adw-org", "r1 · org")
    run = resolve_destination(env(work_item="W1"), cfg)
    assert (run.kind, run.channel_name, run.thread_name) == ("run", "adw-runs", "r1")
    dept = resolve_destination(env(work_item="W1/develop/core/K1", sender="ldr:develop/core",
                                   to="wkr:develop/core/a"), cfg)
    assert (dept.kind, dept.channel_name, dept.thread_name) == ("dept", "adw-dept-develop", "r1 · W1/develop")
    assert run_of_thread(dept.thread_name) == "r1"
    # team/worker proposals travel in the department thread even though HR is involved
    prop = resolve_destination(env(type=MsgType.TEAM_PROPOSAL, sender="mgr:develop", to="hr", work_item="W1/develop"), cfg)
    assert prop.kind == "dept"


async def test_memory_messenger_delivers_and_acks():
    m = InMemoryMessenger()
    got: list[str] = []

    async def handler(stored):
        got.append(stored.envelope.id)

    await m.start(handler)
    e = env()
    await m.post(e)
    await asyncio.sleep(0.01)
    assert got == [e.id]
    await m.ack("r1", e.id)
    assert (await m.history("r1"))[0].acked


async def test_token_bucket_waits_when_empty():
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(d):
        slept.append(d)
        now[0] += d

    bucket = TokenBucket(rate_per_sec=2, burst=1, clock=lambda: now[0], sleep=fake_sleep)
    assert await bucket.acquire() == 0
    waited = await bucket.acquire()
    assert waited == pytest.approx(0.5)
    assert slept == [pytest.approx(0.5)]


def test_only_adw_webhooks_in_the_guild_are_trusted():
    from src.messaging.discord_transport import is_trusted_origin

    trusted = {111}
    assert is_trusted_origin(1, 111, 1, trusted)
    assert not is_trusted_origin(1, None, 1, trusted)  # a human typing an adw block
    assert not is_trusted_origin(1, 222, 1, trusted)  # a foreign webhook or bot
    assert not is_trusted_origin(2, 111, 1, trusted)  # another guild
    assert not is_trusted_origin(None, 111, 1, trusted)  # direct message


def test_malformed_attachment_is_ignored():
    assert decode("header", {ATTACHMENT_NAME: b"{not json"}) is None
    assert decode("header", {ATTACHMENT_NAME: b'{"run": "r1"}'}) is None  # schema violation


def test_summary_with_code_fences_does_not_break_decoding():
    e = env(summary="quote:\n```adw\n{broken\n```\nend")
    wire = encode(e)
    decoded = decode(wire.content)
    assert decoded is not None and decoded.id == e.id


async def test_mailbox_survives_ack_failures(tmp_path):
    from src.messaging.memory_transport import InMemoryMessenger
    from tests.conftest import build_runtime

    class FlakyAck(InMemoryMessenger):
        fail = True

        async def ack(self, run, env_id):
            if self.fail:
                self.fail = False
                raise RuntimeError("discord 503")
            await super().ack(run, env_id)

    rt, messenger, _, _ = build_runtime(tmp_path, lambda r, s: "x", messenger=FlakyAck())
    await rt.start()
    first = env(type=MsgType.STATUS, to="nobody:x")
    second = env(type=MsgType.STATUS, to="nobody:x")
    await messenger.post(first)
    await messenger.post(second)
    await rt.idle()
    history = {m.envelope.id: m.acked for m in await messenger.history("r1")}
    assert history[first.id] is False and history[second.id] is True  # loop kept running
    assert rt.errors
    await rt.stop()


async def test_archived_threads_are_reused_and_reopened():
    from types import SimpleNamespace

    from src.messaging.discord_transport import find_thread

    edits, scans = [], []

    class Thread(SimpleNamespace):
        async def edit(self, **kwargs):
            edits.append((self.name, kwargs))

    class Channel:
        id = 7
        threads = [Thread(name="active")]

        async def archived_threads(self, limit=None):
            scans.append(limit)
            for thread in (Thread(name="old"), Thread(name="dept-w1")):
                yield thread

    cache: dict = {}
    channel = Channel()
    assert (await find_thread(channel, "active", cache)).name == "active" and edits == [] and scans == []
    assert (await find_thread(channel, "dept-w1", cache)).name == "dept-w1"
    assert edits == [("dept-w1", {"archived": False})]
    assert await find_thread(channel, "missing", cache) is None
    assert await find_thread(channel, "missing-too", cache) is None
    assert scans == [None]  # the archive is scanned once per channel


async def test_a_thread_archived_after_the_scan_is_still_found():
    from types import SimpleNamespace

    from src.messaging.discord_transport import find_thread

    scans = []

    class Thread(SimpleNamespace):
        async def edit(self, **kwargs):
            pass

    class Channel:
        id = 7
        threads = [Thread(name="dept-w1")]
        archive: list = []

        async def archived_threads(self, limit=None):
            scans.append(limit)
            for thread in self.archive:
                yield thread

    cache: dict = {}
    channel = Channel()
    assert await find_thread(channel, "new-run", cache) is None  # the first scan sees dept-w1 as active
    channel.archive, channel.threads = channel.threads, []  # Discord auto-archives it days later
    assert (await find_thread(channel, "dept-w1", cache)).name == "dept-w1"
    assert await find_thread(channel, "another-new-run", cache) is None
    assert len(scans) == 2  # rescanned only for the thread that was active at the first scan


async def test_discord_without_a_guild_or_a_token_is_a_setup_error(monkeypatch):
    from src.errors import SetupError
    from src.messaging.discord_transport import DiscordMessenger
    from src.problems import DISCORD_GUILD_UNREACHABLE, DISCORD_TOKEN_MISSING

    with pytest.raises(SetupError, match="Discord 서버 id가 없습니다") as no_guild:
        DiscordMessenger(DiscordConfig(), category="demo")
    assert no_guild.value.problem == DISCORD_GUILD_UNREACHABLE
    with pytest.raises(SetupError, match="Discord 카테고리 이름이 없습니다"):  # a project whose name is blank
        DiscordMessenger(DiscordConfig(guild_id=1), category="")
    monkeypatch.delenv("ADW_TEST_TOKEN", raising=False)
    messenger = DiscordMessenger(DiscordConfig(guild_id=1, token_env="ADW_TEST_TOKEN"), category="demo")

    async def handler(stored):
        return None

    with pytest.raises(SetupError, match="Discord 봇 토큰이 없습니다") as no_token:
        await messenger.start(handler)
    assert no_token.value.problem == DISCORD_TOKEN_MISSING


def test_discord_startup_failures_say_what_the_operator_does_about_them():
    """The failures an operator meets while setting the bot up are explained by their kind and name the problem
    the dashboard offers remedies for; any other keeps the exception, which is what the log needs."""
    import discord

    from src.messaging.discord_transport import _startup_error
    from src.problems import DISCORD_GUILD_UNREACHABLE, DISCORD_INTENT_DISABLED, DISCORD_TOKEN_REJECTED

    response = SimpleNamespace(status=403, reason="Forbidden")
    cases = [
        (discord.LoginFailure("Improper token has been passed."), "봇 토큰을 거부했습니다", DISCORD_TOKEN_REJECTED),
        (discord.PrivilegedIntentsRequired(None), "Message Content Intent를 켜세요", DISCORD_INTENT_DISABLED),
        (discord.NotFound(response, "Unknown Guild"), "'서버(길드) id'가 맞는지 확인하세요", DISCORD_GUILD_UNREACHABLE),
        (discord.Forbidden(response, "Missing Access"), "applications.commands", DISCORD_GUILD_UNREACHABLE),
    ]
    for exc, text, problem in cases:
        error = _startup_error(exc)
        assert text in str(error) and error.problem == problem
    other = _startup_error(RuntimeError("boom"))
    assert str(other) == "Discord 연결을 준비하지 못했습니다(RuntimeError('boom'))." and other.problem is None


async def test_discord_start_reports_login_and_setup_failures(monkeypatch):
    from src.config import DiscordConfig
    from src.messaging.discord_transport import DiscordMessenger

    monkeypatch.setenv("ADW_TEST_TOKEN", "t")
    cfg = DiscordConfig(guild_id=1, token_env="ADW_TEST_TOKEN")

    async def handler(stored):
        return None

    login_failed = DiscordMessenger(cfg, category="demo")

    async def bad_login(token):
        raise RuntimeError("401 Unauthorized")

    monkeypatch.setattr(login_failed.client, "start", bad_login)
    with pytest.raises(RuntimeError, match="401 Unauthorized"):
        await asyncio.wait_for(login_failed.start(handler), timeout=5)  # fails fast, not after 60s

    setup_failed = DiscordMessenger(cfg, category="demo")

    async def missing_guild(guild_id):
        raise RuntimeError("Missing Access")

    async def connect(token):
        await setup_failed.client.on_ready()
        await asyncio.Event().wait()  # stay connected

    monkeypatch.setattr(setup_failed.client, "get_guild", lambda guild_id: None)
    monkeypatch.setattr(setup_failed.client, "fetch_guild", missing_guild)
    monkeypatch.setattr(setup_failed.client, "start", connect)
    with pytest.raises(RuntimeError, match="Missing Access"):
        await asyncio.wait_for(setup_failed.start(handler), timeout=5)
    setup_failed._client_task.cancel()


async def test_a_failing_slash_command_reports_the_error_to_the_user():
    from types import SimpleNamespace

    from discord import app_commands

    from src.messaging.discord_transport import report_command_error

    sent = []

    class Response:
        def __init__(self, done):
            self.done = done

        def is_done(self):
            return self.done

        async def send_message(self, text, ephemeral=False):
            sent.append(("response", text, ephemeral))

    class Followup:
        async def send(self, text):
            sent.append(("followup", text))

    deferred = SimpleNamespace(response=Response(True), followup=Followup())
    wrapped = app_commands.CommandInvokeError.__new__(app_commands.CommandInvokeError)
    wrapped.original = RuntimeError("run r9 has no DIRECTIVE")
    await report_command_error(deferred, wrapped)
    fresh = SimpleNamespace(response=Response(False), followup=Followup())
    await report_command_error(fresh, app_commands.AppCommandError("x" * 3000))
    assert sent[0] == ("followup", t("discord.error", cause="run r9 has no DIRECTIVE"))
    assert sent[1][0] == "response" and sent[1][2] is True and len(sent[1][1]) == 1990


def test_the_command_tree_reports_errors():
    from src.config import DiscordConfig
    from src.messaging.discord_transport import DiscordMessenger

    messenger = DiscordMessenger(DiscordConfig(guild_id=1), category="demo")
    assert messenger.tree.on_error.__name__ == "on_command_error"


def test_an_observe_only_messenger_registers_no_slash_commands():
    """An observing process shares the bot token with the serving one: Discord delivers interactions to
    both gateway sessions, so only the serving process may own the /adw commands."""
    from src.config import DiscordConfig
    from src.messaging.discord_transport import DiscordMessenger

    serving = DiscordMessenger(DiscordConfig(guild_id=1), category="demo")
    assert [c.name for c in serving.tree.get_commands()] == ["adw"]
    observer = DiscordMessenger(DiscordConfig(guild_id=1), category="demo", register_commands=False)
    assert observer.tree.get_commands() == [] and observer.register_commands is False



async def test_a_notice_of_the_program_is_posted_in_the_control_channel():
    """A notice (an update of the program began or ended) goes through the webhook of the control channel, so the
    bot needs no permission to send there; it is no envelope, so no run takes it as a message."""
    from src.messaging.discord_transport import DiscordMessenger

    assert await InMemoryMessenger().notify("the program is being updated") is None  # a transport without such a place

    sent: list[dict] = []

    class Webhook:
        id, name, user = 77, "adw", SimpleNamespace(id=5)

        async def send(self, **message):
            sent.append(message)

    class Channel:
        id = 10
        created = 0

        async def webhooks(self):
            return [SimpleNamespace(id=76, name="adw", user=SimpleNamespace(id=6)), Webhook()]  # the first is another bot's

        async def create_webhook(self, name):
            Channel.created += 1
            return Webhook()

    messenger = DiscordMessenger(DiscordConfig(guild_id=1, control_channel="adw-control"), category="demo")
    messenger.client._connection.user = SimpleNamespace(id=5)
    messenger._channels["adw-control"] = Channel()  # type: ignore[assignment]
    messenger._ready.set()
    await messenger.notify("@everyone ADW is being updated " + "x" * 3000)
    await messenger.notify("done")
    assert Channel.created == 0 and messenger._trusted_webhooks == {77}  # the webhook this bot already has, found once
    assert [m["username"] for m in sent] == ["ADW", "ADW"] and sent[1]["content"] == "done"
    assert len(sent[0]["content"]) == 1990  # what one Discord message holds
    mentions = sent[0]["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles) == (False, False, False)  # the text pings nobody
    assert decode(sent[1]["content"], {}) is None  # no run's history takes it
