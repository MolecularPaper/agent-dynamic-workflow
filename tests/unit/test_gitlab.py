from __future__ import annotations

import json

import httpx
import pytest

from adw.config import GitConfig
from adw.gitops.pr import GitLabMergeRequests, HostedPullRequests, parse_gitlab_remote, remote_host_and_path


def test_gitlab_remotes_are_parsed_with_nested_groups():
    assert parse_gitlab_remote("git@gitlab.com:group/sub/proj.git") == ("https://gitlab.com", "group/sub/proj")
    assert parse_gitlab_remote("https://gitlab.com/group/proj") == ("https://gitlab.com", "group/proj")
    assert parse_gitlab_remote("ssh://git@gitlab.example.com:2222/g/p.git") == ("https://gitlab.example.com", "g/p")
    assert parse_gitlab_remote("https://gitlab.example.com:8443/g/p.git") == ("https://gitlab.example.com:8443", "g/p")
    assert parse_gitlab_remote("https://github.com/o/r.git") is None
    # a self-hosted GitLab without "gitlab" in its host name is recognised through git.gitlab_url
    assert parse_gitlab_remote("git@git.corp.example:team/app.git") is None
    assert parse_gitlab_remote("git@git.corp.example:team/app.git", "https://git.corp.example/") == (
        "https://git.corp.example", "team/app")
    assert remote_host_and_path("/srv/git/repo.git") is None


async def test_merge_request_creation_is_idempotent_and_reports_gitlab_errors(monkeypatch):
    seen: list[httpx.Request] = []

    def gitlab(existing: list[dict], status: int = 409):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.method == "POST":
                if status == 201:
                    return httpx.Response(201, json={"web_url": "https://gitlab.com/g/sub/p/-/merge_requests/1"})
                return httpx.Response(status, json={"message": ["Another open merge request already exists"]})
            return httpx.Response(200, json=existing)
        return httpx.MockTransport(handler)

    remote = "git@gitlab.com:g/sub/p.git"
    created = GitLabMergeRequests("tok", transport=gitlab([], status=201))
    assert await created.create(remote, "adw/r1/_base", "main", "t", "b") == (
        "https://gitlab.com/g/sub/p/-/merge_requests/1")
    post = seen[0]
    assert post.url.raw_path == b"/api/v4/projects/g%2Fsub%2Fp/merge_requests"
    assert post.headers["private-token"] == "tok"
    sent = json.loads(post.content)
    assert sent["source_branch"] == "adw/r1/_base" and sent["target_branch"] == "main"
    assert sent["title"] == "t" and sent["description"] == "b"

    resumed = GitLabMergeRequests("tok", transport=gitlab([{"web_url": "https://gitlab.com/g/sub/p/-/merge_requests/7"}]))
    assert await resumed.create(remote, "adw/r1/_base", "main", "t", "b") == (
        "https://gitlab.com/g/sub/p/-/merge_requests/7")
    assert seen[-1].url.params["source_branch"] == "adw/r1/_base" and seen[-1].url.params["state"] == "opened"

    with pytest.raises(RuntimeError, match="Another open merge request"):
        await GitLabMergeRequests("tok", transport=gitlab([])).create(remote, "adw/r1/_base", "main", "t", "b")
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="GITLAB_TOKEN is not set"):
        await GitLabMergeRequests().create(remote, "h", "main", "t", "b")


async def test_the_hosting_is_picked_from_the_remote_or_the_config():
    calls = []

    class Recorder:
        def __init__(self, name):
            self.name = name

        async def create(self, remote_url, head, base, title, body):
            calls.append(self.name)
            return self.name

    def hosted(**cfg):
        return HostedPullRequests(GitConfig(**cfg), github=Recorder("github"), gitlab=Recorder("gitlab"))

    assert await hosted().create("git@github.com:o/r.git", "h", "b", "t", "x") == "github"
    assert await hosted().create("https://gitlab.com/g/p.git", "h", "b", "t", "x") == "gitlab"
    assert await hosted(gitlab_url="https://git.corp.example").create("git@git.corp.example:t/a.git",
                                                                       "h", "b", "t", "x") == "gitlab"
    assert await hosted(hosting="gitlab").create("https://code.example/t/a.git", "h", "b", "t", "x") == "gitlab"
    with pytest.raises(RuntimeError, match="neither GitHub nor GitLab"):
        await hosted().create("https://code.example/t/a.git", "h", "b", "t", "x")


async def test_hosting_gitlab_accepts_a_self_hosted_host_without_gitlab_in_its_name():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"web_url": "https://git.corp.example/team/app/-/merge_requests/1"})

    remote = "git@git.corp.example:team/app.git"
    assert parse_gitlab_remote(remote) is None
    assert parse_gitlab_remote(remote, assume_gitlab=True) == ("https://git.corp.example", "team/app")
    forced = GitLabMergeRequests("tok", transport=httpx.MockTransport(handler), assume_gitlab=True)
    assert await forced.create(remote, "h", "main", "t", "b") == "https://git.corp.example/team/app/-/merge_requests/1"
    assert str(seen[0].url) == "https://git.corp.example/api/v4/projects/team%2Fapp/merge_requests"
    # git.hosting: gitlab is what turns this on for the creator the runtime uses
    assert HostedPullRequests(GitConfig(hosting="gitlab")).gitlab.assume_gitlab is True
    assert HostedPullRequests(GitConfig()).gitlab.assume_gitlab is False
