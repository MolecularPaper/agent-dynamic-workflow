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

GITHUB_TOKEN_ENV = "GITHUB_TOKEN"  # environment variable that holds the token for the GitHub API
GITLAB_TOKEN_ENV = "GITLAB_TOKEN"  # environment variable that holds the token for the GitLab API

_REMOTE_RE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")
_SCP_RE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")  # git@host:group/project.git
_WEB_SCHEMES = ("http", "https")
_DEFAULT_SCHEME = "https"  # of the API behind an ssh or scp-style remote
_GIT_SUFFIX = ".git"
_HTTP_TIMEOUT = 30  # seconds for each request to a hosting API
_ERROR_BODY_MAX = 500  # characters of a rejected request's answer quoted in the error

_GITHUB_API = "https://api.github.com"
_GITHUB_PULLS = "{api}/repos/{owner}/{repo}/pulls"
_GITHUB_ACCEPT = "application/vnd.github+json"
_GITHUB_API_VERSION = "2022-11-28"
_GITHUB_DUPLICATE = (httpx.codes.UNPROCESSABLE_ENTITY,)  # status of a pull request that may exist already
_GITHUB_OPEN = "open"
_GITHUB_URL_FIELD = "html_url"

_GITLAB_MERGE_REQUESTS = "{base}/api/v4/projects/{project}/merge_requests"
_GITLAB_DUPLICATE = (httpx.codes.CONFLICT, httpx.codes.UNPROCESSABLE_ENTITY)  # an open merge request exists
_GITLAB_OPEN = "opened"
_GITLAB_URL_FIELD = "web_url"
_GITLAB_HOST_HINT = "gitlab"  # a host whose name contains it is taken for GitLab unless the operator says so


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
        host = parts.hostname + (f":{parts.port}" if parts.port and parts.scheme in _WEB_SCHEMES else "")
        scheme = parts.scheme if parts.scheme in _WEB_SCHEMES else _DEFAULT_SCHEME
        path = parts.path
    else:
        m = _SCP_RE.match(url)
        if not m:
            return None
        scheme, host, path = _DEFAULT_SCHEME, m.group("host"), m.group("path")
    path = path.strip("/").removesuffix(_GIT_SUFFIX)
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
    if not assume_gitlab and _GITLAB_HOST_HINT not in host.split(":")[0]:
        return None
    return f"{scheme}://{host}", path


class PullRequestCreator(Protocol):
    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str: ...


class GitHubPullRequests:
    def __init__(self, token: str | None = None, api: str = _GITHUB_API,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.token = token or os.environ.get(GITHUB_TOKEN_ENV)
        self.api = api
        self.transport = transport

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        """Open the pull request, or return the open one for the same head and base (a resumed run
        may deliver again after a crash that happened between creating the PR and reporting it)."""
        if not self.token:
            raise RuntimeError(f"{GITHUB_TOKEN_ENV} is not set; cannot create the pull request")
        parsed = parse_github_remote(remote_url)
        if parsed is None:
            raise RuntimeError(f"remote {remote_url!r} is not a GitHub repository")
        owner, repo = parsed
        headers = {"Authorization": f"Bearer {self.token}", "Accept": _GITHUB_ACCEPT,
                   "X-GitHub-Api-Version": _GITHUB_API_VERSION}
        url = _GITHUB_PULLS.format(api=self.api, owner=owner, repo=repo)
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers=headers, transport=self.transport) as client:
            resp = await client.post(url, json={"title": title, "head": head, "base": base, "body": body})
            if resp.status_code in _GITHUB_DUPLICATE:
                existing = await client.get(url, params={"head": f"{owner}:{head}", "base": base,
                                                         "state": _GITHUB_OPEN})
                if existing.is_success and existing.json():
                    return existing.json()[0][_GITHUB_URL_FIELD]
            if resp.is_error:
                raise RuntimeError(f"GitHub rejected the pull request ({resp.status_code}): "
                                   f"{resp.text[:_ERROR_BODY_MAX]}")
            return resp.json()[_GITHUB_URL_FIELD]


class GitLabMergeRequests:
    def __init__(self, token: str | None = None, gitlab_url: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, assume_gitlab: bool = False):
        self.token = token or os.environ.get(GITLAB_TOKEN_ENV)
        self.gitlab_url = gitlab_url
        self.transport = transport
        self.assume_gitlab = assume_gitlab

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        """Open the merge request, or return the open one for the same source and target branch."""
        if not self.token:
            raise RuntimeError(f"{GITLAB_TOKEN_ENV} is not set; cannot create the merge request")
        parsed = parse_gitlab_remote(remote_url, self.gitlab_url, self.assume_gitlab)
        if parsed is None:
            raise RuntimeError(f"remote {remote_url!r} is not a GitLab repository; set git.gitlab_url "
                               "for a self-hosted GitLab")
        base_url, path = parsed
        url = _GITLAB_MERGE_REQUESTS.format(base=base_url, project=quote(path, safe=""))
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers={"PRIVATE-TOKEN": self.token},
                                     transport=self.transport) as client:
            resp = await client.post(url, json={"source_branch": head, "target_branch": base, "title": title,
                                                "description": body, "remove_source_branch": False})
            if resp.status_code in _GITLAB_DUPLICATE:
                existing = await client.get(url, params={"source_branch": head, "target_branch": base,
                                                         "state": _GITLAB_OPEN})
                if existing.is_success and existing.json():
                    return existing.json()[0][_GITLAB_URL_FIELD]
            if resp.is_error:
                raise RuntimeError(f"GitLab rejected the merge request ({resp.status_code}): "
                                   f"{resp.text[:_ERROR_BODY_MAX]}")
            return resp.json()[_GITLAB_URL_FIELD]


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
