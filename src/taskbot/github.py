"""The little of the GitHub REST API that opening and following a pull request needs."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

API = "https://api.github.com"

# (method, url, headers, body) -> (status, response body)
Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str


class PullState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"  # without being merged


class GitHubClient:
    def __init__(self, token: str, transport: Transport | None = None):
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "taskbot",
        }
        self._transport = transport or _urllib_transport

    def can_push(self, repo: str) -> bool:
        return bool((self._request("GET", f"/repos/{repo}").get("permissions") or {}).get("push"))

    def open_pull_request(self, repo: str, branch: str) -> PullRequest | None:
        """The open pull request from `branch`, if there is one."""
        query = urlencode({"head": f"{repo.split('/')[0]}:{branch}", "state": "open"})
        found = self._request("GET", f"/repos/{repo}/pulls?{query}")
        return PullRequest(found[0]["number"], found[0]["html_url"]) if found else None

    def pull_request_state(self, repo: str, number: int) -> PullState:
        pull = self._request("GET", f"/repos/{repo}/pulls/{number}")
        if pull["state"] == "open":
            return PullState.OPEN
        return PullState.MERGED if pull["merged"] else PullState.CLOSED

    def create_pull_request(self, repo: str, branch: str, base: str, title: str, body: str) -> PullRequest:
        created = self._request(
            "POST", f"/repos/{repo}/pulls", {"head": branch, "base": base, "title": title, "body": body}
        )
        return PullRequest(created["number"], created["html_url"])

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        status, payload = self._transport(method, API + path, self._headers, data)
        if status >= 400:
            hint = " Check that GITHUB_TOKEN is valid and covers this repo." if status in (401, 403, 404) else ""
            detail = payload.decode("utf-8", "replace")[:500]
            raise GitHubError(f"GitHub answered {status} to {method} {path.split('?')[0]}.{hint} {detail}")
        return json.loads(payload)


def _urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, TimeoutError) as error:
        raise GitHubError(f"cannot reach GitHub: {error}") from error
