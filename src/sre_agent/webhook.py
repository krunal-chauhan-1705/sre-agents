"""The API server's custom routes (langgraph.json http.app). Runs on the API pod. Core routes:

    POST /alertmanager   Alertmanager webhook -> one agent run per incident (alerts.py)
    POST /agent-events   the run webhook (runs.create(webhook=...)): a run ended or paused
    POST /progress       progress lines from the worker (notify.post_progress)

The last two go to the notifiers of the enabled plugins (none = nothing to send). Plugins may
add routes and lifespans of their own.
"""
import contextlib
import logging

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from sre_agent import notify, plugins
from sre_agent.alerts import alertmanager
from sre_agent.project import PROJECT

log = logging.getLogger(__name__)
_plugins = plugins.load(PROJECT)
notify.NOTIFIERS[:] = [p.notifier for p in _plugins if p.notifier]


async def agent_events(request: Request) -> JSONResponse:
    body = await request.json()
    log.info("run %s on thread %s finished: %s", body.get("run_id"), body.get("thread_id"), body.get("status"))
    await notify.run_finished(body["thread_id"], body.get("status"))
    return JSONResponse({"ok": True})


async def progress(request: Request) -> JSONResponse:
    """In-cluster only: the worker's progress lines for an incident."""
    body = await request.json()
    posted = await notify.progress(str(body.get("thread_id", "")), str(body.get("text", "")), body.get("mark"))
    return JSONResponse({"posted": posted})


@contextlib.asynccontextmanager
async def lifespan(app):
    async with contextlib.AsyncExitStack() as stack:
        for p in _plugins:
            if p.lifespan:
                await stack.enter_async_context(p.lifespan(app))
        yield


app = Starlette(routes=[
    Route("/alertmanager", alertmanager, methods=["POST"]),
    Route("/agent-events", agent_events, methods=["POST"]),
    Route("/progress", progress, methods=["POST"]),
    *(r for p in _plugins for r in p.routes),
], lifespan=lifespan)
