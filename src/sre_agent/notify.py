"""Where incident updates go: whatever notifier plugins are enabled (e.g. slack). None enabled =
updates are only in the agent's threads (Agent Chat UI), and approvals happen there too.

A notifier is any object with some of these async methods:
    alert(thread_id, text, thread_metadata, priority)   a new or repeated alert group
    progress(thread_id, text, mark) -> bool               a progress line during a run
    run_finished(thread_id, status)                       a run ended or paused (approval card)

They run on the API pod. The agent runs in the queue worker, so the worker sends progress lines
to the API server's /progress route (post_progress), which hands them to the notifiers.
"""
import logging
import os

import httpx

log = logging.getLogger(__name__)
NOTIFIERS: list = []   # set by webhook.py from the enabled plugins (API pod)


async def _each(method: str, *args):
    results = []
    for n in NOTIFIERS:
        if fn := getattr(n, method, None):
            try:
                results.append(await fn(*args))
            except Exception:  # noqa: BLE001 - a notifier must never break the agent
                log.warning("notifier %s.%s failed", type(n).__name__, method, exc_info=True)
    return results


async def alert(thread_id: str, text: str, thread_metadata: dict, priority: str) -> None:
    await _each("alert", thread_id, text, thread_metadata, priority)


async def progress(thread_id: str, text: str, mark: str | None = None) -> bool:
    return any(await _each("progress", thread_id, text, mark))


async def run_finished(thread_id: str, status: str | None) -> None:
    await _each("run_finished", thread_id, status)


def api_url() -> str:
    """The API server's base URL: AGENT_API_URL, or derived from AGENT_EVENTS_URL (.../agent-events)."""
    return os.environ.get("AGENT_API_URL") or os.environ.get("AGENT_EVENTS_URL", "").rsplit("/agent-events", 1)[0]


async def post_progress(thread_id: str, text: str, mark: str | None = None) -> None:
    """From the worker: best effort, a progress line must never break a run."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"{api_url()}/progress", json={"thread_id": thread_id, "text": text, "mark": mark})
    except Exception:  # noqa: BLE001
        log.warning("could not post progress for %s", thread_id, exc_info=True)
