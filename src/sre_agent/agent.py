"""The core harness: one Deep Agents graph for any project.

Core (every SRE agent): the main agent (sre_agent) diagnoses alerts and questions with the
observability tools (observability.py) and the GitOps repo (gitops.py), and hands a values fix to
helm-repair-agent (helm_repair.py). Optional features are plugins (plugins/: e.g. slack,
vcluster_test, remediation): extra tools, subagents, extensions, notifiers. Everything
project-specific comes from the project (project.py: project.yaml + its context dir). Served by
the LangGraph Agent Server: AGENTS.md, skills and the project context are upserted into the Store
at startup and read via StoreBackend.
"""
import asyncio
import logging
import os
import pathlib
from typing import Literal

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from deepagents.backends.utils import create_file_data
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langgraph.config import get_config
from langgraph_sdk.runtime import ServerRuntime
from pydantic import BaseModel, Field

from sre_agent import gitops, helm_repair, observability, plugins
from sre_agent.notify import post_progress
from sre_agent.plugins import Kit
from sre_agent.project import PROJECT

log = logging.getLogger(__name__)
CONTEXT_NS = ("sre_agent", "context")
MEMORY_NS = ("sre_agent", "memories")
CONTEXT_DIR = pathlib.Path(__file__).parent / "context"


class FixProposal(BaseModel):
    app: PROJECT.app_type  # the project's fixable charts
    file_path: str
    change: str = Field(description='one line, e.g. "replicaCount: 1 -> 2"')


class DiagnosisResult(BaseModel):
    """Your final answer. Give it exactly once, as soon as the evidence supports one root cause
    (or answers the person's question). Giving it ends the run."""

    summary: str = Field(description="1-2 sentences")
    root_cause: str
    confidence: Literal["low", "medium", "high"]
    evidence: list[str] = Field(description="each item cites its source: tool + query/resource")
    affected: list[str] = Field(description='e.g. "<namespace>/deployment/<name>"')
    suspected_change: str | None = Field(description="commit sha + file, if found")
    fix: FixProposal | None
    pr_url: str | None = Field(description="ONLY the PR URL a fix subagent returned, else null")


SYSTEM_PROMPT = (
    "You are sre_agent, the first responder for a Kubernetes cluster. Follow your AGENTS.md "
    "memory: an alert gets the full workflow, a question from a person gets a direct answer with "
    "as few tool calls as possible."
)

MODEL_CALL_DEADLINE = 120  # seconds for one whole model call, streaming included
# Cost cap: model calls per run of the main agent (project.yaml limits.main). A run that hits it
# ends without a diagnosis (Slack says so) instead of looping on paid tokens. Subagents: per plugin.
MAIN_CALL_LIMIT = int(PROJECT.limits.get("main", 40))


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


class PlainToolText(AgentMiddleware):
    """MCP tools return content blocks ([{"type": "text", "text": ...}]); Agent Chat UI renders
    those as "[object Object]". Store text-only results as one plain string instead."""

    async def awrap_tool_call(self, request, handler):
        msg = await handler(request)
        content = getattr(msg, "content", None)
        if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
            msg.content = "\n".join(b["text"] for b in content)
        return msg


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


class AnnounceDiagnosis(AgentMiddleware):
    """When the main agent hands a fix to a fix subagent, post its diagnosis (root cause, evidence,
    change) to the incident's Slack thread first, so the team reads it before tests and the card."""

    def __init__(self, fix_agents: tuple[str, ...]):
        super().__init__()
        self.fix_agents = fix_agents

    async def awrap_tool_call(self, request, handler):
        tc = request.tool_call
        agent = (tc.get("args") or {}).get("subagent_type")
        if tc.get("name") == "task" and agent in self.fix_agents:
            thread_id = str(get_config()["configurable"]["thread_id"])
            text = (tc["args"].get("description") or "")[:2800]
            await post_progress(thread_id, f":mag: *Diagnosis* (handing the fix to {agent})\n{text}", mark="diag_posted")
        return await handler(request)


def context_files() -> dict[str, str]:
    """Store key -> content (keys relative to /agent/): the harness context dir, then the
    project's context on top (a project file with the same path wins)."""
    harness = {"/" + f.relative_to(CONTEXT_DIR).as_posix(): f.read_text() for f in sorted(CONTEXT_DIR.rglob("*.md"))}
    return harness | PROJECT.context_files()


CORE_MEMORY = ["/agent/AGENTS.md", "/agent/memory/observability.md", "/agent/memory/gitops.md"]


def build_agent(model, fix_model, tools: list, fallbacks: list = (), enabled: list | None = None):
    """Pure wiring, no I/O: unit-tested with a fake model. `tools` = observability tools loaded at
    startup; `enabled` = the project's plugins (default: load them)."""
    enabled = plugins.load(PROJECT) if enabled is None else enabled
    fallback = [Fallback(fallbacks[0])] if fallbacks else []  # ponytail: first fallback only
    extensions: dict[str, list] = {}
    for p in enabled:
        for name, ext in p.extends.items():
            extensions.setdefault(name, []).append(ext)
    kit = Kit(model=fix_model, fallback=fallback, deadline=ModelDeadline, context_ns=CONTEXT_NS, extensions=extensions)
    subagents = [helm_repair.subagent(kit, extensions.get(helm_repair.NAME, [])),
                 *(make(kit) for p in enabled for make in p.subagents)]
    routes = {"/agent/": StoreBackend(namespace=lambda _rt: CONTEXT_NS),
              "/memories/": StoreBackend(namespace=lambda _rt: MEMORY_NS),
              **gitops.backend_route()}
    return create_deep_agent(
        model=model,
        tools=[*tools, gitops.recent_changes, gitops.chart_values, *(t for p in enabled for t in p.tools)],
        system_prompt=SYSTEM_PROMPT,
        memory=[*CORE_MEMORY, *(f"/agent/{p.memory}" for p in enabled if p.memory), "/agent/PROJECT.md"],
        skills=["/agent/skills/"],
        # Raw schema: langchain picks per call, native for Claude (profile above), tool-call for
        # models without native support (the OpenRouter fallback).
        response_format=DiagnosisResult,
        # Outermost first: the call cap, then fallback (each model gets its own deadline).
        middleware=[ModelCallLimitMiddleware(run_limit=MAIN_CALL_LIMIT), *fallback, ModelDeadline(),
                    AnnounceDiagnosis(tuple(s["name"] for s in subagents)), PlainToolText()],
        backend=CompositeBackend(default=StateBackend(), routes=routes),
        permissions=[FilesystemPermission(operations=["write"], paths=["/agent/**", "/gitops/**"], mode="deny")],
        subagents=subagents,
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
                             await observability.load_tools(), fallbacks)
    return _graph
