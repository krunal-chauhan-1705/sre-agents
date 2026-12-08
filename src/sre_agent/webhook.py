"""The API server's custom routes (langgraph.json http.app): whatever the enabled plugins add
(e.g. /alertmanager, /agent-events, /progress), with their lifespans. Runs on the API pod."""
import contextlib

from starlette.applications import Starlette

from sre_agent import plugins
from sre_agent.project import PROJECT

_plugins = plugins.load(PROJECT)


@contextlib.asynccontextmanager
async def lifespan(app):
    async with contextlib.AsyncExitStack() as stack:
        for p in _plugins:
            if p.lifespan:
                await stack.enter_async_context(p.lifespan(app))
        yield


app = Starlette(routes=[r for p in _plugins for r in p.routes], lifespan=lifespan)
