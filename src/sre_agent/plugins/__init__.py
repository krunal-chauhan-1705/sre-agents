"""Plugins: every feature of the agent beyond the core harness (agent.py, webhook.py) is one.

A plugin is a module with `plugin(project, settings) -> Plugin`. project.yaml's `plugins:` block
says which ones run, in order, and gives each its settings; remove a block to switch a feature
off. Names are modules in this package (`gitops` -> sre_agent.plugins.gitops) or full module
paths for plugins that live elsewhere (`mycompany.sre.jira`).

What a plugin can add:
- tools for the main agent, now or loaded at startup (`load_tools`, e.g. an MCP server)
- backend routes for the main agent's filesystem (e.g. a read-only `/gitops/` checkout)
- subagents (e.g. a fix agent), built from the harness Kit so they share its model and cost caps
- a memory section for the main agent (`memory`: a file in the harness context dir)
- HTTP routes and a lifespan on the API server (e.g. Alertmanager webhook, Slack)

Skills and memory text stay in the harness context dir (sre_agent/context/), not in the plugins:
plugins are code. The project's own context (PROJECT.md, project skills) is in its project dir.
"""
import importlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware


@dataclass
class Kit:
    """What the harness hands a subagent factory."""
    model: object                       # the fix model (env FIX_MODEL, else MODEL)
    fallback: list                      # [Fallback middleware] or []
    deadline: type                      # per-call wall-clock cap middleware
    context_ns: tuple                   # Store namespace of /agent/

    def middleware(self, calls: int) -> list:
        """Call cap, fallback model, per-call deadline: every agent's cost guardrails."""
        return [ModelCallLimitMiddleware(run_limit=calls), *self.fallback, self.deadline()]


@dataclass
class Plugin:
    name: str
    tools: list = field(default_factory=list)
    load_tools: Callable[[], Awaitable[list]] | None = None
    backend_routes: Callable[[], dict] | None = None    # main agent: path prefix -> backend
    readonly_paths: list[str] = field(default_factory=list)
    subagents: list[Callable[[Kit], dict]] = field(default_factory=list)
    memory: str | None = None                            # e.g. "memory/gitops.md" under sre_agent/context/
    routes: list = field(default_factory=list)
    lifespan: Callable | None = None                     # async context manager factory (app) -> ...


def load(project) -> list[Plugin]:
    plugins = []
    for name, settings in project.plugins.items():
        module = importlib.import_module(name if "." in name else f"{__name__}.{name}")
        plugins.append(module.plugin(project, settings or {}))
    return plugins


class HideTools(AgentMiddleware):
    """Keep tools the harness adds by default (e.g. `task`) away from an agent that should not
    have them: removed from every model call, refused if called anyway."""

    def __init__(self, names: set[str]):
        super().__init__()
        self.names = names

    async def awrap_model_call(self, request, handler):
        keep = [t for t in request.tools if (getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else None)) not in self.names]
        return await handler(request.override(tools=keep))

    async def awrap_tool_call(self, request, handler):
        if request.tool_call.get("name") in self.names:
            from langchain_core.messages import ToolMessage  # noqa: PLC0415
            return ToolMessage(content=f"{request.tool_call['name']} is not available to this agent.",
                               tool_call_id=request.tool_call["id"], name=request.tool_call["name"])
        return await handler(request)
