"""Plugins: OPTIONAL features, switched on per project. Not every SRE agent needs Slack, a
throwaway vcluster test or a code sandbox; those live here. What every SRE agent needs (alert
intake, observability, GitOps, the helm-repair-agent fix path, the main agent) is the core harness.

A plugin is a module with `plugin(project, settings) -> Plugin`. project.yaml's `plugins:` block
lists them, each with `enabled: true|false` and its settings. Names are
modules in this package (`slack` -> sre_agent.plugins.slack) or full module paths for plugins that
live elsewhere (`mycompany.sre.jira`).

What a plugin can add:
- tools for the main agent
- subagents (e.g. another fix agent), built from the harness Kit (shared model and cost caps)
- extensions of a core subagent (`extends`: tools, a prompt step, a card line, a PR guard)
- a notifier: where incident updates go (alert, progress, run finished) - see notify.py
- HTTP routes and a lifespan on the API server
- a memory section for the main agent (`memory`: a file in the harness context dir)

Code only: skills and memory text stay in the harness context dir (sre_agent/context/).
"""
import importlib
from collections.abc import Callable
from dataclasses import dataclass, field

from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware


@dataclass
class Kit:
    """What the harness hands a subagent factory."""
    model: object                       # the fix model (env FIX_MODEL, else MODEL)
    fallback: list                      # [Fallback middleware] or []
    deadline: type                      # per-call wall-clock cap middleware
    context_ns: tuple                   # Store namespace of /agent/
    extensions: dict = field(default_factory=dict)   # subagent name -> [Extension] from the plugins

    def middleware(self, calls: int) -> list:
        """Call cap, fallback model, per-call deadline: every agent's cost guardrails."""
        return [ModelCallLimitMiddleware(run_limit=calls), *self.fallback, self.deadline()]


@dataclass
class Extension:
    """A plugin's additions to a core subagent (e.g. helm-repair-agent)."""
    tools: list = field(default_factory=list)
    prompt: str = ""                                     # appended to its workflow sentence
    description: str = ""                                # appended to its description (what the main agent reads)
    card_line: Callable[[list, dict], str] | None = None # (messages, tool args) -> a line on the approval card
    pr_guard: Callable[[list, dict], str | None] | None = None  # (messages, tool args) -> why no PR, or None


@dataclass
class Plugin:
    name: str
    tools: list = field(default_factory=list)
    subagents: list[Callable[[Kit], dict]] = field(default_factory=list)
    extends: dict[str, Extension] = field(default_factory=dict)   # core subagent name -> additions
    notifier: object | None = None
    memory: str | None = None                            # e.g. "memory/<plugin>.md" under sre_agent/context/
    routes: list = field(default_factory=list)
    lifespan: Callable | None = None                     # async context manager factory (app) -> ...


def load(project) -> list[Plugin]:
    """The plugins switched on in project.yaml (`enabled: true`), in the order listed."""
    plugins = []
    for name, settings in project.enabled_plugins.items():
        module = importlib.import_module(name if "." in name else f"{__name__}.{name}")
        plugins.append(module.plugin(project, settings))
    return plugins


class PrGuards(AgentMiddleware):
    """The plugins' PR guards for a PR tool (e.g. vcluster_test: a change that FAILED its test never
    becomes a PR), checked when the tool runs, i.e. after the human approved. With `check_tool`, the
    same guards also run when that check says READY, and turn it into FAILED: the agent fixes what
    a guard wants BEFORE a human sees a card, instead of after approving it."""

    def __init__(self, tool: str, extensions: list, check_tool: str | None = None):
        super().__init__()
        self.tool, self.check_tool = tool, check_tool
        self.guards = [e.pr_guard for e in extensions if e.pr_guard]

    async def _why(self, request) -> str | None:
        import asyncio  # noqa: PLC0415
        state = request.state
        messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
        args = request.tool_call.get("args") or {}
        for guard in self.guards:   # guards may do blocking I/O (e.g. look into the sandbox)
            if why := await asyncio.to_thread(guard, messages, args):
                return why
        return None

    async def awrap_tool_call(self, request, handler):
        from langchain_core.messages import ToolMessage  # noqa: PLC0415
        tc = request.tool_call
        if tc.get("name") == self.tool and (why := await self._why(request)):
            return ToolMessage(content=f"No PR opened: {why}", tool_call_id=tc["id"], name=tc["name"])
        msg = await handler(request)
        content = getattr(msg, "content", "")
        if tc.get("name") == self.check_tool and isinstance(content, str) and content.startswith("READY") \
                and (why := await self._why(request)):
            msg.content = "FAILED" + content.removeprefix("READY").split("\n", 1)[0] + f": {why}\n" + content.split("\n", 1)[-1]
        return msg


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
