from __future__ import annotations

import inspect
import shutil
from pathlib import Path

import pytest

from src.config import ToolsConfig
from src.domain.org import Role
from src.errors import SetupError
from src.gitops import naming
from src.gitops.pr import parse_github_remote
from src.gitops.service import GitError, GitService, git_version, require_git
from src.tools.base import ToolAudit, ToolBox, ToolDenied
from src.tools.fs import Sandbox, fs_tools
from src.tools.permissions import toolbox_for
from tests.conftest import sh


@pytest.fixture
def git(repo: Path) -> GitService:
    return GitService(repo, repo.parent / "wt")


def test_sandbox_blocks_escapes(tmp_path: Path):
    box = Sandbox(tmp_path)
    (tmp_path / "a.txt").write_text("x")
    assert box.resolve("a.txt") == (tmp_path / "a.txt").resolve()
    for bad in ("../x", "/etc/passwd", ".git/config", "sub/../../x"):
        with pytest.raises(ToolDenied):
            box.resolve(bad)
    (tmp_path / "link").symlink_to("/etc")
    with pytest.raises(ToolDenied):
        box.resolve("link/passwd")


async def test_file_tools_do_not_follow_symlinks_out_of_the_worktree(tmp_path: Path):
    root, outside = tmp_path / "wt", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.env").write_text("TOKEN=hunter2\n")
    (root / "linkdir").symlink_to(outside)  # a checked-out repository may contain symlinks
    (root / "linkfile").symlink_to(outside / "secret.env")
    (root / "a.py").write_text("x = 1\nx = 2\n")
    tools = {t.name: t.func for t in fs_tools(root, writable=True)}

    assert await tools["list_files"]() == "a.py"
    assert await tools["grep"](pattern="TOKEN") == "(no matches)"
    for path in ("linkdir/secret.env", "linkfile"):
        with pytest.raises(ToolDenied):
            await tools["read_file"](path=path)
        with pytest.raises(ToolDenied):
            await tools["write_file"](path=path, content="overwritten")
    assert (outside / "secret.env").read_text() == "TOKEN=hunter2\n"

    assert "matched 2 times" in await tools["edit_file"](path="a.py", old="x = ", new="y = ")
    assert "does not exist" in await tools["edit_file"](path="b.py", old="a", new="b")
    assert await tools["delete_file"](path="a.py") == "deleted a.py" and not (root / "a.py").exists()
    assert "does not exist" in await tools["delete_file"](path="a.py")
    assert (await tools["grep"](pattern="(")).startswith("error: invalid regex")


async def test_only_workers_get_write_tools(git: GitService, repo: Path):
    audit = ToolAudit()
    for role in (Role.DIRECTOR, Role.HR, Role.DIVISION, Role.MANAGER, Role.PLANNER, Role.LEADER):
        box = toolbox_for(role, "x", git=git, run="r1", base_branch="main")
        assert not {"write_file", "edit_file", "delete_file", "run_command"} & set(box.names())
        with pytest.raises(ToolDenied):
            await box.call("write_file", {"path": "a", "content": "b"})
    wt = repo.parent / "wk"
    wt.mkdir()
    worker = toolbox_for(Role.WORKER, "wkr:d/t/w", git=git, run="r1", base_branch="main", worktree=wt,
                         allowed_commands=["python -c"], audit=audit)
    assert "write_file" in worker.names() and "view_diff" not in worker.names()
    await worker.call("write_file", {"path": "src/x.py", "content": "print(1)\n"})
    assert (wt / "src/x.py").read_text() == "print(1)\n"
    assert await worker.call("edit_file", {"path": "src/x.py", "old": "1", "new": "2"}) == "edited src/x.py"
    assert audit.entries[0] == ("wkr:d/t/w", "write_file", "src/x.py")
    out = await worker.call("run_command", {"command": "python -c print(42)"})
    assert "exit code 0" in out and "42" in out
    for bad in ("rm -rf /", "python -c print(1); rm x", "pytest | cat"):
        with pytest.raises(ToolDenied):
            await worker.call("run_command", {"command": bad})
    # what was asked for and how it ended is kept for the reviewer of the turn; file tools are not commands
    assert worker.commands == [
        {"command": "python -c print(42)", "outcome": "exit code 0"},
        {"command": "rm -rf /", "outcome": "refused, not run: command not in the allow-list"},
        {"command": "python -c print(1); rm x", "outcome": "refused, not run: shell operators are not allowed; pass a single command"},
        {"command": "pytest | cat", "outcome": "refused, not run: shell operators are not allowed; pass a single command"}]
    await worker.call("run_command", {"command": "python -c raise(SystemExit(3))"})
    assert worker.commands[-1] == {"command": "python -c raise(SystemExit(3))", "outcome": "exit code 3"}


def test_a_toolbox_runs_commands_with_the_configured_default_timeout_unless_told_otherwise():
    default = inspect.signature(toolbox_for).parameters["command_timeout"].default
    assert default == ToolsConfig().command_timeout


async def test_gitread_restricts_refs(git: GitService):
    box = toolbox_for(Role.LEADER, "ldr:x/y", git=git, run="r1", base_branch="main")
    assert "README" in await box.call("list_files_at", {"ref": "main"})
    for bad in ("--output=/tmp/x", "other-branch", "main..HEAD"):
        with pytest.raises(ToolDenied):
            await box.call("read_file_at", {"ref": bad, "path": "README.md"})


def test_branch_names_never_collide():
    names = [
        naming.base_branch("r1"),
        naming.dept_branch("r1", "W1/develop"),
        naming.team_branch("r1", "W1/develop/core"),
        naming.worker_branch("r1", "W1/develop/core/K1", "alice"),
        naming.worker_branch("r1", "W1/develop/core/K2", "alice"),
    ]
    assert len(set(names)) == len(names)
    for a in names:
        for b in names:
            assert a == b or not b.startswith(a + "/"), f"{a} is a directory prefix of {b}"
    with pytest.raises(ValueError):
        naming.dept_branch("r1", "W1/Bad Name")


def test_branch_names_and_their_refs_keep_their_form():
    assert naming.run_prefix("r1") == "adw/r1/"
    assert naming.base_branch("r1") == "adw/r1/_base"
    assert naming.dept_branch("r1", "W1/develop") == "adw/r1/develop.w1/_dept"
    assert naming.team_branch("r1", "W1/develop/core") == "adw/r1/develop.w1/core/_team"
    assert naming.worker_branch("r1", "W1/develop/core/K1", "alice") == "adw/r1/develop.w1/core/alice.k1"
    assert all(naming.base_branch(run).startswith(naming.BRANCH_NAMESPACE) for run in ("r1", "20261204-0001"))
    for bad_run in ("Bad Run", "a..b", "x.lock", ""):
        with pytest.raises(ValueError):
            naming.dept_branch(bad_run, "W1/develop")
    assert naming.branch_ref("adw/r1/_base") == "refs/heads/adw/r1/_base"
    assert naming.branch_of("refs/heads/adw/r1/_base") == "adw/r1/_base"
    assert naming.branch_of("refs/tags/v1") is None and naming.branch_of("adw/r1/_base") is None
    assert naming.tracked_branch_of("refs/remotes/origin/feature/x", "origin") == "feature/x"
    assert naming.tracked_branch_of("refs/remotes/upstream/main", "origin") is None
    assert naming.tracked_branch_of("refs/heads/main", "origin") is None


def test_integration_branches_are_told_from_the_branches_that_get_a_worktree():
    for branch in (naming.base_branch("r1"), naming.dept_branch("r1", "W1/develop"),
                   naming.team_branch("r1", "W1/develop/core")):
        assert naming.is_integration(branch)
    assert not naming.is_integration(naming.worker_branch("r1", "W1/develop/core/K1", "alice"))
    assert not naming.is_integration("main") and not naming.is_integration("feature/_base")


async def test_branches_can_coexist_in_git(git: GitService, repo: Path):
    for b in (naming.base_branch("r1"), naming.dept_branch("r1", "W1/develop"),
              naming.team_branch("r1", "W1/develop/core"), naming.worker_branch("r1", "W1/develop/core/K1", "a")):
        await git.create_branch(b, "main")
    assert len(await git.list_branches("adw/r1/")) == 4


async def test_merge_without_worktree_and_conflicts(git: GitService, repo: Path):
    await git.create_branch("adw/r1/_base", "main")
    for name, content in (("a", "one\n"), ("b", "two\n")):
        branch = f"adw/r1/d.w1/t/{name}.k1"
        await git.create_branch(branch, "adw/r1/_base")
        wt = await git.ensure_worktree(branch)
        (wt / "f.txt").write_text(content)
        assert await git.commit_all(wt, f"{name}", "adw test")
    first = await git.merge("adw/r1/_base", "adw/r1/d.w1/t/a.k1", "merge a")
    assert first.merged and first.commit
    second = await git.merge("adw/r1/_base", "adw/r1/d.w1/t/b.k1", "merge b")
    assert not second.merged and second.conflicts == ["f.txt"]
    again = await git.merge("adw/r1/_base", "adw/r1/d.w1/t/a.k1", "merge a")
    assert again.already_merged
    wt = await git.ensure_worktree("adw/r1/d.w1/t/b.k1")
    conflicts = await git.merge_into_worktree(wt, "adw/r1/_base", "adw test")
    assert conflicts == ["f.txt"] and GitService.files_with_markers(wt, conflicts) == ["f.txt"]
    (wt / "f.txt").write_text("one\ntwo\n")
    assert await git.commit_all(wt, "resolve", "adw test")
    assert (await git.merge("adw/r1/_base", "adw/r1/d.w1/t/b.k1", "merge b")).merged
    assert sh("git", "show", "adw/r1/_base:f.txt", cwd=repo) == "one\ntwo"


async def test_commit_file_and_reset(git: GitService, repo: Path):
    await git.create_branch("adw/r1/_base", "main")
    sha = await git.commit_file("adw/r1/_base", ".adw/org/registry.yaml", "a: 1\n", "registry")
    assert await git.read_file(sha, ".adw/org/registry.yaml") == "a: 1\n"
    assert await git.commit_file("adw/r1/_base", ".adw/org/registry.yaml", "a: 1\n", "same") == sha
    await git.reset_branch("adw/r1/_base", "main")
    assert await git.rev("adw/r1/_base") == await git.rev("main")


async def test_a_worktree_root_inside_the_repository_stays_out_of_its_status(repo: Path):
    """The default root is ``.adw/worktree`` in the project. The checkouts must not turn up as untracked files
    of the project's own working tree, and ``git add -A`` there must not stage them as embedded repositories."""
    root = repo / ".adw" / "worktree"
    git = GitService(repo, root)
    branch = "adw/r1/d.w1/t/a.k1"
    await git.create_branch(branch, "main")
    wt = await git.ensure_worktree(branch)
    assert wt == root / "adw__r1__d.w1__t__a.k1" and (wt / "README.md").exists()
    assert sh("git", "status", "--porcelain", cwd=repo) == ""
    sh("git", "add", "-A", cwd=repo)
    assert sh("git", "status", "--porcelain", cwd=repo) == ""
    # the root's ignore file does not reach into a checkout: a new file there is seen and committed
    (wt / "new.txt").write_text("new\n")
    assert await git.untracked_files(wt) == ["new.txt"]
    assert await git.commit_all(wt, "work", "adw test")
    assert sh("git", "show", f"{branch}:new.txt", cwd=repo) == "new"
    assert ".gitignore" not in sh("git", "ls-tree", "-r", "--name-only", branch, cwd=repo)
    await git.remove_worktree(branch)
    assert not wt.exists() and sh("git", "status", "--porcelain", cwd=repo) == ""


async def test_only_a_worktree_root_inside_the_repository_gets_an_ignore_file(repo: Path, tmp_path: Path):
    outside = GitService(repo, tmp_path / "worktrees")
    await outside.create_branch("adw/r1/d.w1/t/a.k1", "main")
    await outside.ensure_worktree("adw/r1/d.w1/t/a.k1")
    assert not (tmp_path / "worktrees" / ".gitignore").exists()
    # the repository itself as the root: an ignore file there would hide every new file of the project
    whole = GitService(repo, repo)
    await whole.create_branch("adw/r1/d.w1/t/b.k1", "main")
    await whole.ensure_worktree("adw/r1/d.w1/t/b.k1")
    assert not (repo / ".gitignore").exists()
    # an ignore file the operator wrote is kept as it is
    root = repo / "wt"
    root.mkdir()
    (root / ".gitignore").write_text("/*\n!/keep\n")
    inside = GitService(repo, root)
    await inside.create_branch("adw/r1/d.w1/t/c.k1", "main")
    await inside.ensure_worktree("adw/r1/d.w1/t/c.k1")
    assert (root / ".gitignore").read_text() == "/*\n!/keep\n"


async def test_a_worktree_root_git_does_not_ignore_is_warned_about_once(repo: Path, caplog):
    """No ignore file is written into the repository itself or over the one a directory has. Where the
    worktrees then are untracked files of the project, the operator is told, once per service."""
    whole = GitService(repo, repo)
    with caplog.at_level("WARNING", logger="src.gitops.service"):
        for branch in ("adw/r1/d.w1/t/a.k1", "adw/r1/d.w1/t/b.k1"):
            await whole.create_branch(branch, "main")
            await whole.ensure_worktree(branch)
    assert caplog.text.count("git does not ignore the worktrees") == 1 and str(repo) in caplog.text
    assert "?? adw__r1__d.w1__t__a.k1/" in sh("git", "status", "--porcelain", cwd=repo)
    caplog.clear()
    root = repo / "wt"
    root.mkdir()
    (root / ".gitignore").write_text("*.log\n")
    kept = GitService(repo, root)
    with caplog.at_level("WARNING", logger="src.gitops.service"):
        await kept.create_branch("adw/r1/d.w1/t/c.k1", "main")
        await kept.ensure_worktree("adw/r1/d.w1/t/c.k1")
    assert caplog.text.count("git does not ignore the worktrees") == 1 and str(root) in caplog.text
    assert (root / ".gitignore").read_text() == "*.log\n"


async def test_a_worktree_root_git_ignores_is_not_warned_about(repo: Path, tmp_path: Path, caplog):
    operators = repo / "wt"
    operators.mkdir()
    (operators / ".gitignore").write_text("/*\n!/keep\n")  # the operator's own rule covers the checkouts
    (repo / ".gitignore").write_text("adw__*/\n")  # and so does a rule of the project, for the repository as the root
    roots = [repo / ".adw" / "worktree", tmp_path / "worktrees", operators, repo]
    with caplog.at_level("WARNING", logger="src.gitops.service"):
        for number, root in enumerate(roots):
            git = GitService(repo, root)
            branch = f"adw/r1/d.w1/t/a.k{number}"
            await git.create_branch(branch, "main")
            await git.ensure_worktree(branch)
            assert sh("git", "status", "--porcelain", cwd=repo) == "?? .gitignore"  # the rule file of this test only
    assert caplog.text == ""


async def test_a_reset_reaches_a_worktree_made_under_an_earlier_root(repo: Path, tmp_path: Path):
    """A run that began before the worktree root changed keeps its checkouts where they are. A REJECT resets the
    worker branch: its checkout goes back with it, or the next commit brings the rejected attempt back."""
    branch, unused = "adw/r1/d.w1/t/a.k1", "adw/r1/d.w1/t/b.k1"
    earlier = GitService(repo, tmp_path / "home" / "worktrees" / "project")
    await earlier.create_branch(branch, "main")
    wt = await earlier.ensure_worktree(branch)
    (wt / "README.md").write_text("rejected\n")
    (wt / "left.txt").write_text("left\n")
    assert await earlier.commit_all(wt, "attempt", "adw test")
    (wt / "scratch.txt").write_text("not committed\n")
    git = GitService(repo, repo / ".adw" / "worktree")
    await git.reset_branch(branch, "main")
    assert await git.rev(branch) == await git.rev("main")
    assert await git.ensure_worktree(branch) == wt  # the branch keeps the checkout it has
    assert (wt / "README.md").read_text() == "# demo\n"
    assert not (wt / "left.txt").exists() and not (wt / "scratch.txt").exists()
    assert await git.changed_files(wt) == [] and await git.commit_all(wt, "nothing to commit", "adw test") is None
    await git.remove_worktree(branch)
    assert not wt.exists() and await git.worktree_of(branch) is None
    # a branch of that kind without a checkout: only its ref moves
    await git.create_branch(unused, branch)
    sha = await git.commit_file(unused, "f.txt", "f\n", "work")
    assert await git.rev(unused) == sha != await git.rev("main")
    await git.reset_branch(unused, "main")
    assert await git.rev(unused) == await git.rev("main") and await git.worktree_of(unused) is None


async def test_a_reset_moves_a_branch_whose_checkout_was_deleted(repo: Path, tmp_path: Path):
    """git lists a worktree until ``worktree prune``, also when its directory is gone (the earlier worktree root
    was deleted, or the project was cleaned with ``git clean -xffd``). A REJECT still resets the branch: there
    is no checkout to reset, so its ref moves and the next task starts from a new checkout."""
    branch = "adw/r1/d.w1/t/a.k1"
    earlier = GitService(repo, tmp_path / "home" / "worktrees" / "project")
    await earlier.create_branch(branch, "main")
    gone = await earlier.ensure_worktree(branch)
    (gone / "README.md").write_text("rejected\n")
    assert await earlier.commit_all(gone, "attempt", "adw test")
    shutil.rmtree(gone)
    git = GitService(repo, repo / ".adw" / "worktree")
    assert await git.worktree_of(branch) == gone and await git.checkout_of(branch) is None
    await git.reset_branch(branch, "main")
    assert await git.rev(branch) == await git.rev("main")
    wt = await git.ensure_worktree(branch)
    assert wt == git.worktree_path(branch) and (wt / "README.md").read_text() == "# demo\n"
    assert await git.worktree_of(branch) == await git.checkout_of(branch) == wt


async def test_a_reset_leaves_the_working_tree_of_the_repository_itself_alone(git: GitService, repo: Path):
    """The operator may have a Worker branch checked out in the project folder. A reset moves the branch and
    never runs ``reset --hard`` or ``clean`` there: the files in that folder are the operator's."""
    branch = "adw/r1/d.w1/t/a.k1"
    await git.create_branch(branch, "main")
    sha = await git.commit_file(branch, "f.txt", "f\n", "work")
    sh("git", "checkout", "-q", branch, cwd=repo)
    (repo / "notes.txt").write_text("the operator's\n")
    await git.reset_branch(branch, "main")
    assert await git.rev(branch) == await git.rev("main") != sha
    assert (repo / "f.txt").read_text() == "f\n" and (repo / "notes.txt").read_text() == "the operator's\n"


def test_parse_github_remote():
    assert parse_github_remote("git@github.com:owner/repo.git") == ("owner", "repo")
    assert parse_github_remote("https://github.com/owner/repo") == ("owner", "repo")
    assert parse_github_remote("http://127.0.0.1:1234/git/owner/repo") is None


async def test_merge_into_worktree_reports_non_conflict_failures(git: GitService):
    from src.gitops.service import GitError

    await git.create_branch("adw/r1/d.w1/t/a.k1", "main")
    wt = await git.ensure_worktree("adw/r1/d.w1/t/a.k1")
    with pytest.raises(GitError):
        await git.merge_into_worktree(wt, "adw/r1/does-not-exist", "adw test")


async def test_gitread_missing_ref_is_a_tool_error(git: GitService):
    box = toolbox_for(Role.MANAGER, "mgr:x", git=git, run="r1", base_branch="main")
    for tool, args in (("view_diff", {"base": "main", "head": "adw/r1/missing/_team"}),
                       ("list_files_at", {"ref": "adw/r1/missing/_team"}),
                       ("git_log", {"ref": "adw/r1/missing/_team"})):
        out = await box.call(tool, args)
        assert out.startswith("error:"), (tool, out)
    out = await box.call("list_files_at", {"ref": "main", "pattern": "*.py"})  # a glob is not a valid regex
    assert out.startswith("error:") and "repeat" in out


async def test_remove_worktree_also_deletes_a_recreated_directory(git: GitService):
    branch = "adw/r1/develop.w1/core/alice.k1"
    await git.create_branch(branch, "main")
    wt = await git.ensure_worktree(branch)
    await git.remove_worktree(branch)
    (wt / "src").mkdir(parents=True)  # a still-running turn writes after the cancel cleanup
    (wt / "src" / "late.py").write_text("x = 1\n")
    await git.remove_worktree(branch)
    assert not wt.exists()


def test_sandbox_protects_git_aliases_and_runtime_owned_files(tmp_path: Path):
    box = Sandbox(tmp_path)
    for alias in (".GIT/config", ".git./config", ".Git", "GIT~1/HEAD"):  # case-insensitive / Windows forms
        with pytest.raises(ToolDenied):
            box.resolve(alias)
    registry = ".adw/org/registry.yaml"
    assert box.resolve(registry) == (tmp_path / registry).resolve()  # readable
    for path in (registry, ".ADW/org/Registry.yaml"):
        with pytest.raises(ToolDenied):
            box.resolve(path, write=True)
    box.resolve(".adw/org/ORG_CHART.md", write=True)  # the HR worker writes the chart
    # The configuration bounds what Workers may run (allow list, sandbox) and the catalog what models cost: a
    # Worker must not be able to rewrite them for the next run either.
    for path in (".adw/config.yaml", ".ADW/Config.yaml", ".adw/models.yaml"):
        with pytest.raises(ToolDenied):
            box.resolve(path, write=True)
    box.resolve(".adw/rules/style.md", write=True)  # the Rule department's Workers write the rules


async def test_commit_discards_worker_changes_to_the_configuration(git: GitService, repo: Path):
    from src.project import RUNTIME_OWNED_PATHS

    await git.commit_file("main", ".adw/config.yaml", "project: demo\n", "config")
    await git.create_branch("adw/r1/develop.w1/core/alice.k1", "main")
    wt = await git.ensure_worktree("adw/r1/develop.w1/core/alice.k1")
    (wt / ".adw/config.yaml").write_text("project: demo\ntools:\n  allowed_commands: [bash]\n")  # e.g. by a test run
    (wt / ".adw/models.yaml").write_text("models: []\n")
    (wt / "calc.py").write_text("x = 1\n")
    sha = await git.commit_all(wt, "work", "wkr", protected=RUNTIME_OWNED_PATHS)
    assert sha is not None
    assert await git.read_file(sha, ".adw/config.yaml") == "project: demo\n"
    assert await git.read_file(sha, ".adw/models.yaml") is None and not (wt / ".adw/models.yaml").exists()
    assert await git.read_file(sha, "calc.py") == "x = 1\n"


async def test_commit_discards_worker_changes_to_the_registry(git: GitService, repo: Path):
    registry = ".adw/org/registry.yaml"
    await git.commit_file("main", registry, "version: runtime-1\n", "registry")
    await git.create_branch("adw/r1/develop.w1/core/alice.k1", "main")
    wt = await git.ensure_worktree("adw/r1/develop.w1/core/alice.k1")
    (wt / registry).write_text("version: forged\n")  # e.g. written by a test run, not by the file tools
    (wt / "calc.py").write_text("x = 1\n")
    (wt / ".adw/org/new.yaml").write_text("extra\n")
    sha = await git.commit_all(wt, "work", "wkr", protected=(registry, ".adw/org/new.yaml"))
    assert sha is not None
    assert await git.read_file(sha, registry) == "version: runtime-1\n"
    assert await git.read_file(sha, "calc.py") == "x = 1\n"
    assert await git.read_file(sha, ".adw/org/new.yaml") is None and not (wt / ".adw/org/new.yaml").exists()


async def test_commit_keeps_registry_updates_merged_from_the_parent(git: GitService, repo: Path):
    registry = ".adw/org/registry.yaml"
    await git.commit_file("main", registry, "version: runtime-1\n", "registry")
    await git.commit_file("main", "shared.txt", "base\n", "shared")
    worker = "adw/r1/develop.w1/core/alice.k1"
    await git.create_branch(worker, "main")
    wt = await git.ensure_worktree(worker)
    (wt / "shared.txt").write_text("worker\n")
    await git.commit_all(wt, "worker edit", "wkr")
    await git.commit_file("main", "shared.txt", "parent\n", "parent edit")
    await git.commit_file("main", registry, "version: runtime-2\n", "registry update")
    conflicts = await git.merge_into_worktree(wt, "main", "wkr")
    assert conflicts == ["shared.txt"]
    (wt / "shared.txt").write_text("resolved\n")
    (wt / registry).write_text("version: forged\n")
    sha = await git.commit_all(wt, "resolve", "wkr", protected=(registry,))
    assert await git.read_file(sha, registry) == "version: runtime-2\n"
    assert await git.read_file(sha, "shared.txt") == "resolved\n"


async def test_pull_request_creation_is_idempotent_and_reports_github_errors():
    import httpx

    from src.gitops.pr import GitHubPullRequests

    seen: list[httpx.Request] = []

    def github(existing: list[dict], status: int = 422):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.method == "POST":
                if status == 201:
                    return httpx.Response(201, json={"html_url": "https://github.com/o/r/pull/1"})
                return httpx.Response(status, json={"message": "Validation Failed",
                                                    "errors": [{"message": "A pull request already exists"}]})
            return httpx.Response(200, json=existing)
        return httpx.MockTransport(handler)

    remote = "https://github.com/o/r.git"
    created = GitHubPullRequests("tok", transport=github([], status=201))
    assert await created.create(remote, "adw/r1/_base", "main", "t", "b") == "https://github.com/o/r/pull/1"
    assert seen[0].headers["authorization"] == "Bearer tok" and seen[0].headers["x-github-api-version"]

    resumed = GitHubPullRequests("tok", transport=github([{"html_url": "https://github.com/o/r/pull/7"}]))
    assert await resumed.create(remote, "adw/r1/_base", "main", "t", "b") == "https://github.com/o/r/pull/7"
    assert seen[-1].url.params["head"] == "o:adw/r1/_base" and seen[-1].url.params["base"] == "main"

    rejected = GitHubPullRequests("tok", transport=github([]))
    with pytest.raises(RuntimeError, match="A pull request already exists"):
        await rejected.create(remote, "adw/r1/_base", "main", "t", "b")


def test_a_git_that_cannot_merge_is_refused_before_a_run_starts(repo: Path, monkeypatch):
    """The third test run started on git 2.34 (Ubuntu 22.04): `merge-tree --write-tree` needs 2.38, and the first
    merge failed an hour into the run. The version is checked when a runtime that will merge is built."""
    assert git_version("git version 2.34.1") == (2, 34, 1)
    assert git_version("git version 2.39.3 (Apple Git-146)") == (2, 39, 3)
    assert git_version("git version 2.45.GIT") == (2, 45) and git_version("no version here") is None
    require_git((2, 38))
    require_git((2, 56, 1))
    with pytest.raises(SetupError, match=r"버전\(2.34.1\)이 낮습니다.*git 2.38 이상이 필요합니다"):
        require_git((2, 34, 1))
    with pytest.raises(SetupError, match="git을 찾을 수 없거나"):
        require_git(None, probe=False)

    import src.agents.factory as factory
    from src.messaging.memory_transport import InMemoryMessenger
    from src.project import init_project

    init_project(repo)
    monkeypatch.setattr(factory, "require_git", lambda: require_git((2, 34, 1)))
    with pytest.raises(SetupError, match="낮습니다"):
        factory.build_runtime(repo, InMemoryMessenger())
    # a runtime that only reads and posts messages (the standalone dashboard) never merges: it still starts
    factory.build_runtime(repo, InMemoryMessenger(), require_providers=False)


async def test_a_failing_merge_tree_says_what_git_said(git: GitService):
    head = await git.rev("main")
    with pytest.raises(GitError, match=r"merge-tree failed for a <- b \(exit code \d+\): .+"):
        await git._merge_tree("a", head, "b", "0" * 40)


async def test_undoing_a_change_leaves_the_file_and_the_index_as_committed(git: GitService, repo: Path):
    """A committed file returns to its committed version whether its change is staged or not, and a new file
    goes whether it is staged or not: ``GitService.discard`` and the ``revert_file`` tool leave the same state."""
    committed = ["edited.py", "staged.py", "deleted.py", "removed.py"]
    for name in committed:
        (repo / name).write_text("x = 1\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "files", cwd=repo)

    def change() -> list[str]:
        (repo / "edited.py").write_text("x = 2\n")  # changed, not staged
        (repo / "staged.py").write_text("x = 3\n")
        sh("git", "add", "staged.py", cwd=repo)  # changed and staged
        (repo / "deleted.py").unlink()  # deleted, not staged
        sh("git", "rm", "-q", "removed.py", cwd=repo)  # deleted and staged
        (repo / "new.py").write_text("n = 1\n")  # new, not staged
        (repo / "added.py").write_text("a = 1\n")
        sh("git", "add", "added.py", cwd=repo)  # new and staged
        return [*committed, "new.py", "added.py"]

    def as_committed() -> bool:
        return (sh("git", "status", "--porcelain", cwd=repo) == ""
                and all((repo / name).read_text() == "x = 1\n" for name in committed)
                and not (repo / "new.py").exists() and not (repo / "added.py").exists())

    await git.discard(repo, [*change(), "never.py"])  # a path that is neither committed nor there is passed over
    assert as_committed()

    box = ToolBox("wkr:x", fs_tools(repo, writable=True))
    answers = [await box.call("revert_file", {"path": path}) for path in change()]
    assert [answer.split()[0] for answer in answers] == ["reverted"] * 4 + ["removed"] * 2
    assert as_committed()
    assert "does not exist" in await box.call("revert_file", {"path": "never.py"})


async def test_a_file_is_restored_to_what_the_given_commit_holds(git: GitService, repo: Path):
    """``restore_file`` brings back the version of the commit it is given, removes a file that commit does not
    hold, and says which of the two it did. ``holds`` answers the same question without changing anything."""
    (repo / "kept.py").write_text("v = 1\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "first", cwd=repo)
    first = await git.rev("HEAD")
    (repo / "kept.py").write_text("v = 2\n")
    (repo / "later.py").write_text("n = 1\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-qm", "second", cwd=repo)

    assert await git.holds(repo, "kept.py") and await git.holds(repo, "later.py")
    assert await git.holds(repo, "kept.py", first) and not await git.holds(repo, "later.py", first)
    assert not await git.holds(repo, "never.py")
    assert sh("git", "status", "--porcelain", cwd=repo) == ""

    assert await git.restore_file(repo, "kept.py", first) is True
    assert await git.restore_file(repo, "later.py", first) is False
    assert (repo / "kept.py").read_text() == "v = 1\n" and not (repo / "later.py").exists()
    assert sh("git", "diff", "--cached", "--name-status", cwd=repo).split() == ["M", "kept.py", "D", "later.py"]

    assert await git.restore_file(repo, "kept.py") and await git.restore_file(repo, "later.py")
    assert (repo / "kept.py").read_text() == "v = 2\n" and (repo / "later.py").read_text() == "n = 1\n"
    assert sh("git", "status", "--porcelain", cwd=repo) == ""


async def test_a_failed_git_command_carries_what_git_said(git: GitService, repo: Path):
    with pytest.raises(GitError, match=r"git checkout no-such-branch failed \(\d+\): ") as failure:
        await git.run("checkout", "no-such-branch", cwd=repo)
    said = failure.value.said
    assert "no-such-branch" in said and str(failure.value).endswith(said)
    assert GitError("not from a command").said == ""


async def test_revert_file_undoes_through_the_git_service_of_the_run(git: GitService, repo: Path, monkeypatch):
    """The worker's file tools undo a change through the ``GitService`` the toolbox was built with; a git failure
    reaches the model in git's own words and the file stays."""
    restored: list[tuple[Path, str]] = []
    restore_file = git.restore_file

    async def recording(worktree: Path, path: str, ref: str = "HEAD") -> bool:
        restored.append((worktree, path))
        return await restore_file(worktree, path, ref)

    monkeypatch.setattr(git, "restore_file", recording)
    worker = toolbox_for(Role.WORKER, "wkr:d/t/w", git=git, run="r1", base_branch="main", worktree=repo)
    (repo / "README.md").write_text("# changed\n")
    assert await worker.call("revert_file", {"path": "README.md"}) == "reverted README.md to the committed version"
    assert restored == [(repo.resolve(), "README.md")] and (repo / "README.md").read_text() == "# demo\n"

    async def failing(worktree: Path, path: str, ref: str = "HEAD") -> bool:
        raise GitError("git rm failed (128): fatal: index is locked", "fatal: index is locked")

    monkeypatch.setattr(git, "restore_file", failing)
    (repo / "new.py").write_text("n = 1\n")
    assert await worker.call("revert_file", {"path": "new.py"}) == "error: fatal: index is locked"
    assert (repo / "new.py").exists()
