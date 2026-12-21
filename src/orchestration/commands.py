"""The operator's commands, as the transports and the dashboard issue them.

``UserCommands`` serves what ``CommandSink`` asks of the runtime: it validates a command, posts the message that
carries it into the run (DIRECTIVE, ANSWER, CANCEL) or asks the runtime for the re-dispatch, and words the reply
the operator reads.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from src.domain.address import DIRECTOR, USER
from src.domain.envelope import SUMMARY_CHARS, MsgType
from src.domain.work import BUDGET_QUESTION
from src.gitops.service import GitError
from src.orchestration.context import new_run_id, resume_wait_reason
from src.orchestration.status import render_status

if TYPE_CHECKING:
    from src.orchestration.runtime import Runtime


class UserCommands:
    """The commands an operator gives one runtime."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def start_run(self, base_branch: str, instruction: str, requested_by: str = USER) -> str:
        run = new_run_id()
        try:
            await self.rt.git.rev(base_branch)  # fail fast on unknown branches
        except GitError as exc:
            raise GitError(await self._explain_unknown_base(base_branch), exc.said) from exc
        # base_branch stays the revision as given: `build_context` creates the run branch from it (`git branch`
        # resolves `origin/feature` but not a bare `feature` without a local branch). pr_base is the branch
        # name the PR API wants, resolved here so an impossible PR base fails before the DIRECTIVE is posted.
        pr_base = await self.rt.delivery.pr_base(base_branch)
        # The remote is recorded in the ledger: a Worker command can rewrite the shared .git/config, and the
        # final push (with the host's git credentials) must not follow it to another server (deliver).
        remote_url = await self.rt.git.remote_url(self.rt.cfg.git.remote)
        await self.rt.send(run, MsgType.DIRECTIVE, USER, DIRECTOR, summary=instruction[:SUMMARY_CHARS],
                           payload={"instruction": instruction, "base_branch": base_branch, "pr_base": pr_base,
                                    "requested_by": requested_by, "remote_url": remote_url})
        return run

    async def _explain_unknown_base(self, base_branch: str) -> str:
        """Why ``base_branch`` names no commit: the repository has no commit at all, or its branches have other
        names (the one checked out is named, so the operator can enter it)."""
        code, _, _ = await self.rt.git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
        if code != 0:
            return ("저장소에 커밋이 하나도 없어 run을 시작할 수 없습니다. 프로젝트 폴더에서 첫 커밋을 만든 뒤 다시 "
                    "시작하세요(git add -A 다음에 git commit -m \"첫 커밋\").")
        _, current, _ = await self.rt.git.run("branch", "--show-current", check=False)
        current = current.strip()  # empty on a detached HEAD
        hint = f" 지금 사용 중인 브랜치는 {current}입니다." if current else ""
        return (f"기준 브랜치를 찾을 수 없습니다({base_branch}). 저장소에 이 이름의 브랜치가 없습니다.{hint} "
                "'기준 브랜치' 칸에 저장소에 있는 브랜치 이름을 입력하세요.")

    async def answer(self, run: str | None, text: str, budget_usd: float | None = None) -> str:
        if budget_usd is not None and not (math.isfinite(budget_usd) and budget_usd > 0):
            raise ValueError("추가 예산은 0보다 큰 금액이어야 합니다.")
        runs = [run] if run else await self.rt.messenger.list_runs()  # the Discord messenger lists run threads only
        for i, candidate in enumerate(reversed(runs)):
            # Only the named or newest run is fetched from the server; older runs are checked in the
            # cache, since loading a run's history scans the whole guild.
            view = await (self.rt.loaded_view(candidate) if i == 0 else self.rt.view(candidate))
            open_q = view.open_questions()
            if open_q:
                q = open_q[-1]
                payload: dict[str, Any] = {"text": text}
                if budget_usd:
                    payload["approve_budget_usd"] = budget_usd
                await self.rt.send(candidate, MsgType.ANSWER, USER, DIRECTOR, reply_to=q.id,
                                   summary=text[:SUMMARY_CHARS], payload=payload)
                if budget_usd and q.payload.get("kind") == BUDGET_QUESTION:
                    # Older ledgers hold duplicate budget questions (asked by two mailboxes at once): one
                    # approval answers them all, or the run stays "paused on budget" behind the other.
                    for other in view.open_questions(kind=BUDGET_QUESTION):
                        if other.id != q.id:
                            await self.rt.send(candidate, MsgType.ANSWER, USER, DIRECTOR, reply_to=other.id,
                                               summary=f"covered by the budget approval of question {q.id}",
                                               payload={"text": f"covered by the approval of question {q.id}"})
                return f"answer recorded for run `{candidate}`"
        return "no open question" if run else ("no open question in the latest run "
                                              f"({runs[-1] if runs else 'none'}); pass run:<id> for another run")

    async def cancel(self, run: str) -> str:
        await self.rt.loaded_view(run)
        await self.rt.send(run, MsgType.CANCEL, USER, DIRECTOR, summary="cancelled by user")
        return f"run `{run}` cancelled"

    async def status(self, run: str | None) -> str:
        runs = [run] if run else (await self.rt.messenger.list_runs())[-1:]
        if not runs:
            return "no runs"
        return render_status(await self.rt.loaded_view(runs[0]))

    async def resume_command(self, run: str, *, lift_limit: bool = False) -> str:
        count = await self.rt.resume(run, lift_limit=lift_limit)
        reason = resume_wait_reason(await self.rt.view(run), count)
        return f"re-dispatched {count} pending messages of run `{run}`" + (f" ({reason})" if reason else "")

    async def redeliver_command(self, run: str, message_id: str | None = None) -> str:
        count = await self.rt.redeliver(run, message_id)
        if not count:
            return (f"message `{message_id}` of run `{run}` is not an undeliverable message" if message_id
                    else f"run `{run}` has no undeliverable messages")
        return f"redelivered {count} message(s) of run `{run}`"
