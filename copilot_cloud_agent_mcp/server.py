"""
MCP server wrapping GitHub Copilot cloud (coding) agent REST API.

Docs:
  - https://docs.github.com/en/copilot/how-tos/use-copilot-agents/cloud-agent
  - https://docs.github.com/en/rest/agent-tasks/agent-tasks?apiVersion=2026-03-10
  - https://docs.github.com/en/rest/copilot/copilot-coding-agent-management?apiVersion=2026-03-10

Auth: user-to-server token (classic PAT, fine-grained PAT, or OAuth user token).
GitHub App installation tokens are NOT supported by these endpoints.

Token resolution order:
  1. GITHUB_TOKEN env var
  2. GH_TOKEN env var
  3. `gh auth token` (if gh CLI is installed and logged in)
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from typing import Any, Literal

import httpx
from mcp.server.fastmcp import FastMCP

API_BASE = "https://api.github.com"
API_VERSION = "2026-03-10"
DEFAULT_TIMEOUT = 30.0

TaskState = Literal[
    "queued",
    "in_progress",
    "completed",
    "failed",
    "idle",
    "waiting_for_user",
    "timed_out",
    "cancelled",
]

TERMINAL_STATES: set[str] = {"completed", "failed", "timed_out", "cancelled"}

# Models accepted by POST /agents/repos/{owner}/{repo}/tasks per docs (2026-03-10).
KNOWN_MODELS = (
    "claude-sonnet-4.6",
    "claude-opus-4.6",
    "gpt-5.2-codex",
    "gpt-5.3-codex",
    "gpt-5.4",
    "claude-sonnet-4.5",
    "claude-opus-4.5",
)

mcp = FastMCP("copilot-cloud-agent")


def _resolve_token() -> str:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        return tok.strip()
    gh = shutil.which("gh")
    if gh:
        try:
            out = subprocess.run(
                [gh, "auth", "token"],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            tok = out.stdout.strip()
            if tok:
                return tok
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
    raise RuntimeError(
        "No GitHub token found. Set GITHUB_TOKEN or GH_TOKEN, or run `gh auth login`. "
        "Token must be a user-to-server token (PAT or OAuth); GitHub App installation "
        "tokens are not supported by the Copilot agent-tasks endpoints."
    )


def _headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "Authorization": f"Bearer {_resolve_token()}",
        "User-Agent": "copilot-cloud-agent-mcp/0.1",
    }


async def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
) -> Any:
    url = f"{API_BASE}{path}"
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
        resp = await client.request(
            method, url, headers=_headers(), params=params, json=json
        )
    if resp.status_code == 204:
        return {"ok": True, "status": 204}
    try:
        body = resp.json()
    except ValueError:
        body = {"raw": resp.text}
    if resp.status_code >= 400:
        return {
            "error": True,
            "status": resp.status_code,
            "message": body.get("message") if isinstance(body, dict) else None,
            "documentation_url": (
                body.get("documentation_url") if isinstance(body, dict) else None
            ),
            "body": body,
        }
    return body


def _csv(values: list[str] | None) -> str | None:
    if not values:
        return None
    return ",".join(values)


# ---------------------------------------------------------------------------
# Agent tasks
# ---------------------------------------------------------------------------


@mcp.tool()
async def create_task(
    owner: str,
    repo: str,
    prompt: str,
    base_ref: str | None = None,
    head_ref: str | None = None,
    model: str | None = None,
    create_pull_request: bool = False,
) -> Any:
    """Start a new Copilot cloud-agent task on a repository.

    POST /agents/repos/{owner}/{repo}/tasks

    Args:
        owner: Repo owner (user or org login).
        repo: Repo name.
        prompt: Natural-language instruction for the agent.
        base_ref: Branch the agent should base work on (defaults to repo default).
        head_ref: Branch the agent should push work to (optional).
        model: Optional model override. Known values: claude-sonnet-4.6,
            claude-opus-4.6, gpt-5.2-codex, gpt-5.3-codex, gpt-5.4,
            claude-sonnet-4.5, claude-opus-4.5. Omit for auto-selection.
        create_pull_request: If true, the agent opens a PR when done.

    Returns:
        Task object including `id`, `state`, `html_url`, `artifacts`.
    """
    body: dict[str, Any] = {
        "prompt": prompt,
        "create_pull_request": create_pull_request,
    }
    if base_ref:
        body["base_ref"] = base_ref
    if head_ref:
        body["head_ref"] = head_ref
    if model:
        body["model"] = model
    return await _request("POST", f"/agents/repos/{owner}/{repo}/tasks", json=body)


@mcp.tool()
async def list_tasks(
    owner: str | None = None,
    repo: str | None = None,
    state: list[str] | None = None,
    is_archived: bool = False,
    since: str | None = None,
    sort: Literal["updated_at", "created_at"] = "updated_at",
    direction: Literal["asc", "desc"] = "desc",
    per_page: int = 30,
    page: int = 1,
    creator_id: list[int] | None = None,
) -> Any:
    """List Copilot cloud-agent tasks.

    If both `owner` and `repo` are provided, scopes to that repo:
        GET /agents/repos/{owner}/{repo}/tasks
    Otherwise lists tasks visible to the caller across all repos:
        GET /agents/tasks

    Args:
        owner: Optional repo owner.
        repo: Optional repo name.
        state: Filter by states (any of queued, in_progress, completed, failed,
            idle, waiting_for_user, timed_out, cancelled).
        is_archived: Include archived tasks.
        since: ISO 8601 timestamp; only tasks updated after this.
        sort: updated_at or created_at.
        direction: asc or desc.
        per_page: 1–100, default 30.
        page: page number, default 1.
        creator_id: Repo-scoped only — filter by creator user IDs.
    """
    params: dict[str, Any] = {
        "is_archived": str(is_archived).lower(),
        "sort": sort,
        "direction": direction,
        "per_page": max(1, min(100, per_page)),
        "page": max(1, page),
    }
    if state:
        params["state"] = _csv(state)
    if since:
        params["since"] = since
    if owner and repo:
        if creator_id:
            params["creator_id"] = creator_id
        return await _request(
            "GET", f"/agents/repos/{owner}/{repo}/tasks", params=params
        )
    return await _request("GET", "/agents/tasks", params=params)


@mcp.tool()
async def get_task(
    task_id: str, owner: str | None = None, repo: str | None = None
) -> Any:
    """Get a single task (with its sessions) by ID.

    Prefers the repo-scoped endpoint when owner+repo are provided:
        GET /agents/repos/{owner}/{repo}/tasks/{task_id}
    Otherwise:
        GET /agents/tasks/{task_id}

    The response includes a `sessions` array — each session has its own state,
    model, prompt, head_ref/base_ref, and any error.message.
    """
    if owner and repo:
        return await _request("GET", f"/agents/repos/{owner}/{repo}/tasks/{task_id}")
    return await _request("GET", f"/agents/tasks/{task_id}")


@mcp.tool()
async def wait_for_task(
    task_id: str,
    owner: str | None = None,
    repo: str | None = None,
    timeout_seconds: int = 1800,
    poll_interval_seconds: int = 15,
) -> Any:
    """Poll a task until it reaches a terminal state, or timeout.

    Terminal states: completed, failed, timed_out, cancelled.
    Non-terminal (will keep polling): queued, in_progress, idle,
    waiting_for_user.

    Args:
        task_id: Task ID returned by `create_task`.
        owner: Optional repo owner (preferred — faster path).
        repo: Optional repo name.
        timeout_seconds: Hard ceiling on total wait. Default 30 min.
        poll_interval_seconds: Sleep between polls. Default 15s.

    Returns:
        Final task object plus `_meta.elapsed_seconds` and `_meta.polls`.
    """
    deadline = time.monotonic() + max(1, timeout_seconds)
    interval = max(2, poll_interval_seconds)
    polls = 0
    last: Any = None
    while True:
        polls += 1
        last = await get_task(task_id=task_id, owner=owner, repo=repo)
        if isinstance(last, dict) and last.get("error"):
            return last
        state = last.get("state") if isinstance(last, dict) else None
        elapsed = round(time.monotonic() - (deadline - timeout_seconds), 2)
        if state in TERMINAL_STATES:
            last["_meta"] = {
                "elapsed_seconds": elapsed,
                "polls": polls,
                "final_state": state,
            }
            return last
        if time.monotonic() >= deadline:
            last["_meta"] = {
                "elapsed_seconds": elapsed,
                "polls": polls,
                "final_state": state,
                "timed_out_locally": True,
            }
            return last
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Org-level repo access management
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_org_permissions(org: str) -> Any:
    """Get an org's Copilot coding-agent repo-access setting.

    GET /orgs/{org}/copilot/coding-agent/permissions
    Returns: {enabled_repositories: all|selected|none, selected_repositories_url}
    Requires `admin:org` scope.
    """
    return await _request("GET", f"/orgs/{org}/copilot/coding-agent/permissions")


@mcp.tool()
async def set_org_permissions(
    org: str,
    enabled_repositories: Literal["all", "selected", "none"],
) -> Any:
    """Set whether all, selected, or no repos in an org can use the cloud agent.

    PUT /orgs/{org}/copilot/coding-agent/permissions
    Requires `admin:org` scope.
    """
    return await _request(
        "PUT",
        f"/orgs/{org}/copilot/coding-agent/permissions",
        json={"enabled_repositories": enabled_repositories},
    )


@mcp.tool()
async def list_org_enabled_repos(org: str, per_page: int = 30, page: int = 1) -> Any:
    """List repos in an org that have cloud-agent access enabled.

    GET /orgs/{org}/copilot/coding-agent/permissions/repositories
    Requires `admin:org` scope.
    """
    return await _request(
        "GET",
        f"/orgs/{org}/copilot/coding-agent/permissions/repositories",
        params={"per_page": max(1, min(100, per_page)), "page": max(1, page)},
    )


@mcp.tool()
async def set_org_selected_repos(org: str, selected_repository_ids: list[int]) -> Any:
    """Replace the org's selected-repos list for cloud-agent access.

    PUT /orgs/{org}/copilot/coding-agent/permissions/repositories
    Only meaningful when `enabled_repositories=selected`.
    Requires `admin:org` scope.
    """
    return await _request(
        "PUT",
        f"/orgs/{org}/copilot/coding-agent/permissions/repositories",
        json={"selected_repository_ids": selected_repository_ids},
    )


@mcp.tool()
async def enable_repo_for_org(org: str, repository_id: int) -> Any:
    """Add one repo to the org's selected cloud-agent list.

    PUT /orgs/{org}/copilot/coding-agent/permissions/repositories/{repository_id}
    Requires `admin:org` scope.
    """
    return await _request(
        "PUT",
        f"/orgs/{org}/copilot/coding-agent/permissions/repositories/{repository_id}",
    )


@mcp.tool()
async def disable_repo_for_org(org: str, repository_id: int) -> Any:
    """Remove one repo from the org's selected cloud-agent list.

    DELETE /orgs/{org}/copilot/coding-agent/permissions/repositories/{repository_id}
    Requires `admin:org` scope.
    """
    return await _request(
        "DELETE",
        f"/orgs/{org}/copilot/coding-agent/permissions/repositories/{repository_id}",
    )


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------


@mcp.tool()
def list_known_models() -> list[str]:
    """Return the model strings accepted by `create_task` as of API v2026-03-10.

    Omit `model` from `create_task` to let GitHub pick the default.
    """
    return list(KNOWN_MODELS)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
