"""Regressions of the PR #7 review: the conflict loop has a bound, unquoted secrets are kept, and a worktree
being created is never deleted from under git."""

from __future__ import annotations

import asyncio

import pytest
import yaml

from src.domain.envelope import Envelope, MsgType, Verdict
from src.domain.work import RunView
from src.gitops import naming
from src.gitops.service import GitError, GitService, MergeResult
from src.secrets import SecretStore
from tests.conftest import build_runtime


def _submission(run: str, sender: str, to: str, work_item: str) -> Envelope:
    return Envelope(run=run, type=MsgType.SUBMISSION, sender=sender, to=to, work_item=work_item, summary="done")


async def test_the_conflict_loop_is_bounded_like_quality_rounds(repo):
    """Conflict FEEDBACKs are not quality rounds, but they are counted on their own: after
    max_feedback_rounds of them the Manager rejects (reset + new work order) and escalates, instead of
    sending the Leader down the synchronization path until the budget is gone."""
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    wi, twi = "W1/develop", "W1/develop/core"
    dept_branch, team_branch = naming.dept_branch(run, wi), naming.team_branch(run, twi)
    await rt.git.create_branch(dept_branch, ctx.work_branch)
    await rt.git.create_branch(team_branch, dept_branch)
    await rt.send(run, MsgType.WORK_ORDER, "mgr:develop", "ldr:develop/core", work_item=twi, branch=team_branch,
                  payload={"goal": "g"})

    async def can_merge(target, source):  # another team keeps landing first
        return MergeResult(merged=False, conflicts=["calc.py"])

    rt.git.can_merge = can_merge  # type: ignore[method-assign]
    limit = rt.cfg.workflow.max_feedback_rounds
    for _ in range(limit):
        await rt.handlers["mgr"].on_team_submission(_submission(run, "ldr:develop/core", "mgr:develop", twi))
    view = RunView(await messenger.history(run))
    assert view.review_rounds(twi, "mgr:develop", conflicts=True) == limit
    assert view.review_rounds(twi, "mgr:develop") == 0  # none of them counts as a quality round
    assert all(r.payload["verdict"] == "FEEDBACK" and "conflict" in r.payload for r in view.of_type(MsgType.REVIEW))

    await rt.handlers["mgr"].on_team_submission(_submission(run, "ldr:develop/core", "mgr:develop", twi))
    view = RunView(await messenger.history(run))
    last = view.last(MsgType.REVIEW, work_item=twi)
    assert last.verdict == Verdict.REJECT and last.payload["conflict"]["sync_ref"] == dept_branch
    # The REJECT is a conflict round too, never a quality round: a later real REJECT keeps its full allowance.
    assert view.review_rounds(twi, "mgr:develop") == 0
    assert view.review_rounds(twi, "mgr:develop", Verdict.REJECT) == 0
    assert view.review_rounds(twi, "mgr:develop", conflicts=True) == limit + 1
    escalations = view.of_type(MsgType.ESCALATION)
    assert len(escalations) == 1 and escalations[0].payload["conflict_rounds"] == limit
    orders = view.of_type(MsgType.WORK_ORDER)
    assert len(orders) == 2 and "rejected" in orders[-1].payload["note"]  # the Leader restarts on the current branch
    assert await rt.git.rev(team_branch) == await rt.git.rev(dept_branch)


async def test_with_a_limit_of_zero_the_conflict_loop_is_not_bounded(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    rt.cfg.workflow.max_feedback_rounds = 0
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    wi = "W1/develop"
    await rt.git.create_branch(naming.dept_branch(run, wi), ctx.work_branch)

    async def can_merge(target, source):
        return MergeResult(merged=False, conflicts=["calc.py"])

    rt.git.can_merge = can_merge  # type: ignore[method-assign]
    rounds = 6  # twice the default limit
    for _ in range(rounds):
        await rt.handlers["div"].logic.on_submission(_submission(run, "mgr:develop", "div:engineering", wi), "div:engineering")
    view = RunView(await messenger.history(run))
    reviews = view.of_type(MsgType.REVIEW)
    assert len(reviews) == rounds and all(r.verdict == Verdict.FEEDBACK and "conflict" in r.payload for r in reviews)
    assert view.of_type(MsgType.ESCALATION) == []


async def test_the_division_conflict_loop_rejects_and_escalates_to_the_director(repo):
    rt, messenger, _, _ = build_runtime(repo, lambda *_: None)
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    wi = "W1/develop"
    dept_branch = naming.dept_branch(run, wi)
    await rt.git.create_branch(dept_branch, ctx.work_branch)

    async def can_merge(target, source):
        return MergeResult(merged=False, conflicts=["calc.py"])

    rt.git.can_merge = can_merge  # type: ignore[method-assign]
    for _ in range(rt.cfg.workflow.max_feedback_rounds + 1):
        await rt.handlers["div"].logic.on_submission(_submission(run, "mgr:develop", "div:engineering", wi), "div:engineering")
    view = RunView(await messenger.history(run))
    assert view.last(MsgType.REVIEW, work_item=wi).verdict == Verdict.REJECT
    assert [e.to for e in view.of_type(MsgType.ESCALATION)] == ["director"]


def test_unquoted_secret_values_are_kept_in_the_file_and_reported(tmp_path):
    """A hand-written ``SOME_API_KEY: 1234567890`` is an int to YAML: it is not exported (the text would be
    wrong) but it is the operator's data, so the next save keeps it and the page is told about it."""
    store = SecretStore(tmp_path / "s.yaml")
    store.path.write_text("SOME_API_KEY: 1234567890\nOPENAI_API_KEY: sk-openai-0123456789\nPATH: /evil\n")
    assert store.load() == {"OPENAI_API_KEY": "sk-openai-0123456789"}
    problems = store.problems()
    assert len(problems) == 1 and problems[0].startswith("SOME_API_KEY:") and "quoted" in problems[0]
    env: dict[str, str] = {}
    assert store.export(env) == ["OPENAI_API_KEY"]
    store.set("GITHUB_TOKEN", "ghp-0123456789ab", environ=env)
    on_disk = yaml.safe_load(store.path.read_text())
    assert on_disk == {"GITHUB_TOKEN": "ghp-0123456789ab", "OPENAI_API_KEY": "sk-openai-0123456789",
                       "SOME_API_KEY": 1234567890}  # kept verbatim; PATH (refused name) is gone
    store.set("SOME_API_KEY", "1234567890", environ=env)  # saving it from the page replaces the unquoted entry
    assert store.problems() == [] and yaml.safe_load(store.path.read_text())["SOME_API_KEY"] == "1234567890"
    store.path.write_text("OTHER_API_KEY: 42\n")
    assert store.delete("OTHER_API_KEY", environ=env) is True and yaml.safe_load(store.path.read_text()) == {}


async def test_the_secrets_api_reports_unquoted_entries(repo, tmp_path, monkeypatch):
    from tests.unit.test_dashboard import _Server

    monkeypatch.setenv("ADW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # other tests export into os.environ
    async with _Server(repo) as s:
        s.server.secrets.path.parent.mkdir(parents=True, exist_ok=True)
        s.server.secrets.path.write_text("ANTHROPIC_API_KEY: 12345678901234\n")
        body = (await s.client.get("/api/secrets")).json()
        assert body["error"] is None and len(body["problems"]) == 1 and "ANTHROPIC_API_KEY" in body["problems"][0]
        row = next(r for r in body["secrets"] if r["name"] == "ANTHROPIC_API_KEY")
        assert row["set"] is False and row["source"] is None  # the unquoted value is not exported


async def test_removing_a_worktree_never_races_its_creation(repo):
    git = GitService(repo, repo.parent / "worktrees")
    branch = "adw/r1/d.w1/t/a.k1"
    await git.create_branch(branch, "main")
    for _ in range(5):
        await asyncio.gather(git.ensure_worktree(branch), git.remove_worktrees([branch]))
        tracked = await git.worktree_of(branch)
        path = git.worktree_path(branch)
        # Either the checkout survived (created after the removal) or both the entry and the directory are gone;
        # never a tracked entry whose directory was deleted, nor a directory git does not know about.
        assert (tracked is not None and path.exists()) or (tracked is None and not path.exists())
        wt = await git.ensure_worktree(branch)  # always recoverable
        assert (wt / ".git").exists()
        await git.remove_worktrees([branch])
        assert await git.worktree_of(branch) is None and not git.worktree_path(branch).exists()


class _ObservedGit(GitService):
    """Counts the `worktree list` calls that run while a `worktree add` is in flight."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.adding = False
        self.overlaps = 0

    async def run(self, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            self.adding = True
            try:
                await asyncio.sleep(0.05)  # widen the window in which git has written only part of the entry
                return await super().run(*args, **kwargs)
            finally:
                self.adding = False
        if args[:2] == ("worktree", "list") and self.adding:
            self.overlaps += 1
        return await super().run(*args, **kwargs)


async def test_a_listing_never_runs_while_a_worktree_is_being_added(repo):
    """git writes a new entry's files one after another (.git/worktrees/<id>/commondir, gitdir, HEAD); a
    `worktree list` that runs meanwhile fails with "failed to read .git/worktrees/<id>/commondir" (seen on CI,
    2026-10-11, in the cleanup's listing while a checkout was in progress). Listings wait for the add."""
    git = _ObservedGit(repo, repo.parent / "worktrees")
    branch = "adw/r1/d.w1/t/a.k1"
    await git.create_branch(branch, "main")
    for _ in range(5):
        await asyncio.gather(git.ensure_worktree(branch), git.remove_worktrees([branch]), git.worktrees(),
                             git.worktree_of(branch))
        await git.remove_worktrees([branch])
    assert git.overlaps == 0


class _SlowAddGit(GitService):
    """`worktree add` takes a while (a large tree); records when one is running and how many finished."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.adding = False
        self.adds_done = 0

    async def run(self, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            self.adding = True
            await asyncio.sleep(0.4)
            result = await super().run(*args, **kwargs)
            self.adds_done += 1
            return result
        return await super().run(*args, **kwargs)


async def test_a_checkout_in_progress_never_holds_up_other_branches_ref_operations(repo):
    """Two workers start at once: the second waits for the first checkout (listings and checkouts are serialized),
    but it must wait without the ref lock, so a branch creation or commit of a third branch goes through
    meanwhile instead of queueing behind every checkout (PR #9 review)."""
    git = _SlowAddGit(repo, repo.parent / "worktrees")
    a, b, c = "adw/r1/d.w1/t/a.k1", "adw/r1/d.w1/t/b.k1", "adw/r1/d.w1/t/c.k1"
    dept = "adw/r1/d.w1/_dept"  # an integration branch: never has a worktree, reset before every dispatch
    await git.create_branch(a, "main")
    await git.create_branch(b, "main")
    await git.create_branch(dept, "main")
    adds_done_when_the_ref_operations_finished: int | None = None

    async def ref_operations():
        nonlocal adds_done_when_the_ref_operations_finished
        while not git.adding:  # the first checkout is running and the second is waiting for it
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        await git.create_branch(c, "main")  # the ref lock only
        await git.reset_branch(dept, "main")  # the ref lock only: no worktree to reset
        adds_done_when_the_ref_operations_finished = git.adds_done

    await asyncio.gather(git.ensure_worktree(a), git.ensure_worktree(b), ref_operations())
    assert adds_done_when_the_ref_operations_finished == 0  # finished while the first checkout was still running
    await git.remove_worktrees([a, b])


async def test_the_dashboards_listing_never_waits_for_a_checkout_and_retries_the_write_window(repo):
    """`worktrees_snapshot()` (the dashboard's branch table, polled every few seconds) lists without the worktree
    lock, so it answers while checkouts run; the only failure a lock-free listing can meet, the few milliseconds
    in which git has written part of a new entry, is retried, while any other git error is raised at once."""
    git = _SlowAddGit(repo, repo.parent / "worktrees")
    a = "adw/r1/d.w1/t/a.k1"
    await git.create_branch(a, "main")
    adds_done_when_listed: int | None = None

    async def dashboard_poll():
        nonlocal adds_done_when_listed
        while not git.adding:
            await asyncio.sleep(0.01)
        await git.worktrees_snapshot()
        adds_done_when_listed = git.adds_done

    await asyncio.gather(git.ensure_worktree(a), dashboard_poll())
    assert adds_done_when_listed == 0  # answered while the checkout was still running
    assert a in await git.worktrees_snapshot()
    await git.remove_worktrees([a])

    calls = 0
    real = git._list_worktrees

    async def half_written_entry_twice():
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise GitError("git worktree list --porcelain failed (128): fatal: failed to read "
                           ".git/worktrees/adw__r1__d.w1__t__a.k1/commondir: Success")
        return await real()

    git._list_worktrees = half_written_entry_twice  # type: ignore[method-assign]
    listed = await git.worktrees_snapshot()  # retried through the write window
    assert calls == 3 and a not in listed and "main" in listed  # the main checkout is a worktree too

    async def something_else():
        raise GitError("git worktree list --porcelain failed (128): fatal: not a git repository")

    git._list_worktrees = something_else  # type: ignore[method-assign]
    with pytest.raises(GitError, match="not a git repository"):
        await git.worktrees_snapshot()


async def test_the_review_turn_spend_reaches_the_ledger_on_the_merge_race_path(repo):
    """The merge-race conflict FEEDBACK (and the REJECT once the conflict rounds are spent) carries the usage
    of the Manager's review turn: the ledger is the only cost record the budget check reads."""
    approve = [("submit", {"verdict": "APPROVE", "comments": "ok"})]
    rt, messenger, provider, _ = build_runtime(repo, lambda req, step: approve)
    run = await rt.start_run("main", "x")
    ctx = await rt.context(run)
    wi, twi = "W1/develop", "W1/develop/core"
    dept_branch, team_branch = naming.dept_branch(run, wi), naming.team_branch(run, twi)
    await rt.git.create_branch(dept_branch, ctx.work_branch)
    await rt.git.create_branch(team_branch, dept_branch)

    async def can_merge(target, source):
        return MergeResult(merged=True)

    async def merge(target, source, message):  # another team merged first, every time
        return MergeResult(merged=False, conflicts=["calc.py"])

    rt.git.can_merge, rt.git.merge = can_merge, merge  # type: ignore[method-assign]
    turns = rt.cfg.workflow.max_feedback_rounds + 1
    for _ in range(turns):
        await rt.handlers["mgr"].on_team_submission(_submission(run, "ldr:develop/core", "mgr:develop", twi))
    view = RunView(await messenger.history(run))
    reviews = [e for e in view.of_type(MsgType.REVIEW) if e.sender == "mgr:develop"]
    assert len(reviews) == turns and [e.verdict for e in reviews][-1] == Verdict.REJECT
    # One review turn was taken, and its spend is on the conflict FEEDBACK it led to. The resubmissions after
    # it were already approved: they are merged (or bounced again) without another review turn, so that the
    # next team's merge does not land in the minutes such a turn takes.
    assert reviews[0].usage is not None and reviews[0].usage.usd > 0
    assert all(e.usage is None for e in reviews[1:]) and len(provider.calls) == 1
    assert all(e.payload.get("approved_comments") == "ok" for e in reviews)
    assert view.total_usage().usd == reviews[0].usage.usd  # every review turn that ran is accounted


def test_kept_secret_entries_keep_the_text_the_operator_typed(tmp_path):
    """``0123`` is 83 to YAML and ``12:34`` is 754: writing the interpreted value back would turn the file's
    text into a different key, which the operator would then "fix" by quoting. The source text is kept."""
    store = SecretStore(tmp_path / "s.yaml")
    store.path.write_text("OCTAL_API_KEY: 0123\nCLOCK_TOKEN: 12:34\nLIST_KEY: [a, b]\n")
    assert store.load() == {} and len(store.problems()) == 3
    store.set("GITHUB_TOKEN", "ghp-0123456789ab", environ={})
    text = store.path.read_text()
    assert "OCTAL_API_KEY: 0123\n" in text and "CLOCK_TOKEN: 12:34\n" in text and "GITHUB_TOKEN: ghp-0123456789ab" in text
    assert yaml.safe_load(text)["LIST_KEY"] == ["a", "b"]  # a non-scalar is kept as YAML read it
    assert len(store.problems()) == 3  # still reported, nothing silently "fixed"
    store.path.write_text("OCTAL_API_KEY: '0123'\n")  # the operator quotes it: now a proper string value
    assert store.load() == {"OCTAL_API_KEY": "0123"} and store.problems() == []
