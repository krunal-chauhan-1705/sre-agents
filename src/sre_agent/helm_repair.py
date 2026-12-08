"""`helm-repair-agent`: the fix path for a root cause that is ONE value in a fixable chart's values
file. Core.

validate_fix (path allow-list + `helm template` before/after, duplicates) -> [plugin steps, e.g.
vcluster_test] -> propose_fix_pr behind human approval (the card shows the values diff, the
rendered Kubernetes diff and what the plugins add). propose_fix_pr is the only write: fixed repo,
the project's chart allow-list, YAML files only. The model chooses the content; this code chooses
where it may go. Plugins extend it (tools, a prompt step, a card line, a PR guard): Extension.

project.yaml `helm_repair`: calls (model-call cap, default 15).
"""
import asyncio
import base64
import difflib
import logging
import re

import httpx
import yaml
from langchain.agents.middleware import AgentMiddleware
from langchain.tools import tool
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from langgraph_sdk import get_client

from sre_agent import project
from sre_agent.github import GITHUB_API, add_reviewers, github_headers
from sre_agent.helm import rendered_change
from sre_agent.notify import api_url
from sre_agent.plugins import Extension, Kit
from sre_agent.project import CHARTS, PROJECT, App

log = logging.getLogger(__name__)

NAME = "helm-repair-agent"
PROMPT = (
    "You turn a finished diagnosis into ONE minimal Helm values change. Follow your helm-fix-pr "
    "skill: read the current file under /gitops/, draft the change in /drafts/, check it with "
    "validate_fix until it is VALID{steps}, and only then propose it with propose_fix_pr. If "
    "validate_fix returns DUPLICATE, another incident already fixed or is fixing this file: do not "
    "propose; return the existing fix (PR link or incident) as your result. Change only the keys "
    "the fix needs. Return the PR URL, or the reason no PR was opened."
)
def validate_fix(app: str, file_path: str, new_content: str, root=None) -> str | None:
    """Return an error message, or None when the proposal is allowed (FX-01, FX-02)."""
    root = root or project.GITOPS_DIR
    if app not in CHARTS:
        return f"app must be one of {', '.join(CHARTS)}, got {app!r}"
    chart_dir = CHARTS[app].dir
    if ".." in file_path or not re.fullmatch(rf"{re.escape(chart_dir)}/[A-Za-z0-9_./-]+\.ya?ml", file_path):
        return f"file_path must be a YAML file under {chart_dir}/, got {file_path!r}"
    current = root / file_path
    if not current.is_file():
        return f"{file_path} does not exist in the gitops repo"
    try:
        yaml.safe_load(new_content)
    except yaml.YAMLError as e:
        return f"new_content is not valid YAML: {e}"
    if new_content == current.read_text():
        return "new_content is identical to the current file; nothing to change"
    return None


def fix_diff(file_path: str, new_content: str, root=None, max_lines: int = 40) -> str:
    """Unified diff of the repo file vs the proposal, for the approval card."""
    path = (root or project.GITOPS_DIR) / file_path
    old = path.read_text() if path.is_file() else ""
    lines = list(difflib.unified_diff(old.splitlines(), new_content.splitlines(),
                                      f"a/{file_path}", f"b/{file_path}", lineterm=""))
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)"]
    return "\n".join(lines)


def check_fix(app: str, file_path: str, new_content: str, root=None) -> str:
    """All checks a proposal must pass. Returns the rendered change; raises ValueError."""
    if err := validate_fix(app, file_path, new_content, root=root):
        raise ValueError(err)
    return rendered_change(app, file_path, new_content, root=root)


def describe_fix(tool_call, state, runtime, extensions: list[Extension] = ()) -> str:
    """HITL description: what the human approves is the diff, not the model's summary (plus the
    plugins' card lines, e.g. the vcluster test verdict)."""
    a = tool_call["args"]
    try:
        rendered = check_fix(a.get("app", ""), a.get("file_path", ""), a.get("new_content", ""))
    except ValueError as e:
        rendered = f"VALIDATION FAILED (the tool will refuse this): {e}"
    messages = (state or {}).get("messages")
    lines = "".join(f"{e.card_line(messages, a)}\n\n" for e in extensions if e.card_line)
    return (f"{lines}"
            f"Open a PR on {PROJECT.gitops_repo}: {a.get('title', '')}\n\n"
            f"Values change:\n```diff\n{fix_diff(a.get('file_path', ''), a.get('new_content', ''))}\n```\n\n"
            f"Rendered Kubernetes change (helm template):\n```diff\n{rendered}\n```")


@tool("validate_fix")
async def validate_fix_tool(app: App, file_path: str, new_content: str) -> str:
    """Check a proposed chart change BEFORE proposing it: path allow-list, YAML syntax, then
    `helm template` of the chart with and without the change. Returns the changed Kubernetes
    objects, or why the change is invalid (render error, or NO EFFECT when the key path is
    wrong). Same arguments as propose_fix_pr. Fix the draft and call again until it passes."""
    try:
        rendered = await asyncio.to_thread(check_fix, app, file_path, new_content)
    except ValueError as e:
        return f"INVALID: {e}"
    if dup := await duplicate_of(file_path, new_content):
        return (f"DUPLICATE: {dup}. Do NOT call propose_fix_pr. Report this existing fix (with its "
                f"link or incident) as your result.")
    return "VALID. Rendered change:\n" + rendered


async def last_change(gh: httpx.AsyncClient, file_path: str) -> str:
    """ISO time of the newest commit on main that touched file_path ("" if none)."""
    commits = (await gh.get("/commits", params={"path": file_path, "sha": "main", "per_page": 1})).raise_for_status().json()
    return commits[0]["commit"]["committer"]["date"] if commits else ""


def pending_for(threads: list[dict], file_path: str, own_thread: str, changed_at: str = "") -> str | None:
    """Another incident whose fix for the same file is waiting for human approval. Incidents that
    started before the file's last change on main are stale (their card holds an old file) and
    don't count."""
    for t in threads:
        if t["thread_id"] == own_thread or t.get("created_at", "") < changed_at:
            continue
        for items in (t.get("interrupts") or {}).values():
            for it in items:
                for req in (it.get("value") or {}).get("action_requests", []):
                    if req.get("name") == "propose_fix_pr" and req.get("args", {}).get("file_path") == file_path:
                        return t["thread_id"]
    return None


async def duplicate_of(file_path: str, new_content: str) -> str | None:
    """Checked BEFORE the approval card exists: one fault raises several alerts (incidents), and
    their fixes must not become several cards or PRs. Fails open (None) if a lookup errors: the
    post-approval check in propose_fix_pr and the human still stand in the way of a duplicate."""
    try:
        async with httpx.AsyncClient(base_url=f"{GITHUB_API}/repos/{PROJECT.gitops_repo}",
                                     headers=github_headers(), timeout=30) as gh:
            if why := await already_handled(gh, file_path, new_content):
                return why
            changed_at = await last_change(gh, file_path)
        threads = await get_client(url=api_url()).threads.search(status="interrupted", limit=50)
        own = str(get_config()["configurable"]["thread_id"])
        if other := pending_for(threads, file_path, own, changed_at):
            return f"incident {other} already has a fix for {file_path} waiting for human approval"
    except Exception:  # noqa: BLE001
        log.warning("duplicate check failed for %s", file_path, exc_info=True)
    return None


async def already_handled(gh: httpx.AsyncClient, file_path: str, new_content: str) -> str | None:
    """Why opening this PR would be a duplicate, or None.

    One fault often raises several alerts (e.g. ImagePullBackOff, then PodPending), each its own
    incident; parallel runs can propose the same fix, and a stale approval card can be clicked
    after another PR already fixed it.
    """
    cur = (await gh.get(f"/contents/{file_path}", params={"ref": "main"})).raise_for_status().json()
    if base64.b64decode(cur["content"]).decode() == new_content:
        return f"main already has this exact {file_path}: the fault was fixed by another change"
    # ponytail: first 30 open PRs only; plenty for one repo with human-merged fix PRs
    for pr in (await gh.get("/pulls", params={"state": "open", "base": "main"})).raise_for_status().json():
        if pr["head"]["ref"].startswith("sre-agent/"):
            files = (await gh.get(f"/pulls/{pr['number']}/files")).raise_for_status().json()
            if any(f["filename"] == file_path for f in files):
                return f"PR #{pr['number']} already open for {file_path}: {pr['html_url']}"
    return None


@tool
async def propose_fix_pr(app: App, file_path: str, new_content: str, title: str, body: str) -> str:
    """Open a pull request on the GitOps repo that replaces ONE YAML file of one chart.

    app is the chart (one of the fixable charts). file_path is relative to the repo root and
    inside that chart's directory, e.g. <chart dir>/values.yaml.
    new_content is the COMPLETE new file (not a patch): copy the current file and change only
    the lines the fix needs. A human approves this call before it runs. Returns the PR URL.
    """
    try:
        await asyncio.to_thread(check_fix, app, file_path, new_content)
    except ValueError as e:
        return f"ERROR: {e}. No PR was opened."
    thread_id = str(get_config()["configurable"]["thread_id"])
    repo, branch = PROJECT.gitops_repo, f"sre-agent/{app}-{thread_id.replace('-', '')[:8]}"
    body = f"{body}\n\nGenerated by sre-agent, thread {thread_id}."
    owner = repo.split("/")[0]
    async with httpx.AsyncClient(base_url=f"{GITHUB_API}/repos/{repo}", headers=github_headers(), timeout=30) as gh:
        if why := await already_handled(gh, file_path, new_content):
            return f"No PR opened: {why}. Report the existing fix instead of a new one."
        # A card approved long after it was made holds the WHOLE file as it was then: if main's
        # file changed after this incident began, opening it would silently revert those changes.
        started = (await get_client(url=api_url()).threads.get(thread_id)).get("created_at", "")
        if (changed := await last_change(gh, file_path)) > started:
            return (f"No PR opened: {file_path} changed on main at {changed}, after this incident began "
                    f"({started}). This proposal is stale; if the alert still fires, a new incident will re-diagnose.")
        main_sha = (await gh.get("/git/ref/heads/main")).raise_for_status().json()["object"]["sha"]
        r = await gh.post("/git/refs", json={"ref": f"refs/heads/{branch}", "sha": main_sha})
        if r.status_code == 422:  # branch exists: a retry of this thread's proposal (FX-04)
            prs = (await gh.get("/pulls", params={"head": f"{owner}:{branch}", "state": "all"})).raise_for_status().json()
            if prs:
                return f"PR already exists: {prs[0]['html_url']}"
        else:
            r.raise_for_status()
        blob = (await gh.get(f"/contents/{file_path}", params={"ref": branch})).raise_for_status().json()
        (await gh.put(f"/contents/{file_path}", json={
            "message": title, "branch": branch, "sha": blob["sha"],
            "content": base64.b64encode(new_content.encode()).decode(),
        })).raise_for_status()
        pr = (await gh.post("/pulls", json={"title": title, "head": branch, "base": "main", "body": body})).raise_for_status().json()
        who = await add_reviewers(gh, pr)
    return f"PR opened: {pr['html_url']}{who}"


class PrGuards(AgentMiddleware):
    """The plugins' PR guards (e.g. vcluster_test: a change that FAILED its test never becomes a
    PR), checked when propose_fix_pr runs, i.e. after the human approved."""

    def __init__(self, extensions: list[Extension]):
        super().__init__()
        self.guards = [e.pr_guard for e in extensions if e.pr_guard]

    async def awrap_tool_call(self, request, handler):
        tc = request.tool_call
        if tc.get("name") == "propose_fix_pr":
            messages = (request.state or {}).get("messages") if isinstance(request.state, dict) else getattr(request.state, "messages", None)
            for guard in self.guards:
                if why := guard(messages, tc.get("args") or {}):
                    return ToolMessage(content=f"No PR opened: {why}", tool_call_id=tc["id"], name=tc["name"])
        return await handler(request)


def subagent(kit: Kit, extensions: list[Extension]) -> dict:
    from deepagents import FilesystemPermission  # noqa: PLC0415
    from sre_agent.gitops import chart_values  # noqa: PLC0415
    charts = ", ".join(f"{c.name} ({c.dir})" for c in CHARTS.values())
    return {
        "name": NAME,
        "description": ("Use when the root cause is ONE value in a fixable chart's values file. Proposes "
                        f"that change as a PR on the GitOps repo. Fixable charts: {charts}. Give it the "
                        "chart, file path, full key path, old -> new value and where the new value "
                        "comes from, and the evidence. A human approves the PR."),
        "system_prompt": PROMPT.format(steps="".join(e.prompt for e in extensions)),
        "model": kit.model,
        "middleware": [*kit.middleware(int(PROJECT.section("helm_repair").get("calls", 15))), PrGuards(extensions)],
        "tools": [chart_values, validate_fix_tool, *(t for e in extensions for t in e.tools), propose_fix_pr],
        "skills": ["/agent/helm-repair-skills/"],
        # A subagent's permissions REPLACE the parent's: read-only except its scratch drafts.
        "permissions": [FilesystemPermission(operations=["write"], paths=["/drafts/**"], mode="allow"),
                        FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")],
        "interrupt_on": {"propose_fix_pr": {"allowed_decisions": ["approve", "edit", "reject"],
                                            "description": lambda tc, state, rt: describe_fix(tc, state, rt, extensions)}},
    }
