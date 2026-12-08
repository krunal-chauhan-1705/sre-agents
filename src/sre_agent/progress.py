"""Progress lines in the incident's Slack thread, sent from the worker (where the agent runs).

Only the API pod holds the Slack connection, so the worker POSTs to the API server's /progress
route (the slack plugin); without that plugin the route is absent and this is a quiet no-op.
"""
import logging
import os

import httpx

log = logging.getLogger(__name__)


def api_url() -> str:
    """The API server's base URL. AGENT_API_URL, or derived from AGENT_EVENTS_URL (.../agent-events)."""
    return os.environ.get("AGENT_API_URL") or os.environ.get("AGENT_EVENTS_URL", "").rsplit("/agent-events", 1)[0]


async def post_progress(thread_id: str, text: str, mark: str | None = None) -> None:
    """Best effort: a progress message must never break a run."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"{api_url()}/progress", json={"thread_id": thread_id, "text": text, "mark": mark})
    except Exception:  # noqa: BLE001
        log.warning("could not post progress for %s", thread_id, exc_info=True)
