"""Pull request (GitHub) and merge request (GitLab) creation.

GitHub: POST /repos/{owner}/{repo}/pulls — https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request
        GET  /repos/{owner}/{repo}/pulls?head=owner:branch — https://docs.github.com/en/rest/pulls/pulls#list-pull-requests
GitLab: POST /api/v4/projects/:id/merge_requests — https://docs.gitlab.com/api/merge_requests/#create-mr
        GET  /api/v4/projects/:id/merge_requests?source_branch=… — https://docs.gitlab.com/api/merge_requests/#list-project-merge-requests
        (:id may be the URL-encoded project path, https://docs.gitlab.com/api/rest/#namespaced-paths)
"""

from __future__ import annotations

import os
import re
from typing import Protocol
from urllib.parse import quote, urlsplit

import httpx

from adw.config import GitConfig

_REMOTE_RE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")
_SCP_RE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")  # git@host:group/project.git


def parse_github_remote(url: str) -> tuple[str, str] | None:
    m = _REMOTE_RE.search(url.strip())
    return (m.group("owner"), m.group("repo")) if m else None


def remote_host_and_path(url: str) -> tuple[str, str, str] | None:
    """(scheme, host[:port], project path without .git) of an https/ssh/scp-style remote URL."""
    url = url.strip()
    if "://" in url:
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        host = parts.hostname + (f":{parts.port}" if parts.port and parts.scheme in ("http", "https") else "")
        scheme = parts.scheme if parts.scheme in ("http", "https") else "https"
        path = parts.path
    else:
        m = _SCP_RE.match(url)
        if not m:
            return None
        scheme, host, path = "https", m.group("host"), m.group("path")
    path = path.strip("/").removesuffix(".git")
    return (scheme, host, path) if path else None


def parse_gitlab_remote(url: str, gitlab_url: str | None = None, assume_gitlab: bool = False
                        ) -> tuple[str, str] | None:
    """(API base URL, project path) of a GitLab remote; nested groups are kept (``group/sub/project``).
    ``assume_gitlab`` (``git.hosting: gitlab``) accepts any host: the operator declared it is GitLab."""
    parsed = remote_host_and_path(url)
    if parsed is None:
        return None
    scheme, host, path = parsed
    if gitlab_url:
        base = gitlab_url.rstrip("/")
        if urlsplit(base).hostname == host.split(":")[0]:
            return base, path
    if not assume_gitlab and "gitlab" not in host.split(":")[0]:
        return None
    return f"{scheme}://{host}", path


class PullRequestCreator(Protocol):
    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str: ...


class GitHubPullRequests:
    def __init__(self, token: str | None = None, api: str = "https://api.github.com",
                 transport: httpx.AsyncBaseTransport | None = None):
        self.token = token or os.environ.get("GITHUB_TOKEN")
        self.api = api
        self.transport = transport

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        """Open the pull request, or return the open one for the same head and base (a resumed run
        may deliver again after a crash that happened between creating the PR and reporting it)."""
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is not set; cannot create the pull request")
        parsed = parse_github_remote(remote_url)
        if parsed is None:
            raise RuntimeError(f"remote {remote_url!r} is not a GitHub repository")
        owner, repo = parsed
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        url = f"{self.api}/repos/{owner}/{repo}/pulls"
        async with httpx.AsyncClient(timeout=30, headers=headers, transport=self.transport) as client:
            resp = await client.post(url, json={"title": title, "head": head, "base": base, "body": body})
            if resp.status_code == 422:
                existing = await client.get(url, params={"head": f"{owner}:{head}", "base": base, "state": "open"})
                if existing.is_success and existing.json():
                    return existing.json()[0]["html_url"]
            if resp.is_error:
                raise RuntimeError(f"GitHub rejected the pull request ({resp.status_code}): {resp.text[:500]}")
            return resp.json()["html_url"]


class GitLabMergeRequests:
    def __init__(self, token: str | None = None, gitlab_url: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, assume_gitlab: bool = False):
        self.token = token or os.environ.get("GITLAB_TOKEN")
        self.gitlab_url = gitlab_url
        self.transport = transport
        self.assume_gitlab = assume_gitlab

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        """Open the merge request, or return the open one for the same source and target branch."""
        if not self.token:
            raise RuntimeError("GITLAB_TOKEN is not set; cannot create the merge request")
        parsed = parse_gitlab_remote(remote_url, self.gitlab_url, self.assume_gitlab)
        if parsed is None:
            raise RuntimeError(f"remote {remote_url!r} is not a GitLab repository; set git.gitlab_url "
                               "for a self-hosted GitLab")
        base_url, path = parsed
        url = f"{base_url}/api/v4/projects/{quote(path, safe='')}/merge_requests"
        async with httpx.AsyncClient(timeout=30, headers={"PRIVATE-TOKEN": self.token},
                                     transport=self.transport) as client:
            resp = await client.post(url, json={"source_branch": head, "target_branch": base, "title": title,
                                                "description": body, "remove_source_branch": False})
            if resp.status_code in (409, 422):  # an open merge request already exists for this branch
                existing = await client.get(url, params={"source_branch": head, "target_branch": base,
                                                         "state": "opened"})
                if existing.is_success and existing.json():
                    return existing.json()[0]["web_url"]
            if resp.is_error:
                raise RuntimeError(f"GitLab rejected the merge request ({resp.status_code}): {resp.text[:500]}")
            return resp.json()["web_url"]


class HostedPullRequests:
    """Picks GitHub or GitLab from ``git.hosting`` and the remote URL."""

    def __init__(self, cfg: GitConfig, github: PullRequestCreator | None = None,
                 gitlab: PullRequestCreator | None = None):
        self.cfg = cfg
        self.github = github or GitHubPullRequests()
        self.gitlab = gitlab or GitLabMergeRequests(gitlab_url=cfg.gitlab_url,
                                                    assume_gitlab=cfg.hosting == "gitlab")

    def pick(self, remote_url: str) -> PullRequestCreator:
        if self.cfg.hosting == "github":
            return self.github
        if self.cfg.hosting == "gitlab":
            return self.gitlab
        if parse_github_remote(remote_url):
            return self.github
        if parse_gitlab_remote(remote_url, self.cfg.gitlab_url):
            return self.gitlab
        raise RuntimeError(f"the branch was pushed, but remote {remote_url!r} is neither GitHub nor GitLab; "
                           "set git.hosting (and git.gitlab_url for a self-hosted GitLab) to open the PR")

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        return await self.pick(remote_url).create(remote_url, head, base, title, body)
