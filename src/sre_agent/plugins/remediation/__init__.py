"""remediation: `remediation-agent`, for fixes one values change cannot make (an app's code, chart
templates, several chart files), made and proven inside an agent-sandbox pod.

The sandbox is only a workshop: one pod per incident thread (claimed from the warm pool, labelled
with the thread id), no GitHub token, no real-cluster credentials (only the throwaway vcluster's).
This module runs in the agent's worker: it reads the change out of the sandbox, checks it, and
opens the PR behind human approval. Like propose_fix_pr, the model chooses the content and this
code chooses where it may go (allow-listed directories of one app).

Settings: calls (model-call cap, default 35), namespace + warmpool (the SandboxWarmPool to claim
from). Needs: agent-sandbox installed, a SandboxTemplate running agent-sandbox's HTTP runtime, a
Role letting the worker's ServiceAccount manage SandboxClaims in `namespace`.
"""
import asyncio
import base64
import logging
import os
import re
import shlex

import httpx
from deepagents.backends.sandbox import BaseSandbox
from langchain.agents.middleware import AgentMiddleware
from langchain.tools import ToolRuntime, tool
from langgraph.config import get_config
from langgraph_sdk import get_client

from sre_agent.github import GITHUB_API, add_reviewers, github_headers
from sre_agent.helm import rendered_changes
from sre_agent.plugins import HideTools, Kit, Plugin, PrGuards
from sre_agent.notify import api_url, post_progress
from sre_agent.project import CHARTS, PROJECT, App

log = logging.getLogger(__name__)

SETTINGS = PROJECT.plugins.get("remediation") or {}   # project.yaml: plugins.remediation
NAMESPACE = SETTINGS.get("namespace", "agent-sandboxes")
WARMPOOL = SETTINGS.get("warmpool", "sre-code")
TTL = 2 * 3600                 # a claim left behind (run abandoned at the approval card) is deleted after this
EXEC_TIMEOUT = 300             # seconds per command unless the agent asks for more (sandboxd caps it)
REPO = "/app/work/repo"        # where the prompt tells the agent to clone the GitOps repo
MAX_FILES, MAX_DIFF_LINES = 10, 400
SCOPE_LABEL = "deepagents.agents.x-k8s.io/thread"   # K8sAgentSandbox.from_labels_scope's label


def thread_id() -> str:
    return str(get_config()["configurable"]["thread_id"])


class ThreadSandbox(BaseSandbox):
    """The current incident thread's sandbox, claimed on first use. The claim carries the thread
    id as a label, so a run resumed by another worker process (after the approval card) finds the
    same pod and the same working copy.

    Gated: no sandbox is claimed for a thread until start_fix(app) cleared it (one remediation per
    app across incidents), except to re-attach to the thread's existing claim after a resume."""

    def __init__(self):
        self._boxes = {}
        self.cleared: set[str] = set()    # threads start_fix let through (this process)

    def _gate(self, tid: str) -> str | None:
        """Why this thread may not use a sandbox yet, or None."""
        if tid in self.cleared or tid in self._boxes:
            return None
        if self._client().list_all_sandboxes(namespace=NAMESPACE, label_selector=f"{SCOPE_LABEL}={tid}"):
            return None                   # resumed run: its sandbox exists already
        return "no sandbox yet: call start_fix(app) first"

    def _client(self):
        from k8s_agent_sandbox import SandboxClient  # noqa: PLC0415 (loads kube config: not at import)
        from k8s_agent_sandbox.models import SandboxInClusterConnectionConfig  # noqa: PLC0415
        # straight to the pod's HTTP runtime (:8888, pod IP from the Sandbox status): no router
        return SandboxClient(connection_config=SandboxInClusterConnectionConfig())

    def box(self, tid: str | None = None):
        tid = tid or thread_id()
        if tid not in self._boxes:
            from deepagents_k8s_agent_sandbox import K8sAgentSandbox  # noqa: PLC0415
            from deepagents_k8s_agent_sandbox.settings import K8sAgentSandboxSettings  # noqa: PLC0415
            settings = K8sAgentSandboxSettings(warmpool=WARMPOOL, namespace=NAMESPACE, shutdown_after_seconds=TTL,
                                               labels={"app.kubernetes.io/managed-by": "sre-agent"})
            self._boxes[tid] = K8sAgentSandbox.from_labels_scope(self._client(), settings, scope={"thread": tid})
        return self._boxes[tid]

    @property
    def id(self) -> str:
        return f"{NAMESPACE}/thread-{thread_id()}"

    def execute(self, command: str, *, timeout: int | None = None):
        if why := self._gate(thread_id()):
            from deepagents.backends.protocol import ExecuteResponse  # noqa: PLC0415
            return ExecuteResponse(output=f"ERROR: {why}", exit_code=1, truncated=False)
        return self.box().execute(command, timeout=timeout or EXEC_TIMEOUT)

    def upload_files(self, files):
        if why := self._gate(thread_id()):
            from deepagents.backends.protocol import FileUploadResponse  # noqa: PLC0415
            return [FileUploadResponse(path=p, error=why) for p, _ in files]
        return self.box().upload_files(files)

    def download_files(self, paths):
        if why := self._gate(thread_id()):
            from deepagents.backends.protocol import FileDownloadResponse  # noqa: PLC0415
            return [FileDownloadResponse(path=p, content=None, error=why) for p in paths]
        return self.box().download_files(paths)

    def release(self, tid: str) -> None:
        """Delete the thread's claim(s); the controller deletes the pod and its workspace."""
        self._boxes.pop(tid, None)
        self.cleared.discard(tid)
        client = self._client()
        for claim in client.list_all_sandboxes(namespace=NAMESPACE, label_selector=f"{SCOPE_LABEL}={tid}"):
            client.delete_sandbox(claim, namespace=NAMESPACE)


SANDBOX = ThreadSandbox()


class ReleaseSandbox(AgentMiddleware):
    """When remediation-agent finishes (PR opened, rejected, or gave up), free its sandbox. A run
    paused at the approval card does not finish, so the sandbox stays for the approval."""

    async def aafter_agent(self, state, runtime):
        tid = thread_id()
        try:
            await get_client(url=api_url()).threads.update(tid, metadata={"fixing_app": None})
        except Exception:  # noqa: BLE001 - only a hint for other incidents; status covers the rest
            log.warning("could not clear fixing_app on %s", tid, exc_info=True)
        try:
            await asyncio.to_thread(SANDBOX.release, tid)
        except Exception:  # noqa: BLE001 (TTL deletes it anyway)
            log.warning("could not release the sandbox of thread %s", tid, exc_info=True)


# --- progress lines in the incident's thread (Slack, if that plugin is on) ---

CHECK_ICONS = {"READY": ":white_check_mark:", "FAILED": ":x:", "INVALID": ":warning:", "DUPLICATE": ":repeat:"}
HELM_INSTALL = re.compile(r"\bhelm\s+(upgrade\s+--install|install)\b")


def check_summary(text: str) -> str | None:
    """check_change's answer as one short progress message: verdict, files and checks, no diff."""
    head, _, rest = (text or "").partition("\n")
    verdict = head.split(" ", 1)[0].rstrip(":")
    if verdict not in CHECK_ICONS:
        return None
    body = rest.split("\nDiff:", 1)[0].strip()
    return f"{CHECK_ICONS[verdict]} *Sandbox check:* {head}" + (f"\n```\n{body[:1500]}\n```" if body else "")


def install_summary(command: str, output: str) -> str | None:
    """A `helm install` into the vcluster from the sandbox (chart changes): its result, short."""
    if not HELM_INSTALL.search(command or ""):
        return None
    m = re.search(r"\[Command (succeeded|failed) with exit code (\d+)\]", output or "")
    ok = m is not None and m.group(1) == "succeeded"
    tail = "\n".join((output or "").strip().splitlines()[-8:])[:1200]
    return (f"{':white_check_mark:' if ok else ':x:'} *vcluster install from the sandbox:* "
            f"{'PASSED' if ok else 'FAILED'}\n```\n{tail}\n```")


class Progress(AgentMiddleware):
    """What the remediation-agent is doing, in the incident's thread: it started in a sandbox, each
    check_change verdict (files, tests, schema), each vcluster install. The approval card follows."""

    async def abefore_agent(self, state, runtime):
        await post_progress(thread_id(), ":hammer_and_wrench: *remediation-agent* is working in a sandbox: "
                                         "clone the repo, reproduce the failure with a test, fix it, check it.")

    async def awrap_tool_call(self, request, handler):
        msg = await handler(request)
        tc = request.tool_call
        content = getattr(msg, "content", "")
        content = content if isinstance(content, str) else str(content)
        if tc.get("name") == "check_change":
            text = check_summary(content)
        elif tc.get("name") == "execute":
            text = install_summary((tc.get("args") or {}).get("command", ""), content)
        else:
            text = None
        if text:
            await post_progress(thread_id(), text)
        return msg


# --- reading and checking the change (pure helpers take the box, so tests use a local shell) ---

def allowed_dirs(app: str) -> list[str]:
    """The app's chart, and its source code if the GitOps repo has it (project.yaml `source`)."""
    c = CHARTS[app]
    return [f"{c.dir}/"] + ([f"{c.source}/"] if c.source else [])


def _run(box, command: str) -> str:
    r = box.execute(command)
    if r.exit_code != 0:
        raise ValueError(f"`{command[:80]}` failed ({r.exit_code}): {r.output.strip()[-600:]}")
    return r.output


def stage(box, repo: str | None = None) -> None:
    """`git add -A` of the working copy, never staging test caches (they are never part of a fix)."""
    q = shlex.quote(repo or REPO)
    _run(box, f"grep -qx '__pycache__/' {q}/.git/info/exclude 2>/dev/null || "
              f"printf '__pycache__/\\n*.pyc\\n.pytest_cache/\\n' >> {q}/.git/info/exclude; git -C {q} add -A")


def snapshot(box, repo: str | None = None) -> dict:
    """The working copy's change vs its checkout: files, patch, a change id over the patch."""
    repo = repo or REPO
    q = shlex.quote(repo)
    r = box.execute(f"test -d {q}/.git")
    if r.exit_code != 0:
        raise ValueError(f"no git checkout at {repo}: clone the repo there first")
    stage(box, repo)
    names = _run(box, f"git -C {q} diff --cached --name-status --no-renames")
    files = [tuple(line.split("\t", 1)) for line in names.splitlines() if "\t" in line]
    return {
        "files": files,  # [(status A/M/D, path)]
        "base": _run(box, f"git -C {q} rev-parse HEAD").strip(),
        "patch": _run(box, f"git -C {q} diff --cached"),
        "change_id": _run(box, f"git -C {q} diff --cached | sha256sum").split()[0][:12],
    }


def path_problem(app: str, files: list[tuple[str, str]]) -> str | None:
    dirs = allowed_dirs(app)
    if not files:
        return f"no changes in {REPO} (edit the files there first)"
    if len(files) > MAX_FILES:
        return f"{len(files)} files changed; at most {MAX_FILES} per fix"
    for _status, path in files:
        if ".." in path or not any(path.startswith(d) for d in dirs):
            return f"{path} is outside what a {app} fix may change ({', '.join(dirs)})"
    return None


def run_checks(box, app: str, paths: list[str], repo: str | None = None) -> tuple[bool, list[str]]:
    """Deterministic gates, run in the sandbox: the app's tests if its code changed, the rendered
    chart against the Kubernetes schemas if the chart changed."""
    repo, lines, ok = repo or REPO, [], True
    source = CHARTS[app].source
    if source and any(p.startswith(f"{source}/") for p in paths):
        d = shlex.quote(f"{repo}/{source}")
        r = box.execute(f"cd {d} && pip install -q -r requirements.txt >/dev/null 2>&1; "
                        f"python -m pytest -q >/tmp/pytest.log 2>&1; rc=$?; tail -15 /tmp/pytest.log; exit $rc")
        ok &= r.exit_code == 0
        last = r.output.strip().splitlines()[-1] if r.output.strip() else "no output"
        lines.append(f"{'PASS' if r.exit_code == 0 else 'FAIL'} tests {source}: {last}")
        if r.exit_code:
            lines.append(r.output.strip()[-1500:])
    chart_dir, ns = CHARTS[app].dir, CHARTS[app].namespace
    if any(p.startswith(f"{chart_dir}/") for p in paths):
        c = shlex.quote(f"{repo}/{chart_dir}")
        r = box.execute(f"helm template {app} {c} -n {ns} >/tmp/rendered.yaml 2>/tmp/helm.log || "
                        f"{{ cat /tmp/helm.log; exit 1; }}; kubeconform -strict -summary -ignore-missing-schemas /tmp/rendered.yaml")
        ok &= r.exit_code == 0
        lines.append(f"{'PASS' if r.exit_code == 0 else 'FAIL'} helm template + kubeconform {chart_dir}: "
                     + r.output.strip()[-700:])
    return ok, lines


def read_files(box, files: list[tuple[str, str]], repo: str | None = None) -> dict[str, str | None]:
    """path -> new content (None = deleted)."""
    repo = repo or REPO
    out = {p: None for s, p in files if s == "D"}
    want = [p for s, p in files if s != "D"]
    for p, resp in zip(want, box.download_files([f"{repo}/{p}" for p in want]), strict=True):
        if resp.error or resp.content is None:
            raise ValueError(f"cannot read {p} from the sandbox: {resp.error}")
        try:
            out[p] = resp.content.decode()
        except UnicodeDecodeError:
            raise ValueError(f"{p} is not a text file; binary changes are not allowed") from None
    return out


def check_text(box, app: str) -> tuple[str, dict]:
    """check_change's whole answer (also what the approval card shows), and the snapshot."""
    snap = snapshot(box)
    if why := path_problem(app, snap["files"]):
        return f"INVALID: {why}", snap
    patch_lines = snap["patch"].splitlines()
    if len(patch_lines) > MAX_DIFF_LINES:
        return f"INVALID: the diff has {len(patch_lines)} lines; at most {MAX_DIFF_LINES}. Make a smaller change.", snap
    paths = [p for _s, p in snap["files"]]
    ok, checks = run_checks(box, app, paths)
    rendered = ""
    if any(p.startswith(CHARTS[app].dir + "/") for p in paths):
        charts = {p: c for p, c in read_files(box, snap["files"]).items() if p.startswith(CHARTS[app].dir + "/")}
        try:
            rendered = "\nRendered Kubernetes change (helm template):\n```diff\n" + rendered_changes(app, charts) + "\n```"
        except ValueError as e:
            ok, rendered = False, f"\nFAIL rendered change: {e}"
    head = (f"READY (change {snap['change_id']})" if ok else f"FAILED (change {snap['change_id']}): fix it and check again")
    return (f"{head}\nFiles: {', '.join(f'{s} {p}' for s, p in snap['files'])}\nChecks:\n" + "\n".join(checks)
            + f"\nDiff:\n```diff\n{snap['patch'].strip()}\n```" + rendered), snap


def last_check(messages) -> str | None:
    """The latest check_change answer in this agent's message history."""
    for m in reversed(messages or []):
        name = getattr(m, "name", None) or (m.get("name") if isinstance(m, dict) else None)
        if name == "check_change":
            content = getattr(m, "content", None) or (m.get("content") if isinstance(m, dict) else "")
            return content if isinstance(content, str) else str(content)
    return None


def checked_id(text: str | None) -> str | None:
    m = re.match(r"READY \(change ([0-9a-f]{12})\)", text or "")
    return m.group(1) if m else None


def last_install(messages) -> str | None:
    """The card line for the agent's last `helm install` into the vcluster from the sandbox, if any."""
    calls = {}
    for m in messages or []:
        for tc in (getattr(m, "tool_calls", None) or (m.get("tool_calls") if isinstance(m, dict) else None) or []):
            if tc.get("name") == "execute" and HELM_INSTALL.search((tc.get("args") or {}).get("command", "")):
                calls[tc.get("id")] = tc["args"]["command"]
    for m in reversed(messages or []):
        cid = getattr(m, "tool_call_id", None) or (m.get("tool_call_id") if isinstance(m, dict) else None)
        if cid in calls:
            content = getattr(m, "content", None) or (m.get("content") if isinstance(m, dict) else "")
            summary = install_summary(calls[cid], content if isinstance(content, str) else str(content))
            return summary.split("\n", 1)[0] if summary else None
    return None


def describe_change(tool_call, state, runtime, extensions: list = ()) -> str:
    """HITL description: the plugins' card lines, the last vcluster install, then the last
    check_change result (diff, test and schema results), so what the human approves is the checked
    change, not the model's summary. No sandbox calls here."""
    a = tool_call["args"]
    messages = (state or {}).get("messages")
    text = last_check(messages)
    status = text if checked_id(text) else ("NOT CHECKED: the tool will refuse; ask for check_change first."
                                           if text is None else f"CHECKS DID NOT PASS (the tool will refuse):\n{text}")
    lines = [e.card_line(messages, a) for e in extensions if e.card_line] + [last_install(messages)]
    head = "".join(f"{line}\n" for line in lines if line)
    return f"{head}{chr(10) if head else ''}Open a PR on {PROJECT.gitops_repo}: {a.get('title', '')}\n\n{status}"


# --- GitHub side ---

async def conflicts(gh: httpx.AsyncClient, base: str, paths: list[str]) -> str | None:
    """Why opening this PR would be stale or a duplicate, or None."""
    cmp = (await gh.get(f"/compare/{base}...main")).raise_for_status().json()
    moved = sorted({f["filename"] for f in cmp.get("files", [])} & set(paths))
    if moved:
        return f"main changed {', '.join(moved)} after the sandbox checkout ({base[:7]}): stale"
    for pr in (await gh.get("/pulls", params={"state": "open", "base": "main"})).raise_for_status().json():
        if pr["head"]["ref"].startswith("sre-agent/"):
            files = (await gh.get(f"/pulls/{pr['number']}/files")).raise_for_status().json()
            if same := sorted({f["filename"] for f in files} & set(paths)):
                return f"PR #{pr['number']} already open for {', '.join(same)}: {pr['html_url']}"
    return None


@tool
async def check_change(app: App) -> str:
    """Check the change you made in the sandbox working copy (/app/work/repo) BEFORE proposing it:
    the changed files must stay inside this app's source directory or chart; the app's tests run
    if its code changed; the chart is rendered and schema-checked if it changed; and an open PR for
    the same files makes it a DUPLICATE. Returns READY (with the diff and results) or what failed.
    Call it again after every edit; propose_change_pr only accepts the change last checked READY."""
    try:
        text, snap = await asyncio.to_thread(check_text, SANDBOX, app)
    except ValueError as e:
        return f"INVALID: {e}"
    if checked_id(text):
        if other := await pending_change_for(app, thread_id()):
            return (f"DUPLICATE: incident {other} already has a {app} change waiting for human approval. "
                    f"Do NOT call propose_change_pr; report that incident as your result.")
        try:
            async with httpx.AsyncClient(base_url=f"{GITHUB_API}/repos/{PROJECT.gitops_repo}",
                                         headers=github_headers(), timeout=30) as gh:
                if why := await conflicts(gh, snap["base"], [p for _s, p in snap["files"]]):
                    return f"DUPLICATE: {why}. Do NOT call propose_change_pr; report this as your result."
        except Exception:  # noqa: BLE001 (propose_change_pr checks again after approval)
            log.warning("duplicate check failed", exc_info=True)
    return text


@tool
async def propose_change_pr(app: App, title: str, body: str, runtime: ToolRuntime) -> str:
    """Open a pull request on the GitOps repo with the change in your sandbox working copy
    (/app/work/repo): exactly the change check_change last reported READY. A human approves this
    call before it runs. title: `fix(<app>): <what>`; body: the PR template from your skill.
    Returns the PR URL."""
    checked = checked_id(last_check((runtime.state or {}).get("messages")))
    if not checked:
        return "ERROR: no READY check_change result. Run check_change first. No PR was opened."
    try:
        snap = await asyncio.to_thread(snapshot, SANDBOX)
        if snap["change_id"] != checked:
            return "ERROR: the working copy changed after check_change. Run check_change again. No PR was opened."
        if why := path_problem(app, snap["files"]):
            return f"ERROR: {why}. No PR was opened."
        contents = await asyncio.to_thread(read_files, SANDBOX, snap["files"])
    except ValueError as e:
        return f"ERROR: {e}. No PR was opened."
    tid = thread_id()
    repo, branch = PROJECT.gitops_repo, f"sre-agent/{app}-{change_kind(app, list(contents))}-{tid.replace('-', '')[:8]}"
    code_only = change_kind(app, list(contents)) == "code"   # chart untouched: the image tag was not bumped
    if code_only:
        body += (f"\n\n## After merge\nThe running image does not change by itself: build it with "
                 f"`scripts/build-image.sh {app}` and set the printed tag as `image.tag` in "
                 f"`{CHARTS[app].dir}/values.yaml`.")
    body = f"{body}\n\nGenerated by sre-agent (remediation-agent), thread {tid}."
    owner = repo.split("/")[0]
    async with httpx.AsyncClient(base_url=f"{GITHUB_API}/repos/{repo}", headers=github_headers(), timeout=30) as gh:
        if why := await conflicts(gh, snap["base"], list(contents)):
            return f"No PR opened: {why}. Report the existing fix or the stale change instead."
        main_sha = (await gh.get("/git/ref/heads/main")).raise_for_status().json()["object"]["sha"]
        r = await gh.post("/git/refs", json={"ref": f"refs/heads/{branch}", "sha": main_sha})
        if r.status_code == 422:  # branch exists: a retry of this thread's proposal
            prs = (await gh.get("/pulls", params={"head": f"{owner}:{branch}", "state": "all"})).raise_for_status().json()
            if prs:
                return f"PR already exists: {prs[0]['html_url']}"
        else:
            r.raise_for_status()
        for path, content in contents.items():
            cur = await gh.get(f"/contents/{path}", params={"ref": branch})
            sha = cur.json()["sha"] if cur.status_code == 200 else None
            if content is None:
                if sha:
                    (await gh.request("DELETE", f"/contents/{path}", json={
                        "message": f"{title}: delete {path}", "branch": branch, "sha": sha})).raise_for_status()
                continue
            (await gh.put(f"/contents/{path}", json={
                "message": f"{title}: {path}", "branch": branch,
                "content": base64.b64encode(content.encode()).decode(), **({"sha": sha} if sha else {}),
            })).raise_for_status()
        pr = (await gh.post("/pulls", json={"title": title, "head": branch, "base": "main", "body": body})).raise_for_status().json()
        who = await add_reviewers(gh, pr)
    return f"PR opened: {pr['html_url']}{who}"


def change_kind(app: str, paths: list[str]) -> str:
    """For the branch name: code (only the app's source), chart (only its chart), or change (both)."""
    source = CHARTS[app].source
    code = bool(source) and any(p.startswith(f"{source}/") for p in paths)
    chart = any(p.startswith(f"{CHARTS[app].dir}/") for p in paths)
    return "change" if code and chart else ("code" if code else "chart")


def first_holder(own: dict, others: list[dict]) -> dict | None:
    """Of the incidents working on the same app, the one that keeps it: the oldest. None = us."""
    live = [t for t in others if t["thread_id"] != own["thread_id"] and t.get("status") in ("busy", "interrupted")]
    older = [t for t in live if (t.get("created_at"), t["thread_id"]) < (own.get("created_at"), own["thread_id"])]
    return min(older, key=lambda t: (t.get("created_at"), t["thread_id"])) if older else None


@tool
async def start_fix(app: App) -> str:
    """Call FIRST, before any command or file in the sandbox. One fault often raises several alerts
    (incidents); only one incident at a time may fix an app. Returns GO (your sandbox is unlocked)
    or DUPLICATE (another incident is already fixing this app, or has its fix waiting for approval:
    stop, and return that incident as your result)."""
    tid = thread_id()
    client = get_client(url=api_url())
    try:
        # ponytail: mark-then-check with "oldest incident wins"; two runs in the same second can both
        # see each other and both yield to the older one, which is the right outcome.
        await client.threads.update(tid, metadata={"fixing_app": app})
        own = await client.threads.get(tid)
        others = await client.threads.search(metadata={"fixing_app": app}, limit=20)
        if holder := first_holder(own, others):
            await client.threads.update(tid, metadata={"fixing_app": None})
            slack = (holder.get("metadata") or {}).get("slack_ts")
            await post_progress(tid, f":repeat: Already being fixed in incident `{holder['thread_id']}`"
                                     + (f" (its Slack thread started at ts {slack})" if slack else "")
                                     + ": no second fix from this incident.")
            return (f"DUPLICATE: incident {holder['thread_id']} ({holder.get('status')}) is already fixing {app}. "
                    f"Do not change anything; report that incident as your result.")
    except Exception:  # noqa: BLE001 - fail open: check_change and the PR tool still catch duplicates
        log.warning("start_fix lookup failed for %s", app, exc_info=True)
    SANDBOX.cleared.add(tid)
    return f"GO: you own the fix for {app}. Your sandbox is unlocked."


async def pending_change_for(app: str, own: str) -> str | None:
    """Another incident whose remediation for the same app waits for approval (one fault, many alerts)."""
    try:
        for t in await get_client(url=api_url()).threads.search(status="interrupted", limit=50):
            if t["thread_id"] == own:
                continue
            for items in (t.get("interrupts") or {}).values():
                for it in items:
                    for req in (it.get("value") or {}).get("action_requests", []):
                        if req.get("name") == "propose_change_pr" and req.get("args", {}).get("app") == app:
                            return t["thread_id"]
    except Exception:  # noqa: BLE001
        log.warning("pending-change lookup failed", exc_info=True)
    return None


PROMPT = (
    "You make and prove a fix that a single Helm values change cannot: an app's code, chart "
    "templates, or several chart files. You work in your own sandbox: `execute` runs shell "
    "commands there (working directory /app/work) and the file tools read and edit its files. "
    "First call start_fix(app): on DUPLICATE stop and return that incident as your result. Then "
    "start with `git clone -q --depth 1 https://github.com/{repo}.git repo`, then follow your skill: "
    "code-fix-pr for app code, chart-change-pr for charts. Reproduce the failure first, keep the "
    "change minimal, and call check_change(app) until it is READY before propose_change_pr. If "
    "check_change returns DUPLICATE, do not propose: return the existing fix. The checks of "
    "check_change and propose_change_pr are rules: when one asks for a change (e.g. an image tag), "
    "make it, even if the task description said to touch fewer files; never stop with a working fix "
    "and no PR over such a detail. Return the PR URL, or the reason no PR was opened."
)


NAME = "remediation-agent"


def build_agent(kit: Kit, calls: int, sandbox=None):
    """Its own deep agent (a subagent spec cannot have its own backend): the default backend is the
    thread's sandbox pod, so `execute` and the file tools work there; skills come from the Store.
    No `task` tool: a general-purpose sub-subagent on the same sandbox is cost without benefit."""
    from deepagents import FilesystemPermission, create_deep_agent  # noqa: PLC0415
    from deepagents.backends import CompositeBackend, StoreBackend  # noqa: PLC0415
    extensions = kit.extensions.get(NAME, [])   # e.g. image_build: build_image + its step, card line, PR guard
    return create_deep_agent(
        model=kit.model,
        name=NAME,
        tools=[start_fix, *(t for e in extensions for t in e.tools), check_change, propose_change_pr],
        system_prompt=PROMPT.format(repo=PROJECT.gitops_repo) + "".join(e.prompt for e in extensions),
        skills=["/agent/remediation-skills/"],
        middleware=[*kit.middleware(calls), HideTools({"task"}), Progress(),
                    PrGuards("propose_change_pr", extensions, check_tool="check_change"),
                    ReleaseSandbox()],
        backend=CompositeBackend(default=sandbox or SANDBOX,
                                 routes={"/agent/": StoreBackend(namespace=lambda _rt: kit.context_ns)}),
        permissions=[FilesystemPermission(operations=["write"], paths=["/agent/**"], mode="deny")],
        interrupt_on={"propose_change_pr": {"allowed_decisions": ["approve", "edit", "reject"],
                                            "description": lambda tc, state, rt: describe_change(tc, state, rt, extensions)}},
    )


def plugin(project_, settings: dict) -> Plugin:
    apps = ", ".join(c.name + (f" (code: {c.source})" if c.source else "") for c in project_.charts.values())

    def subagent(kit: Kit) -> dict:
        return {
            "name": NAME,
            "description": ("Use when one values change cannot fix it: a bug in an app's code, a chart "
                            "template, several chart files, or a chart upgrade, of a fixable chart "
                            f"({apps}). Works in a sandbox pod: reproduces the failure, fixes it, runs "
                            "the tests and opens a PR after human approval. Give it the app, the evidence "
                            "(error/stack trace lines, failing endpoint or rendered field), the suspect "
                            "commit and files." + "".join(e.description for e in kit.extensions.get(NAME, []))),
            "runnable": build_agent(kit, settings.get("calls", 35)),
        }

    return Plugin(name="remediation", subagents=[subagent])
