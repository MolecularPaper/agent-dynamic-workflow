"""Pull request creation through the GitHub REST API.

POST /repos/{owner}/{repo}/pulls — https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request
GET  /repos/{owner}/{repo}/pulls?head=owner:branch — https://docs.github.com/en/rest/pulls/pulls#list-pull-requests
"""

from __future__ import annotations

import os
import re
from typing import Protocol

import httpx

_REMOTE_RE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")


def parse_github_remote(url: str) -> tuple[str, str] | None:
    m = _REMOTE_RE.search(url.strip())
    return (m.group("owner"), m.group("repo")) if m else None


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
