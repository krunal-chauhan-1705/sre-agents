"""sre_agent: diagnoses Alertmanager alerts and proposes the fix as a PR on sre-gitops (behind
human approval) through one of two subagents: helm-repair-agent (one Helm values change) or
remediation-agent (app code / chart templates / several files, worked out in a sandbox pod).

Served by the LangGraph Agent Server. AGENTS.md and skills ship in the image (context/)
and are upserted into the Store at startup, so the agent reads them through StoreBackend.
"""
import asyncio
import os
import pathlib
from typing import Literal

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend, StoreBackend
from deepagents.backends.utils import create_file_data
import logging

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_core.runnables import RunnableConfig
from langgraph.config import get_config
from langchain_openai import ChatOpenAI
from langgraph_sdk.runtime import ServerRuntime
from pydantic import BaseModel, Field

from sre_agent.mcp import load_tools
from sre_agent.remediation import SANDBOX, ReleaseSandbox, check_change, describe_change, propose_change_pr
from sre_agent.tools import GITOPS_DIR, chart_values, describe_fix, propose_fix_pr, recent_changes, validate_fix_tool
from sre_agent.vcluster_test import post_progress, test_in_vcluster

log = logging.getLogger(__name__)
CONTEXT_NS = ("sre_agent", "context")
MEMORY_NS = ("sre_agent", "memories")
CONTEXT_DIR = pathlib.Path(__file__).parent / "context"


class GitSyncBackend(FilesystemBackend):
    """Read-only view of the git-sync checkout whose root follows git-sync's `main` symlink.

    FilesystemBackend resolves its root once (`self.cwd`). Rooted at the symlink it would pin
    the first commit; rooted at the volume it returns resolved `.worktrees/<sha>/` paths that
    go stale on the next sync. Re-resolving per call keeps paths `/charts/...` and current.
    """

    # ponytail: overrides the backend's `cwd` attribute (deepagents 0.7.39). Covered by
    # test_gitops_mount_follows_git_sync_symlink_swaps; re-check on deepagents upgrades.
    @property
    def cwd(self):
        return GITOPS_DIR.resolve()

    @cwd.setter
    def cwd(self, _value):
        pass


class FixProposal(BaseModel):
    app: Literal["pulsar", "voyager", "grafana", "loki", "prometheus", "fluent-bit"]
    file_path: str
    change: str = Field(description='one line, e.g. "faultInjection.failEvery: 3 -> 0"')


class DiagnosisResult(BaseModel):
    """Your final answer. Give it exactly once, as soon as the evidence supports one root cause
    (or answers the person's question). Giving it ends the run."""

    summary: str = Field(description="1-2 sentences")
    root_cause: str
    confidence: Literal["low", "medium", "high"]
    evidence: list[str] = Field(description="each item cites its source: tool + query/resource")
    affected: list[str] = Field(description='e.g. "default/deployment/pulsar"')
    suspected_change: str | None = Field(description="commit sha + file, if found")
    fix: FixProposal | None
    pr_url: str | None = Field(description="ONLY the PR URL a fix subagent returned (propose_fix_pr / propose_change_pr), else null")


SYSTEM_PROMPT = (
    "You are sre_agent, the first responder for a Kubernetes cluster managed by ArgoCD from the "
    "sre-gitops repo. Follow your AGENTS.md memory: an alert gets the full workflow, a question "
    "from a person gets a direct answer with as few tool calls as possible."
)

MODEL_CALL_DEADLINE = 120  # seconds for one whole model call, streaming included
# Cost cap: model calls per run. A scenario takes ~15-25 main calls and ~5 helm-repair-agent calls; a
# run that hits the cap ends without a diagnosis (Slack says so) instead of looping on paid tokens.
# A sandbox fix (clone, reproduce, fix, test) needs more turns.
MAIN_CALL_LIMIT, FIX_CALL_LIMIT, REMEDIATION_CALL_LIMIT = 40, 15, 35
FIX_AGENTS = ("helm-repair-agent", "remediation-agent")


class ModelDeadline(AgentMiddleware):
    """Caps each model call's wall-clock time, then retries once.

    ChatOpenAI's `timeout` is httpx's per-read timeout: it resets on every byte, so a free-model
    stream that stays open without finishing hung a run until BG_JOB_TIMEOUT (15 min).
    """

    async def awrap_model_call(self, request, handler):
        try:
            return await asyncio.wait_for(handler(request), MODEL_CALL_DEADLINE)
        except TimeoutError:
            return await asyncio.wait_for(handler(request), MODEL_CALL_DEADLINE)


class Fallback(AgentMiddleware):
    """On a primary-model failure, log why and retry the call on the fallback model.

    Not for 400/401/403/404: a bad request, key or model name is a config error that another model hides
    (a 401 from Anthropic once surfaced only as the free fallback's 429).
    """

    def __init__(self, model):
        super().__init__()
        self.model = model

    async def awrap_model_call(self, request, handler):
        try:
            return await handler(request)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "status_code", None) in (400, 401, 403, 404):
                raise
            log.warning("primary model failed, using fallback: %s: %s", type(e).__name__, str(e)[:300])
            return await handler(request.override(model=self.model))


class AnnounceDiagnosis(AgentMiddleware):
    """When the main agent hands a fix to a fix subagent, post its diagnosis (root cause, evidence,
    change) to the incident's Slack thread first, so the SRE team reads it before the tests and
    the approval card."""

    async def awrap_tool_call(self, request, handler):
        tc = request.tool_call
        agent = (tc.get("args") or {}).get("subagent_type")
        if tc.get("name") == "task" and agent in FIX_AGENTS:
            thread_id = str(get_config()["configurable"]["thread_id"])
            text = (tc["args"].get("description") or "")[:2800]
            await post_progress(thread_id, f":mag: *Diagnosis* (handing the fix to {agent})\n{text}", mark="diag_posted")
        return await handler(request)


class PlainToolText(AgentMiddleware):
    """MCP tools return content blocks ([{"type": "text", "text": ...}]); Agent Chat UI renders
    those as "[object Object]". Store text-only results as one plain string instead."""

    async def awrap_tool_call(self, request, handler):
        msg = await handler(request)
        content = getattr(msg, "content", None)
        if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
            msg.content = "\n".join(b["text"] for b in content)
        return msg

HELM_REPAIR_PROMPT = (
    "You turn a finished diagnosis into ONE minimal Helm values change. Follow your helm-fix-pr "
    "skill: read the current file under /gitops/, draft the change in /drafts/, check it with "
    "validate_fix until it is VALID, then install it in the throwaway vcluster with test_in_vcluster "
    "(same arguments), and only then propose it with propose_fix_pr. If the test FAILED, fix the "
    "draft and validate + test again (at most 2 more times), or report that no working fix was "
    "found. If validate_fix returns "
    "DUPLICATE, another incident already fixed or is fixing this file: do not propose; return the "
    "existing fix (PR link or incident) as your result. Change only the keys "
    "the fix needs. Return the PR URL, or the reason no PR was opened."
)

REMEDIATION_PROMPT = (
    "You make and prove a fix that a single Helm values change cannot: app code under src/<app>/, "
    "chart templates, or several chart files. You work in your own sandbox: `execute` runs shell "
    "commands there (working directory /app/work) and the file tools read and edit its files. "
    "Start with `git clone -q --depth 1 https://github.com/{repo}.git repo`, then follow your skill: "
    "code-fix-pr for app code, chart-change-pr for charts. Reproduce the failure first, keep the "
    "change minimal, and call check_change(app) until it is READY before propose_change_pr. If "
    "check_change returns DUPLICATE, do not propose: return the existing fix. Return the PR URL, or "
    "the reason no PR was opened."
)


def context_files() -> dict[str, str]:
    """Store key -> content. Keys are relative to /agent/ (the route prefix is stripped)."""
    return {"/" + f.relative_to(CONTEXT_DIR).as_posix(): f.read_text() for f in sorted(CONTEXT_DIR.rglob("*.md"))}


def chat_model(name: str):
    """claude-* goes to the Anthropic API (ANTHROPIC_API_KEY); anything else to OpenRouter."""
    if name.startswith("claude-"):
        m = ChatAnthropic(model=name, effort=os.environ.get("MODEL_EFFORT", "medium"),
                          max_tokens=16000, timeout=120, max_retries=2)
        # Native structured output (output_config.format): the final answer is constrained JSON
        # and tool_choice stays auto, so the model can think. With ToolStrategy langchain forces
        # tool_choice=any on every call, and a forced call skips thinking on Claude.
        # ponytail: langchain's profile for claude-haiku-5-5 says structured_output=False (stale).
        m.profile = {**(m.profile or {}), "structured_output": True}
        return m
    return ChatOpenAI(model=name, api_key=os.environ["OPENROUTER_API_KEY"],
                      base_url="https://openrouter.ai/api/v1", timeout=120, max_retries=2)


def build_remediation_agent(model, fallback: list, sandbox=SANDBOX):
    """Its own deep agent (a subagent spec cannot have its own backend): the default backend is
    the thread's sandbox pod, so `execute` and the file tools work there; skills come from the Store."""
    repo = os.environ.get("GITOPS_REPO", "krunal-chauhan-1705/sre-gitops")
    return create_deep_agent(
        model=model,
        name="remediation-agent",
        tools=[check_change, propose_change_pr],
        system_prompt=REMEDIATION_PROMPT.format(repo=repo),
        skills=["/agent/remediation-skills/"],
        middleware=[ModelCallLimitMiddleware(run_limit=REMEDIATION_CALL_LIMIT), *fallback, ModelDeadline(),
                    ReleaseSandbox()],
        backend=CompositeBackend(default=sandbox,
                                 routes={"/agent/": StoreBackend(namespace=lambda _rt: CONTEXT_NS)}),
        permissions=[FilesystemPermission(operations=["write"], paths=["/agent/**"], mode="deny")],
        interrupt_on={"propose_change_pr": {"allowed_decisions": ["approve", "edit", "reject"],
                                            "description": describe_change}},
    )


def build_agent(model, fix_model, tools: list, fallbacks: list = (), sandbox=SANDBOX):
    """Pure wiring, no I/O: unit-tested with a fake model."""
    fallback = [Fallback(fallbacks[0])] if fallbacks else []  # ponytail: first fallback only
    readonly_repo = [FilesystemPermission(operations=["write"], paths=["/agent/**", "/gitops/**"], mode="deny")]
    return create_deep_agent(
        model=model,
        tools=[*tools, recent_changes, chart_values],
        system_prompt=SYSTEM_PROMPT,
        memory=["/agent/AGENTS.md"],
        skills=["/agent/skills/"],
        # Raw schema: langchain picks per call, native for Claude (profile above), tool-call for
        # models without native support (the OpenRouter fallback).
        response_format=DiagnosisResult,
        # Outermost first: the call cap, then fallback (each model gets its own deadline).
        middleware=[ModelCallLimitMiddleware(run_limit=MAIN_CALL_LIMIT), *fallback, ModelDeadline(), AnnounceDiagnosis(), PlainToolText()],
        backend=CompositeBackend(
            default=StateBackend(),
            routes={
                "/agent/": StoreBackend(namespace=lambda _rt: CONTEXT_NS),
                "/memories/": StoreBackend(namespace=lambda _rt: MEMORY_NS),
                # sre-gitops main, mounted read-only by the git-sync sidecar (see GitSyncBackend).
                "/gitops/": GitSyncBackend(root_dir=GITOPS_DIR, virtual_mode=True),
            },
        ),
        permissions=readonly_repo,
        subagents=[{
            "name": "helm-repair-agent",
            "description": ("Proposes ONE Helm values change as a PR on sre-gitops once the root cause "
                            "is a value in one of the fixable charts: pulsar, voyager (charts/apps/) or "
                            "grafana, loki, prometheus, fluent-bit (charts/infra/). Give it the chart, "
                            "file, the exact key path and old -> new value, and the evidence. A human "
                            "approves the PR."),
            "system_prompt": HELM_REPAIR_PROMPT,
            "model": fix_model,
            "middleware": [ModelCallLimitMiddleware(run_limit=FIX_CALL_LIMIT), *fallback, ModelDeadline()],
            "tools": [chart_values, validate_fix_tool, test_in_vcluster, propose_fix_pr],
            "skills": ["/agent/fix-skills/"],
            # A subagent's permissions REPLACE the parent's (docs): read-only except its
            # scratch drafts (thread state). First matching rule wins.
            "permissions": [FilesystemPermission(operations=["write"], paths=["/drafts/**"], mode="allow"),
                            FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")],
            "interrupt_on": {"propose_fix_pr": {"allowed_decisions": ["approve", "edit", "reject"],
                                                "description": describe_fix}},
        }, {
            "name": "remediation-agent",
            "description": ("Fixes what one values change cannot, in a sandbox pod: a bug in an app's "
                            "code (src/<app>/: pulsar, voyager), a chart template, or several chart "
                            "files of a fixable chart. It reproduces the failure, fixes it, runs the "
                            "tests and opens a PR after human approval. Give it the app, the evidence "
                            "(error/stack trace lines, failing endpoint), the suspect commit and files."),
            "runnable": build_remediation_agent(fix_model, fallback, sandbox),
        }],
    )


_graph = None


async def make_graph(config: RunnableConfig, runtime: ServerRuntime):
    """Graph factory; the server calls it per run, so build once per process."""
    global _graph
    if _graph is None:
        files = await asyncio.to_thread(context_files)
        for key, content in files.items():
            await runtime.store.aput(CONTEXT_NS, key, create_file_data(content))
        for item in await runtime.store.asearch(CONTEXT_NS, limit=1000):  # drop files removed from the image
            if item.key not in files:
                await runtime.store.adelete(CONTEXT_NS, item.key)
        model = os.environ["MODEL"]
        fallbacks = [chat_model(m) for m in os.environ.get("MODEL_FALLBACKS", "").split(",") if m]
        _graph = build_agent(chat_model(model), chat_model(os.environ.get("FIX_MODEL") or model),
                             await load_tools(), fallbacks)
    return _graph
