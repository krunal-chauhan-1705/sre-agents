"""POST /alertmanager (Alertmanager webhook v4) -> one agent run per incident. Core.

One thread per incident (alert group + when it started firing); a busy or waiting incident is
not fed again; a group whose fix PR is fresh is not re-diagnosed (cooldown). The alert rule's
`severity` label is the incident's priority. The alert also goes to the notifiers (e.g. Slack).

project.yaml `alerts`: cooldown_minutes (default 10).
"""
import logging
import os
import uuid
from datetime import datetime, timezone

from langgraph_sdk import get_client
from starlette.requests import Request
from starlette.responses import JSONResponse

from sre_agent import notify
from sre_agent.project import PROJECT

log = logging.getLogger(__name__)
ASSISTANT_ID = "sre_agent"
MAX_ALERTS = 5
SEVERITIES = ("critical", "warning", "info")  # alert rule `severity` label = the incident's priority


def priority(payload: dict) -> str:
    """The group's highest severity; an unlabelled alert counts as warning."""
    found = {a.get("labels", {}).get("severity", "warning") for a in payload.get("alerts", [])} or {"warning"}
    return next((s for s in SEVERITIES if s in found), "warning")
# after a fix PR: time to merge, let ArgoCD sync and the alert resolve
FIX_COOLDOWN_S = int(PROJECT.section("alerts").get("cooldown_minutes", 10)) * 60


def fix_pending(thread: dict | None, now: datetime) -> bool:
    """The group's last run opened a fix PR recently. Alertmanager keeps notifying a firing group
    (group_interval when its alerts change, repeat_interval otherwise); re-diagnosing before the
    PR can take effect only repeats the same answer. Still firing after the cooldown = the fix
    did not work, which is worth a new diagnosis."""
    pr = (((thread or {}).get("values") or {}).get("structured_response") or {}).get("pr_url")
    if not pr:
        return False
    updated = datetime.fromisoformat(thread["updated_at"].replace("Z", "+00:00"))
    return (now - updated).total_seconds() < FIX_COOLDOWN_S


def thread_id_for(payload: dict) -> str:
    """One thread (and Slack thread) per incident: the alert group plus when it started firing.

    groupKey alone never changes, so every future occurrence would land in the first one's
    thread. A firing alert keeps its startsAt across notifications (repeats stay together);
    after it resolves and fires again it gets a new startsAt, so a new incident.
    """
    started = min((a.get("startsAt", "") for a in payload.get("alerts", [])), default="")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{payload['groupKey']}|{started}"))


def render_alert(payload: dict) -> str:
    """Alertmanager webhook v4 -> the task message for the agent (IF-06)."""
    common = payload.get("commonLabels", {})
    lines = [f"Alertmanager group {payload.get('status', '?').upper()}: "
             f"{common.get('alertname', '?')} "
             + (f"in namespace {common['namespace']}." if common.get("namespace") else "(cluster-wide).")
             + f" Priority: {priority(payload)}."]
    alerts = payload.get("alerts", [])
    for a in alerts[:MAX_ALERTS]:
        lb, an = a.get("labels", {}), a.get("annotations", {})
        obj = next((lb[k] for k in ("pod", "deployment", "statefulset", "daemonset", "persistentvolumeclaim",
                                    "persistentvolume", "job_name", "application", "node", "instance", "name",
                                    "kubernetes_container_name", "namespace") if lb.get(k)), None)
        where = "/".join(x for x in (obj, lb.get("container"), lb.get("reason")) if x)
        text = " - ".join(x for x in (an.get("summary"), an.get("description")) if x)
        lines.append(f"- {lb.get('alertname', '?')} [{a.get('status', '?')}] {where or 'n/a'} since {a.get('startsAt', '?')}: {text}")
    if len(alerts) > MAX_ALERTS:
        lines.append(f"- ... and {len(alerts) - MAX_ALERTS} more alerts in this group")
    if priority(payload) == "info":
        lines.append("Priority info: quick triage only (at most 4 tool calls). Do NOT delegate to a fix agent "
                     "and do not open a PR. Say whether a human needs to act, and when.")
    else:
        lines.append("Diagnose the root cause. If it is in a fixable chart, hand the fix to the fix agent "
                     "whose description matches it.")
    return "\n".join(lines)


async def alertmanager(request: Request) -> JSONResponse:
    payload = await request.json()
    if payload.get("status") != "firing":  # IF-01
        return JSONResponse({"skipped": "not firing"})
    group_key = payload["groupKey"]
    tid = thread_id_for(payload)
    client = get_client()  # in-process connection to this server
    try:
        thread = await client.threads.get(tid)
    except Exception as e:  # noqa: BLE001 - 404 means a new incident
        if getattr(getattr(e, "response", None), "status_code", None) != 404:
            raise
        thread = None
    if thread and thread["status"] in ("busy", "interrupted"):  # IF-03: never feed a pending approval
        return JSONResponse({"skipped": thread["status"], "thread_id": tid})
    if fix_pending(thread, datetime.now(timezone.utc)):
        log.info("alert group %s still firing; fix PR pending, not re-diagnosing", tid)
        return JSONResponse({"skipped": "fix pending", "thread_id": tid})
    common = payload.get("commonLabels", {})
    run = await client.runs.create(
        tid, ASSISTANT_ID,
        input={"messages": [{"role": "user", "content": render_alert(payload)}]},
        if_not_exists="create",
        multitask_strategy="reject",
        webhook=os.environ.get("AGENT_EVENTS_URL"),
        metadata={"source": "alertmanager", "alertname": common.get("alertname"), "priority": priority(payload),
                  "namespace": common.get("namespace"), "group_key": group_key},
        config={"recursion_limit": 80},  # AG-10 / BUD-02
    )
    alert_text = "\n".join(render_alert(payload).splitlines()[:-1])  # without the instruction line
    await notify.alert(tid, alert_text, (thread or {}).get("metadata") or {}, priority(payload))
    return JSONResponse({"thread_id": tid, "run_id": run["run_id"]}, status_code=202)
