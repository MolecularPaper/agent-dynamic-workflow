"""Pull request creation through the GitHub REST API.

POST /repos/{owner}/{repo}/pulls — https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request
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
    def __init__(self, token: str | None = None, api: str = "https://api.github.com"):
        self.token = token or os.environ.get("GITHUB_TOKEN")
        self.api = api

    async def create(self, remote_url: str, head: str, base: str, title: str, body: str) -> str:
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is not set; cannot create the pull request")
        parsed = parse_github_remote(remote_url)
        if parsed is None:
            raise RuntimeError(f"remote {remote_url!r} is not a GitHub repository")
        owner, repo = parsed
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{self.api}/repos/{owner}/{repo}/pulls",
                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"},
                json={"title": title, "head": head, "base": base, "body": body},
            )
            resp.raise_for_status()
            return resp.json()["html_url"]
