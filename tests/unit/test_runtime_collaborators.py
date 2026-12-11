"""The objects the runtime delegates to, used through their own interface: the provider pauses, the failure
policy, the organization of a run, and the checks and delivery."""

from __future__ import annotations

import math
import time

import pytest

from src.agents.executor import ProviderUnavailable, UsageLimitReached
from src.config import AdwConfig
from src.domain.envelope import Envelope, MsgType
from src.domain.org import REGISTRY_PATH
from src.domain.work import RunView
from src.gitops import naming
from src.gitops.service import GitError, GitService
from src.llm.router import ModelRouter
from src.messaging.memory_transport import InMemoryMessenger
from src.orchestration.context import BudgetPaused
from src.orchestration.delivery import Delivery
from src.orchestration.failures import retry_note
from src.orchestration.orgops import OrgOperations
from src.orchestration.pauses import ProviderPause
from tests.conftest import build_runtime, fake_catalog, sh
from tests.unit.test_failure_policy import Failing, staffed, until, view_of


async def _directive(rt, run: str = "r1") -> Envelope:
    return await rt.send(run, MsgType.DIRECTIVE, "user", "director", payload={"instruction": "x", "base_branch": "main"})


async def _statuses(messenger, kind: str, run: str = "r1") -> list[Envelope]:
    return [e for e in (await view_of(messenger, run)).of_type(MsgType.STATUS) if e.payload.get("kind") == kind]


# ---------------------------------------------------------------------------- provider pauses
async def test_a_pause_holds_the_messages_of_its_provider_until_nothing_is_left_to_lift_it(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    directive = await _directive(rt)
    pauses = rt.provider_pauses
    assert not await pauses.holds(directive)  # nothing is paused
    pauses.active["fake"] = ProviderPause(provider="fake", kind="usage_limit", until=time.time() + 3600)
    assert await pauses.holds(directive) and pauses.active["fake"].runs == {"r1"}
    pauses.active["fake"].until = time.time() - 1  # over, and no timer is armed that would end it
    assert not await pauses.holds(directive) and pauses.active == {}


async def test_forgetting_a_run_ends_the_cooldowns_that_only_it_waited_for(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    pauses = rt.provider_pauses
    later = time.time() + 600
    alone = pauses.pause_at("gpt", later, "retry", 1, "r1")
    pauses.pause_at("xai", later, "retry", 1, "r1")
    pauses.pause_at("xai", later, "retry", 1, "r2")
    pauses.pause_at("fake", later, "usage_limit", 0, "r1")
    pauses.forget_run("r1")
    assert alone.timer.cancelled() and sorted(pauses.active) == ["fake", "xai"]
    assert pauses.active["xai"].runs == {"r2"} and pauses.active["fake"].runs == set()  # a plan limit stays
    assert pauses.cancel() == []  # no resume was in progress
    assert all(p.timer.cancelled() for p in pauses.active.values())


async def test_the_snapshot_counts_a_run_as_paused_only_when_nothing_of_it_is_active(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    pauses = rt.provider_pauses
    now = time.time()
    pauses.pause_at("gpt", now + 600, "usage_limit", 0, "r1")
    pauses.pause_at("xai", now + 900, "retry", 2, "r1")
    pauses.pause_at("xai", now + 900, "retry", 2, "r2")
    shot = pauses.snapshot({"r2"})
    assert list(shot["usage_limits"]) == ["gpt"] and shot["usage_limit_until"] == shot["usage_limits"]["gpt"]
    assert [(p["provider"], p["kind"], p["attempt"], p["runs"]) for p in shot["pauses"]] == [
        ("gpt", "usage_limit", 0, ["r1"]), ("xai", "retry", 2, ["r1", "r2"])]
    assert shot["paused_runs"] == ["r1"]  # r2 has a message queued or running
    xai_until = shot["pauses"][1]["until"]
    assert shot["paused_until"] == {"r1": xai_until, "r2": xai_until}  # the last provider a run waits for
    health = rt.health()
    assert {key: health[key] for key in shot} == pauses.snapshot(set())  # health() reports the same picture
    pauses.cancel()


async def test_a_successful_turn_starts_the_cooldown_steps_of_its_provider_over(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None, retry_backoff=[1, 5])
    directive = await _directive(rt)
    pauses = rt.provider_pauses
    failure = ProviderUnavailable("provider fake kept failing: 429", "fake")
    await pauses.cooldown(directive, failure)
    await pauses.cooldown(directive, failure)
    pauses.turn_succeeded("team-model")  # a model of the provider that failed
    await pauses.cooldown(directive, failure)
    assert [e.payload["attempt"] for e in await _statuses(messenger, "retry")] == [1, 2, 1]
    pauses.cancel()


async def test_a_usage_limit_that_names_neither_provider_nor_reset_pauses_the_provider_of_the_agent(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    directive = await _directive(rt)
    pauses = rt.provider_pauses
    began = time.time()
    provider, reset = await pauses.pause_for_usage_limit(directive, UsageLimitReached("limit", None))
    assert provider == "fake" and 300 <= reset - began <= 360  # the default wait, from when the limit was met
    assert pauses.active["fake"].until == reset + pauses.limit_resume_margin
    notices = await _statuses(messenger, "usage_limit")
    assert len(notices) == 1 and notices[0].to == "user" and notices[0].payload["provider"] == "fake"
    pauses.cancel()


async def test_lifting_ends_the_cooldowns_of_a_run_and_on_request_its_usage_limits(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    await _directive(rt)
    pauses = rt.provider_pauses
    later = time.time() + 600
    cooldown = pauses.pause_at("gpt", later, "retry", 1, "r1")
    limit = pauses.pause_at("fake", later, "usage_limit", 0, "r1")
    await pauses.lift("r1")
    assert list(pauses.active) == ["fake"] and cooldown.timer.cancelled() and not limit.timer.cancelled()
    await pauses.lift("r1", lift_limit=True)
    assert pauses.active == {} and limit.timer.cancelled()
    lifts = await _statuses(messenger, "usage_limit_lifted")
    assert len(lifts) == 1 and lifts[0].to == "user" and lifts[0].payload["provider"] == "fake"


# ---------------------------------------------------------------------------- failure policy
async def test_the_retry_note_quotes_the_failure_of_the_attempt_before(repo):
    rt, _, _, _ = build_runtime(repo, lambda *_: None)
    directive = await _directive(rt)
    assert retry_note(await rt.view("r1"), directive) is None  # a first attempt gets no note
    await rt.send("r1", MsgType.ERROR, "runtime", "user", reply_to=directive.id,
                  payload={"kind": "handler", "error": "the turn limit was reached"})
    note = retry_note(await rt.view("r1"), directive)
    assert note is not None and note.startswith("This is attempt 2") and "the turn limit was reached" in note


async def test_a_usage_limit_with_failover_moves_the_agents_and_retries_the_message_at_once(repo):
    rt, messenger, ctx = await staffed(repo)
    rt.cfg.workflow.failover_on_usage_limit = True
    worker = rt.handlers["wkr"] = Failing(UsageLimitReached("limit", time.time() + 3600, provider="gpt"))
    await rt.send("r1", MsgType.TASK, "ldr:develop/core", "wkr:develop/core/alice", work_item="W1/develop/core/K1")
    await until(lambda: worker.calls == 2)  # not after the reset: on the model of another provider
    await rt.idle()
    assert rt.spec_for(ctx, "wkr:develop/core/alice").model == "backup-model"
    assert rt.provider_pauses.active["gpt"].kind == "usage_limit"  # the provider itself waits for its reset
    assert not math.isinf(rt.router.blocked["provider:gpt"])  # out of the routing until then, not for good
    moved = (await _statuses(messenger, "reassign"))[0]
    assert moved.payload["reason"] == "usage limit on provider gpt"
    assert (await view_of(messenger)).unacked_actionable() == []
    await rt.stop()


async def test_a_redispatched_message_is_queued_again_after_its_delay(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    seen: list[str] = []

    class PausedOnce:
        async def handle(self, env):
            seen.append(env.id)
            if len(seen) == 1:
                raise BudgetPaused()  # leaves the message unacked

    rt.handlers["director"] = PausedOnce()
    await rt.start()
    directive = await _directive(rt)
    await rt.idle()
    stored = next(m for m in await messenger.history("r1") if m.envelope.id == directive.id)
    assert seen == [directive.id] and not stored.acked
    rt.redispatch(stored, 0.0)
    assert rt.health()["retrying"] == 1
    await rt.idle()
    assert seen == [directive.id] * 2 and stored.acked and rt.health()["retrying"] == 0
    await rt.stop()
    rt.redispatch(stored, 0.0)  # a stopped runtime arms no timer
    assert rt.health()["retrying"] == 0


# ---------------------------------------------------------------------------- organization and delivery
async def test_the_organization_of_a_run_is_built_changed_and_read_without_a_runtime(repo):
    cfg = AdwConfig(project="demo")
    git = GitService(repo, repo.parent / "worktrees")
    orgs = OrgOperations(config=cfg, git=git, router=ModelRouter(fake_catalog(), {"fake"}, cfg.models.management_model))
    messenger = InMemoryMessenger()
    await messenger.post(Envelope(run="r1", type=MsgType.DIRECTIVE, sender="user", to="director",
                                  payload={"instruction": "x", "base_branch": "main"}))
    ctx = await orgs.build_context("r1", RunView(await messenger.history("r1")))
    assert (ctx.base_branch, ctx.work_branch) == ("main", naming.base_branch("r1"))
    assert REGISTRY_PATH in await git.list_files(ctx.work_branch)  # the seeded registry is committed
    assert orgs.spec_for(ctx, "director").model == cfg.models.management_model
    assert orgs.spec_for(ctx, "mgr:develop") is ctx.org.department("develop").manager
    with pytest.raises(KeyError):
        orgs.spec_for(ctx, "wkr:develop/core/nobody")
    await orgs.apply_org(ctx, lambda org: org.add_team("develop", "core", "Core", "python"), "add a team")
    assert orgs.spec_for(ctx, "ldr:develop/core") is ctx.org.department("develop").team("core").leader
    assert "core" in await git.read_file(ctx.work_branch, REGISTRY_PATH)  # committed before it is visible
    with pytest.raises(RuntimeError, match="has no DIRECTIVE"):
        await orgs.build_context("r2", RunView([]))


async def test_the_pr_base_and_the_checks_are_resolved_without_a_runtime(repo):
    cfg = AdwConfig(project="demo")
    delivery = Delivery(config=cfg, git=GitService(repo, repo.parent / "worktrees"), pr_creator=None)
    assert await delivery.pr_base("main") == "main" and await delivery.pr_base("HEAD") == "main"
    commit = sh("git", "rev-parse", "HEAD", cwd=repo)
    with pytest.raises(GitError, match="the PR base must be a branch"):
        await delivery.pr_base(commit)
    cfg.git.create_pr = False
    assert await delivery.pr_base(commit) == commit  # a run on a commit, without a PR
    assert await delivery.run_checks("main", []) == []  # the plan of the run names no check command


async def test_a_final_check_passes_the_rule_of_worker_commands_again_when_it_is_run(repo):
    cfg = AdwConfig(project="demo")
    cfg.tools.allowed_commands = ["git --version", "adw-no-such-program"]
    delivery = Delivery(config=cfg, git=GitService(repo, repo.parent / "worktrees"), pr_creator=None)
    ran, refused, chained, missing = await delivery.run_checks(
        "main", ["git --version", "git status", "git --version; true", "adw-no-such-program"])
    assert ran["exit_code"] == 0 and "git version" in ran["output"]
    assert refused["exit_code"] is None and refused["output"].startswith("not run: command not in the allow-list")
    assert chained["exit_code"] is None and chained["output"].startswith("not run: shell operators are not allowed")
    assert missing["exit_code"] is None and missing["output"].startswith("not run: ")  # the program is not installed
