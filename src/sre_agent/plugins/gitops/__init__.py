"""gitops: the GitOps repo as the agent's source of truth for what is deployed and what changed.

- `/gitops/`: the repo's main branch, read-only, mounted by a git-sync sidecar (GitSyncBackend)
- `recent_changes(app)`: commits (with diffs) that touched an app's chart or source code
- `chart_values(app, path)`: a chart's default values, from the chart vendored in the repo
- skill gitops-repo-map; memory section memory/gitops.md

Settings: none. The repo is project.yaml's gitops_repo; the fixable apps are its `charts`.
"""
import asyncio
import subprocess
from datetime import UTC, datetime, timedelta

import httpx
from deepagents.backends import FilesystemBackend
from langchain.tools import tool

from sre_agent import project
from sre_agent.github import GITHUB_API, github_headers
from sre_agent.helm import chart_values_text
from sre_agent.plugins import Plugin
from sre_agent.project import CHARTS, PROJECT, App


class GitSyncBackend(FilesystemBackend):
    """Read-only view of the git-sync checkout whose root follows git-sync's `main` symlink.

    FilesystemBackend resolves its root once (`self.cwd`). Rooted at the symlink it would pin
    the first commit; rooted at the volume it returns resolved `.worktrees/<sha>/` paths that
    go stale on the next sync. Re-resolving per call keeps paths `/charts/...` and current.
    """

    # ponytail: overrides the backend's `cwd` attribute (deepagents 0.7.x). Covered by
    # test_gitops_mount_follows_git_sync_symlink_swaps; re-check on deepagents upgrades.
    @property
    def cwd(self):
        return project.GITOPS_DIR.resolve()

    @cwd.setter
    def cwd(self, _value):
        pass


@tool
async def chart_values(app: App, path: str = "") -> str:
    """Read-only: the DEFAULT values of a chart, read live from the chart vendored in /gitops
    (offline `helm show values`). Use it to find a valid key path and the upstream default
    before proposing a value that is not already set in the wrapper's values.yaml, instead of
    guessing. `path` is a dotted key path inside the upstream chart (e.g. "server.resources",
    or "<subchart>.resources" for a nested subchart); empty = list the top-level keys. The
    answer says where to set it in our values file."""
    try:
        return await asyncio.to_thread(chart_values_text, app, path)
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        return f"ERROR: {e}"


@tool
async def recent_changes(app: App, hours: int = 24) -> str:
    """List commits on the GitOps repo's main branch that touched this app's chart directory or
    its source code (if the repo has it) in the last `hours` hours (max 72), newest first, with
    each commit's diff for those paths."""
    hours = max(1, min(hours, 72))
    repo = PROJECT.gitops_repo
    paths = [CHARTS[app].dir] + ([CHARTS[app].source] if CHARTS[app].source else [])
    since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")
    async with httpx.AsyncClient(base_url=f"{GITHUB_API}/repos/{repo}", headers=github_headers(), timeout=30) as gh:
        commits = {}
        for path in paths:
            for c in (await gh.get("/commits", params={"path": path, "since": since, "per_page": 5})).raise_for_status().json():
                commits[c["sha"]] = c
        newest = sorted(commits.values(), key=lambda c: c["commit"]["committer"]["date"], reverse=True)[:5]
        out = []
        for c in newest:
            detail = (await gh.get(f"/commits/{c['sha']}")).raise_for_status().json()
            patches = "\n".join(f"--- {f['filename']}\n{f.get('patch', '')[:1500]}"
                                for f in detail["files"] if any(f["filename"].startswith(p + "/") for p in paths))
            msg = c["commit"]["message"].splitlines()[0]
            out.append(f"{c['sha'][:7]} {c['commit']['committer']['date']} {msg!r}\n{patches}")
    return "\n\n".join(out) or f"No commits touched {', '.join(p + '/' for p in paths)} in the last {hours}h."


def plugin(project_, settings: dict) -> Plugin:
    return Plugin(
        name="gitops",
        tools=[recent_changes, chart_values],
        backend_routes=lambda: {"/gitops/": GitSyncBackend(root_dir=project.GITOPS_DIR, virtual_mode=True)},
        readonly_paths=["/gitops/**"],
        memory="memory/gitops.md",
    )
