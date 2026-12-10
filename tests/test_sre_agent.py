"""Pure-function and wiring tests. No network, no real model (BUD-01)."""
import asyncio
import re
import json
import shutil

import pytest
import yaml
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from sre_agent import github, helm, project
from sre_agent import helm_repair as tools
from deepagents.backends.utils import create_file_data

from sre_agent.agent import CONTEXT_NS, DiagnosisResult, build_agent, context_files
from sre_agent.helm_repair import check_fix, fix_diff, validate_fix
from sre_agent.alerts import render_alert, thread_id_for

VALUES = "image:\n  tag: latest\nfaultInjection:\n  failEvery: 3\n"
PAYLOAD = {
    "status": "firing", "groupKey": '{}:{alertname="AppErrorLogs", namespace="default"}',
    "commonLabels": {"alertname": "AppErrorLogs", "namespace": "default"},
    "alerts": [{"status": "firing", "startsAt": "2026-11-26T10:00:00Z",
                "labels": {"alertname": "AppErrorLogs", "kubernetes_container_name": "voyager"},
                "annotations": {"summary": "voyager logged 12 errors/5xx in 5m"}}] * 7,
}


DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Chart.Name }}
spec:
  template:
    spec:
      containers:
        - name: {{ .Chart.Name }}
          image: "pulsar:{{ .Values.image.tag }}"
          env:
            - name: PULSE_FAIL_EVERY
              value: {{ .Values.faultInjection.failEvery | quote }}
"""


@pytest.fixture
def repo(tmp_path):
    for d in ("charts/apps/pulsar", "charts/infra/loki", "charts/infra/mcp-grafana", "charts/infra/sre-agent"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "values.yaml").write_text(VALUES)
    chart = tmp_path / "charts/apps/pulsar"
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: pulsar\nversion: 0.1.0\n")
    (chart / "templates").mkdir()
    (chart / "templates/deployment.yaml").write_text(DEPLOYMENT)
    return tmp_path


def test_thread_id_is_per_incident():
    again = {**PAYLOAD, "alerts": [*PAYLOAD["alerts"], {**PAYLOAD["alerts"][0], "startsAt": "2026-11-26T10:05:00Z"}]}
    later = {**PAYLOAD, "alerts": [{**PAYLOAD["alerts"][0], "startsAt": "2026-11-27T09:00:00Z"}]}
    other = {**PAYLOAD, "groupKey": PAYLOAD["groupKey"] + "x"}
    assert thread_id_for(PAYLOAD) == thread_id_for(again)  # repeat, alert added: same incident
    assert thread_id_for(later) != thread_id_for(PAYLOAD)  # resolved, fired again: new incident
    assert thread_id_for(other) != thread_id_for(PAYLOAD)


def test_render_alert_is_bounded_and_complete():
    text = render_alert(PAYLOAD)
    assert "AppErrorLogs in namespace default" in text
    assert "voyager" in text and "12 errors" in text
    assert text.count("\n- AppErrorLogs") == 5 and "2 more alerts" in text


@pytest.mark.parametrize("app,path,content,error", [
    ("pulsar", "charts/apps/pulsar/values.yaml", VALUES.replace("3", "0"), None),
    ("nginx", "charts/apps/pulsar/values.yaml", "a: 1", "app must be"),
    ("pulsar", "charts/apps/voyager/values.yaml", "a: 1", "under charts/apps/pulsar/"),
    ("pulsar", "charts/apps/pulsar/../../infra/x.yaml", "a: 1", "under charts/apps/pulsar/"),
    ("pulsar", "charts/infra/grafana/values.yaml", "a: 1", "under charts/apps/pulsar/"),
    ("loki", "charts/infra/loki/values.yaml", VALUES.replace("3", "0"), None),
    ("loki", "charts/apps/pulsar/values.yaml", "a: 1", "under charts/infra/loki/"),
    ("mcp-grafana", "charts/infra/mcp-grafana/values.yaml", "a: 1", "app must be one of"),
    ("sre-agent", "charts/infra/sre-agent/values.yaml", "a: 1", "app must be one of"),
    ("kubernetes-mcp", "charts/infra/kubernetes-mcp/values.yaml", "a: 1", "app must be one of"),
    ("pulsar", "charts/apps/pulsar/templates.txt", "a: 1", "under charts/apps/pulsar/"),
    ("pulsar", "charts/apps/pulsar/missing.yaml", "a: 1", "does not exist"),
    ("pulsar", "charts/apps/pulsar/values.yaml", "a: [1", "not valid YAML"),
    ("pulsar", "charts/apps/pulsar/values.yaml", VALUES, "identical"),
])
def test_validate_fix(repo, app, path, content, error):
    result = validate_fix(app, path, content, root=repo)
    assert (result is None) if error is None else (error in result)


def test_fix_diff_shows_the_change(repo):
    diff = fix_diff("charts/apps/pulsar/values.yaml", VALUES.replace("failEvery: 3", "failEvery: 0"), root=repo)
    assert "-  failEvery: 3" in diff and "+  failEvery: 0" in diff


needs_helm = pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")
PULSAR_VALUES = "charts/apps/pulsar/values.yaml"


@needs_helm
def test_check_fix_shows_rendered_change(repo):
    out = check_fix("pulsar", PULSAR_VALUES, VALUES.replace("failEvery: 3", "failEvery: 0"), root=repo)
    assert "~ Deployment/pulsar" in out and "value: '0'" in out


@needs_helm
def test_check_fix_rejects_change_with_no_effect(repo):
    # The classic mistake: a key the templates never read (e.g. missing subchart nesting).
    with pytest.raises(ValueError, match="NO EFFECT"):
        check_fix("pulsar", PULSAR_VALUES, VALUES + "singleBinary:\n  replicas: 2\n", root=repo)


@needs_helm
def test_check_fix_rejects_change_that_does_not_render(repo):
    with pytest.raises(ValueError, match="does not render"):
        check_fix("pulsar", PULSAR_VALUES, "image: null\nfaultInjection:\n  failEvery: 0\n", root=repo)


class FakeToolModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def make_graph(monkeypatch, *messages):
    model = FakeToolModel(messages=iter(messages))
    graph = build_agent(model, model, tools=[])
    graph.store = InMemoryStore()  # the Agent Server injects its Postgres store + checkpointer
    graph.checkpointer = InMemorySaver()
    for key, content in context_files().items():
        graph.store.put(CONTEXT_NS, key, create_file_data(content))
    return graph.with_config({"configurable": {"thread_id": "t1"}})


def test_graph_runs_to_structured_diagnosis(monkeypatch):
    result = {"summary": "pulsar fault injection on", "root_cause": "failEvery: 3", "confidence": "high",
              "evidence": ["loki: 12 tracebacks"], "affected": ["default/deployment/pulsar"],
              "suspected_change": None, "fix": None, "pr_url": None}
    graph = make_graph(monkeypatch, AIMessage(content="", tool_calls=[
        {"name": "DiagnosisResult", "args": result, "id": "call-1"}]))
    out = asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": render_alert(PAYLOAD)}]}))
    assert out["structured_response"] == DiagnosisResult(**result)


def test_fix_pr_pauses_for_human_with_diff(monkeypatch, repo):
    monkeypatch.setattr(project, "GITOPS_DIR", repo)
    new = VALUES.replace("failEvery: 3", "failEvery: 0")
    graph = make_graph(
        monkeypatch,
        AIMessage(content="", tool_calls=[{"name": "task", "id": "c1", "args": {
            "subagent_type": "helm-repair-agent", "description": "pulsar failEvery 3 -> 0"}}]),
        AIMessage(content="", tool_calls=[{"name": "propose_fix_pr", "id": "c2", "args": {
            "app": "pulsar", "file_path": "charts/apps/pulsar/values.yaml", "new_content": new,
            "title": "fix(pulsar): disable fault injection", "body": "b"}}]),
    )
    out = asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": "alert"}]}))
    (intr,) = out["__interrupt__"]
    (req,) = intr.value["action_requests"]
    assert req["name"] == "propose_fix_pr"
    assert "+  failEvery: 0" in req["description"]
    if shutil.which("helm"):
        assert "~ Deployment/pulsar" in req["description"]  # the human sees the rendered change
    assert intr.value["review_configs"][0]["allowed_decisions"] == ["approve", "edit", "reject"]


def test_gitops_mount_follows_git_sync_symlink_swaps(tmp_path, monkeypatch):
    """git-sync layout: /git/.worktrees/<sha>/ + /git/main -> current. Reads must see new commits."""
    from sre_agent.gitops import GitSyncBackend
    for sha, every in (("aaa", 3), ("bbb", 0)):
        d = tmp_path / ".worktrees" / sha / "charts/apps/pulsar"
        d.mkdir(parents=True)
        (d / "values.yaml").write_text(f"faultInjection:\n  failEvery: {every}\n")
    (tmp_path / "main").symlink_to(".worktrees/aaa")
    monkeypatch.setattr(project, "GITOPS_DIR", tmp_path / "main")
    backend = GitSyncBackend(root_dir=tmp_path / "main", virtual_mode=True)  # built once, like the graph

    def read() -> str:
        return backend.read("/charts/apps/pulsar/values.yaml").file_data["content"]
    assert "failEvery: 3" in read()
    assert [e["path"] for e in backend.ls("/charts/apps").entries] == ["/charts/apps/pulsar/"]  # no sha paths
    try:
        backend.read("/../../.worktrees/aaa/charts/apps/pulsar/values.yaml")
        raise AssertionError("traversal out of the checkout must fail")
    except ValueError:
        pass

    (tmp_path / "main.tmp").symlink_to(".worktrees/bbb")  # git-sync's atomic swap
    (tmp_path / "main.tmp").replace(tmp_path / "main")
    assert "failEvery: 0" in read()
    assert "identical" in validate_fix("pulsar", "charts/apps/pulsar/values.yaml", "faultInjection:\n  failEvery: 0\n")


def test_model_deadline_retries_once_then_gives_up(monkeypatch):
    import asyncio
    import sre_agent.agent as agent_mod

    monkeypatch.setattr(agent_mod, "MODEL_CALL_DEADLINE", 0.05)
    calls = []

    async def hangs_first(request):
        calls.append(request)
        if len(calls) == 1:
            await asyncio.sleep(1)
        return "ok"

    assert asyncio.run(agent_mod.ModelDeadline().awrap_model_call("req", hangs_first)) == "ok"
    assert len(calls) == 2

    async def always_hangs(request):
        await asyncio.sleep(1)

    with pytest.raises(TimeoutError):
        asyncio.run(agent_mod.ModelDeadline().awrap_model_call("req", always_hangs))


def test_plain_tool_text_flattens_mcp_text_blocks():
    import asyncio
    from langchain_core.messages import ToolMessage
    from sre_agent.agent import PlainToolText

    async def mcp_tool(_req):
        return ToolMessage(content=[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], tool_call_id="1")

    async def plain_tool(_req):
        return ToolMessage(content="already text", tool_call_id="2")

    assert asyncio.run(PlainToolText().awrap_tool_call(None, mcp_tool)).content == "a\nb"
    assert asyncio.run(PlainToolText().awrap_tool_call(None, plain_tool)).content == "already text"


def _hitl_thread(status="interrupted"):
    desc = "Open a PR on sre-gitops: pulsar: stop fault injection\n\nValues change:\n```diff\n" + \
           "\n".join(f"+ line {i}" for i in range(60)) + "\n```"
    return {"status": status, "metadata": {"slack_ts": "1.2"}, "interrupts": {"task-1": [{"id": "intr-1", "value": {
        "action_requests": [{"name": "propose_fix_pr", "args": {"file_path": "charts/apps/pulsar/values.yaml"},
                             "description": desc}],
        "review_configs": [{"action_name": "propose_fix_pr", "allowed_decisions": ["approve", "edit", "reject"]}]}}]}}


def test_slack_approval_card(monkeypatch):
    import json
    from sre_agent.plugins import slack

    monkeypatch.setenv("CHAT_UI_URL", "http://localhost:3000")
    it = slack.pending_interrupt(_hitl_thread())
    blocks = slack.approval_blocks("t-1", it)
    assert "charts/apps/pulsar/values.yaml" in blocks[0]["text"]["text"]
    body = blocks[1]["text"]["text"]
    assert "more lines in Chat UI" in body and body.count("```") % 2 == 0  # cut at 40 lines, fence closed
    buttons = {b["action_id"]: json.loads(b["value"]) for b in blocks[2]["elements"]}
    assert buttons["approve_fix"] == {"thread_id": "t-1", "interrupt_id": "intr-1"}
    assert "threadId=t-1" in blocks[3]["elements"][0]["text"]
    done = slack.decided_blocks(blocks, "Approved by <@U1>")
    assert all(b["type"] != "actions" for b in done) and done[-1]["elements"][0]["text"] == "Approved by <@U1>"


def test_slack_approvers_and_results(monkeypatch):
    from sre_agent.plugins import slack

    monkeypatch.setenv("SLACK_APPROVER_IDS", "U1, U2")
    assert slack.is_approver("U2") and not slack.is_approver("U3")
    assert slack.pending_interrupt({"interrupts": {}}) is None
    thread = {"values": {"structured_response": {"summary": "s", "root_cause": "rc", "confidence": "high",
                                                 "pr_url": "https://github.com/x/pull/1"}}}
    assert "<https://github.com/x/pull/1|#1 on GitHub>" in slack.result_text(thread, "success")
    assert "error" in slack.result_text({}, "error")


def test_slack_stale_click_is_refused_without_resuming(monkeypatch):
    import asyncio
    from sre_agent.plugins import slack

    class FakeClient:
        def __init__(self, thread):
            self.threads, self.runs, self.created = self, self, []
            self._thread = thread

        async def get(self, _tid):
            return self._thread

        async def create(self, *a, **kw):
            self.created.append(kw)

    stale = FakeClient(_hitl_thread(status="idle"))  # already decided in Chat UI
    monkeypatch.setattr(slack, "get_client", lambda: stale)
    assert asyncio.run(slack.decide("t-1", "intr-1", {"type": "approve"}))[0] == "already decided"
    assert stale.created == []

    live = FakeClient(_hitl_thread())
    monkeypatch.setattr(slack, "get_client", lambda: live)
    assert asyncio.run(slack.decide("t-1", "intr-1", {"type": "approve"}))[0] is None
    assert live.created[0]["command"] == {"resume": {"decisions": [{"type": "approve"}]}}
    assert live.created[0]["multitask_strategy"] == "reject"


def test_slack_is_off_without_tokens(monkeypatch):
    import asyncio
    from sre_agent.plugins import slack

    monkeypatch.setenv("SLACK_SOCKET_MODE", "true")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    assert asyncio.run(slack.start()) is None and slack._app is None
    asyncio.run(slack.post_alert("t", "x", None))  # no-op, no error (IF-07)


def test_claude_model_uses_effort_native_output_and_fallback(monkeypatch):
    import sre_agent.agent as agent_mod

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    m = agent_mod.chat_model("claude-haiku-5-5")
    assert m.profile["structured_output"] is True  # -> ProviderStrategy, tool_choice stays auto
    assert m._get_request_payload([("user", "hi")])["output_config"] == {"effort": "medium"}
    fb = agent_mod.chat_model("particle-ai/particle-1:free")
    assert not (fb.profile or {}).get("structured_output")  # -> ToolStrategy for the fallback
    graph = build_agent(m, m, tools=[], fallbacks=[fb])
    assert graph is not None


def test_fix_pending_suppresses_rediagnosis_for_a_while():
    from datetime import datetime, timedelta, timezone

    from sre_agent.alerts import fix_pending
    now = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    t = {"updated_at": "2026-11-25T11:55:00Z", "values": {"structured_response": {"pr_url": "https://x/pull/1"}}}
    assert fix_pending(t, now)
    assert not fix_pending(t, now + timedelta(minutes=5))  # 10 min after the PR, still firing: re-diagnose
    assert not fix_pending({**t, "values": {"structured_response": {"pr_url": None}}}, now)
    assert not fix_pending(None, now)


def test_fallback_logs_and_switches_but_not_on_config_errors():
    import sre_agent.agent as agent_mod

    class Req:
        def __init__(self, model): self.model = model
        def override(self, model): return Req(model)

    class Err(Exception):
        def __init__(self, code): self.status_code = code

    def handler_failing(code):
        async def h(req):
            if req.model == "primary":
                raise Err(code)
            return req.model
        return h

    fb = agent_mod.Fallback("fallback")
    assert asyncio.run(fb.awrap_model_call(Req("primary"), handler_failing(429))) == "fallback"
    with pytest.raises(Err):
        asyncio.run(fb.awrap_model_call(Req("primary"), handler_failing(401)))


def fake_github(open_prs, pr_files, main_content, calls):
    import base64

    import httpx

    def handle(req):
        calls.append((req.method, req.url.path))
        p = req.url.path
        if p.endswith("/contents/charts/infra/fluent-bit/values.yaml"):
            return httpx.Response(200, json={"content": base64.b64encode(main_content.encode()).decode()})
        if p.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=open_prs)
        if p.endswith("/files"):
            return httpx.Response(200, json=pr_files)
        if p.endswith("/requested_reviewers"):
            return httpx.Response(201, json={})
        if p.endswith("/assignees"):
            return httpx.Response(201, json={})
        return httpx.Response(404)
    return httpx.AsyncClient(base_url="https://api.github.com/repos/o/r", transport=httpx.MockTransport(handle))


def test_duplicate_fix_prs_are_not_opened():
    f = "charts/infra/fluent-bit/values.yaml"
    pr = {"number": 4, "html_url": "https://github.com/o/r/pull/4", "head": {"ref": "sre-agent/fluent-bit-1"}}
    calls = []
    # main already fixed by another incident's PR
    assert "main already has" in asyncio.run(tools.already_handled(fake_github([], [], "fixed\n", calls), f, "fixed\n"))
    # another incident's PR for the same file is still open
    why = asyncio.run(tools.already_handled(fake_github([pr], [{"filename": f}], "broken\n", calls), f, "fixed\n"))
    assert why.startswith("PR #4 already open")
    # unrelated open PR: go ahead
    assert asyncio.run(tools.already_handled(fake_github([pr], [{"filename": "other"}], "broken\n", calls), f, "fixed\n")) is None


def test_reviewer_is_assigned_and_requested_unless_author(monkeypatch):
    monkeypatch.setenv("PR_REVIEWERS", "alice")
    calls = []
    gh = fake_github([], [], "", calls)
    assert "review requested alice" in asyncio.run(github.add_reviewers(gh, {"number": 5, "user": {"login": "bot"}}))
    calls.clear()
    out = asyncio.run(github.add_reviewers(gh, {"number": 5, "user": {"login": "Alice"}}))  # PAT owner = reviewer
    assert "assigned alice" in out and not any(p.endswith("/requested_reviewers") for _, p in calls)


def test_priority_drives_the_instructions():
    from sre_agent.alerts import priority
    info = {**PAYLOAD, "alerts": [{**a, "labels": {**a["labels"], "severity": "info"}} for a in PAYLOAD["alerts"]]}
    mixed = {**PAYLOAD, "alerts": [*info["alerts"], {**PAYLOAD["alerts"][0], "labels": {"severity": "critical"}}]}
    assert priority(info) == "info" and priority(mixed) == "critical" and priority({"alerts": []}) == "warning"
    text = render_alert(info)
    assert "Priority: info." in text and "Do NOT delegate to a fix agent" in text
    assert "hand the fix to the fix agent" in render_alert(mixed)


def test_pending_approval_in_another_incident_is_a_duplicate():
    f = "charts/infra/grafana/values.yaml"
    card = {"value": {"action_requests": [{"name": "propose_fix_pr", "args": {"file_path": f}}]}}
    threads = [{"thread_id": "own", "interrupts": {"t": [card]}},
               {"thread_id": "other", "interrupts": {"t": [card]}},
               {"thread_id": "unrelated", "interrupts": {}}]
    assert tools.pending_for(threads, f, "own") == "other"
    assert tools.pending_for(threads[:1], f, "own") is None          # its own card doesn't count
    assert tools.pending_for(threads, "charts/apps/pulsar/values.yaml", "own") is None
    # a card from an incident that began before the file last changed on main is stale
    threads[1]["created_at"] = "2026-11-25T12:35:00Z"
    assert tools.pending_for(threads, f, "own", changed_at="2026-11-26T10:52:57Z") is None
    threads[1]["created_at"] = "2026-11-26T10:57:00Z"
    assert tools.pending_for(threads, f, "own", changed_at="2026-11-26T10:52:57Z") == "other"


def test_validate_fix_reports_duplicates(monkeypatch, repo):
    monkeypatch.setattr(project, "GITOPS_DIR", repo)

    async def dup(file_path, new_content):
        return "PR #7 already open for x"
    monkeypatch.setattr(tools, "duplicate_of", dup)
    new = VALUES.replace("failEvery: 3", "failEvery: 0")
    out = asyncio.run(tools.validate_fix_tool.ainvoke({"app": "pulsar", "file_path": "charts/apps/pulsar/values.yaml", "new_content": new}))
    assert out.startswith("DUPLICATE: PR #7 already open") and "Do NOT call propose_fix_pr" in out


def test_slack_diagnosis_before_card_and_pr_link_after():
    from sre_agent.plugins import slack
    body = ("## Alert\nAppErrorLogs\n\n## Root cause\nfailEvery set to 3 in b82b825\n\n"
            "## Evidence\n- loki: 32 tracebacks\n\n## Change\n`faultInjection.failEvery: 3 -> 0`\n\n## Rollback\nRevert.")
    it = {"value": {"action_requests": [{"name": "propose_fix_pr", "args": {"body": body}}]}}
    d = slack.diagnosis_text(it)
    assert d.startswith(":mag: *Diagnosis*") and "failEvery set to 3" in d and "32 tracebacks" in d and "Rollback" not in d
    assert slack.diagnosis_text({"value": {"action_requests": [{"args": {}}]}}) is None
    done = {"values": {"structured_response": {"pr_url": "https://github.com/o/r/pull/7", "summary": "s", "root_cause": "r"}}}
    blocks, text = slack.closing({"card_blocks": [{"type": "section"}], "approved_by": "U1"}, done, "success")
    assert "<https://github.com/o/r/pull/7|Fix PR #7>" in blocks[-1]["elements"][0]["text"] and "#7 on GitHub" in text
    blocks, text = slack.closing({}, done, "success")   # approved in Chat UI: full result, no card
    assert blocks is None and text.startswith(":mag: *Diagnosis*")


def test_render_alert_names_the_argocd_application():
    text = render_alert({"status": "firing", "commonLabels": {"alertname": "ArgoCDSyncFailing", "namespace": "argocd"},
                         "alerts": [{"status": "firing", "startsAt": "x", "labels": {"alertname": "ArgoCDSyncFailing",
                                     "namespace": "argocd", "application": "prometheus", "severity": "warning"},
                                     "annotations": {"summary": "ArgoCD cannot sync application prometheus"}}]})
    assert "ArgoCDSyncFailing [firing] prometheus since" in text


def test_rendered_change_puts_workloads_first_and_collapses_label_noise():
    def obj(kind, name, version, image=None):
        o = {"kind": kind, "metadata": {"name": name, "labels": {"app.kubernetes.io/version": version}}}
        if image:
            o["spec"] = {"template": {"metadata": {"labels": {"app.kubernetes.io/version": version}},
                                      "spec": {"containers": [{"name": "loki", "image": image}]}}}
        return o
    before = {f"ConfigMap/c{i}": obj("ConfigMap", f"c{i}", "3.6.80") for i in range(8)}
    before["StatefulSet/loki"] = obj("StatefulSet", "loki", "3.6.80", "grafana/loki:3.6.80")
    after = {f"ConfigMap/c{i}": obj("ConfigMap", f"c{i}", "3.6.8") for i in range(8)}
    after["StatefulSet/loki"] = obj("StatefulSet", "loki", "3.6.8", "grafana/loki:3.6.8")
    lines = helm.diff_objects(before, after)
    assert lines[0] == "~ StatefulSet/loki"                       # the workload leads
    assert any("+" in l and "grafana/loki:3.6.8" in l for l in lines[:6])
    assert not any("app.kubernetes.io/version" in l for l in lines)  # no label diff lines
    assert lines[-1].startswith("~ labels/annotations only on 8 objects") and lines[-1].endswith("...")
    assert len(lines) < 10


def _chart(d, name, values, deps=()):
    d.mkdir(parents=True)
    meta = {"apiVersion": "v2", "name": name, "version": "1.2.3"}
    if deps:
        meta["dependencies"] = [{"name": n, "version": "1.2.3", "repository": "file://x"} for n in deps]
    (d / "Chart.yaml").write_text(yaml.safe_dump(meta))
    (d / "values.yaml").write_text(yaml.safe_dump(values))


def test_chart_values_reads_upstream_and_nested_defaults(tmp_path):
    import shutil
    import subprocess
    # upstream chart "loki" with a nested subchart "cache"; vendored as a .tgz in the wrapper
    up = tmp_path / "src/loki"
    _chart(up, "loki", {"singleBinary": {"resources": {"limits": {"memory": "1Gi"}}}, "cache": {"enabled": False}})
    _chart(up / "charts/cache", "cache", {"enabled": True, "resources": {"limits": {"memory": "64Mi"}}})
    wrapper = tmp_path / "repo/charts/infra/loki"
    _chart(wrapper, "loki-wrapper", {"loki": {}}, deps=["loki"])
    (wrapper / "charts").mkdir()
    subprocess.run(["helm", "package", str(up), "-d", str(wrapper / "charts")], check=True, capture_output=True)
    root = tmp_path / "repo"
    out = helm.chart_values_text("loki", "singleBinary.resources", root=root)
    assert "under `loki.singleBinary.resources`" in out and "memory: 1Gi" in out
    nested = helm.chart_values_text("loki", "cache", root=root)
    assert "under `loki.cache`" in nested and "enabled: false" in nested and "64Mi" in nested  # parent override wins
    with pytest.raises(ValueError, match="no key 'nope'"):
        helm.chart_values_text("loki", "nope", root=root)
    # an app chart without dependencies: its own values are the current values
    _chart(root / "charts/apps/pulsar", "pulsar", {"faultInjection": {"failEvery": 0}})
    own = helm.chart_values_text("pulsar", "faultInjection", root=root)
    assert "these ARE the current values" in own and "failEvery: 0" in own
    shutil.rmtree(tmp_path)


def test_harness_has_no_project_specifics():
    """The harness (core context, plugins' code) is shared by every project: workloads, charts,
    namespaces and values live in the project dir or are looked up live."""
    import re
    from pathlib import Path
    from sre_agent.agent import CONTEXT_DIR
    src = Path(__file__).parents[1] / "src/sre_agent"
    text = "\n".join(f.read_text() for f in [*CONTEXT_DIR.rglob("*.md"), *src.rglob("*.py")])
    for word in ("pulsar", "voyager", "loadgen", "aftds3eabe7eoa", "afsy81ikodqm8d", "5001", "5050",
                 "sre-gitops", "krunal", "minikube", "o11y"):
        assert word not in text, word
    md = "\n".join(f.read_text() for f in CONTEXT_DIR.rglob("*.md"))
    assert not re.search(r"\b\d+(Mi|Gi)\b", md), re.search(r"\b\d+(Mi|Gi)\b", md)


def test_project_context_is_layered_on_the_harness():
    files = context_files()
    assert "/AGENTS.md" in files and "/PROJECT.md" in files and "/memory/gitops.md" in files
    assert "/skills/apps-catalog/SKILL.md" in files and "/skills/diagnose-workload/SKILL.md" in files
    assert "voyager" in files["/apps.md"] and "voyager" not in files["/skills/apps-catalog/SKILL.md"]  # data vs how-to


def test_plugins_switch_optional_features_on_and_off():
    """Core (helm-repair-agent, gitops tools) is always there; plugins add on top."""
    from sre_agent import helm_repair, plugins
    from sre_agent.project import PROJECT
    model = FakeToolModel(messages=iter([]))
    all_ = plugins.load(PROJECT)
    graph = build_agent(model, model, tools=[], enabled=all_)
    task = graph.nodes["tools"].bound.tools_by_name["task"].description
    assert "helm-repair-agent" in task and "remediation-agent" in task
    graph = build_agent(model, model, tools=[], enabled=[])
    names = set(graph.nodes["tools"].bound.tools_by_name)
    task = graph.nodes["tools"].bound.tools_by_name["task"].description
    assert {"recent_changes", "chart_values"} <= names and "helm-repair-agent" in task
    assert "remediation-agent" not in task



def test_project_loads_from_a_mounted_configmap(tmp_path):
    """The chart mounts project/ as a ConfigMap: flat keys (context__apps.md) plus ..data internals."""
    from sre_agent import plugins
    from sre_agent.project import load
    (tmp_path / "..2026_12_08").mkdir()                       # kubelet's atomic-update dirs: ignored
    (tmp_path / "..2026_12_08/context__PROJECT.md").write_text("stale copy")
    (tmp_path / "context__PROJECT.md").write_text("## other\n")
    (tmp_path / "context__apps.md").write_text("| api | services/api |\n")
    (tmp_path / "project.yaml").write_text(
        "name: other\ngitops_repo: acme/gitops\ncharts:\n  api: {dir: deploy/api, namespace: prod, source: services/api}\n"
        "plugins:\n  slack: {enabled: false}\n  vcluster_test: {enabled: true, namespace: test}\n")
    p = load(tmp_path)
    assert p.charts["api"].source == "services/api"
    assert p.context_files() == {"/PROJECT.md": "## other\n", "/apps.md": "| api | services/api |\n"}
    assert p.enabled_plugins == {"vcluster_test": {"namespace": "test"}}       # off = not loaded
    assert [x.name for x in plugins.load(p)] == ["vcluster_test"]

def test_vcluster_fixtures_only_for_names_that_exist():
    from sre_agent.plugins import vcluster_test as vt
    deploy = {"kind": "Deployment", "metadata": {"name": "grafana"}, "spec": {"template": {"spec": {
        "containers": [{"env": [{"valueFrom": {"secretKeyRef": {"name": "grafana-admin", "key": "admin-user"}}},
                                {"valueFrom": {"secretKeyRef": {"name": "grafana-admin", "key": "admin-password"}}}],
                        "envFrom": [{"configMapRef": {"name": "external-cm"}}]}],
        "volumes": [{"secret": {"secretName": "chart-made"}}]}}}}
    made = {"kind": "Secret", "metadata": {"name": "chart-made"}}
    secrets, cms = vt.referenced([deploy, made])
    assert secrets == {"grafana-admin": {"admin-user", "admin-password"}} and cms == {"external-cm": set()}
    out = vt.fixtures_yaml("o11y", secrets, cms, existing={("Secret", "grafana-admin")})
    docs = list(yaml.safe_load_all(out))
    assert [d["metadata"]["name"] for d in docs] == ["grafana-admin"]                 # external-cm does not exist
    assert set(docs[0]["stringData"]) == {"admin-user", "admin-password"}
    assert "sre-agent-test-fixture" in out
    # a typo'd name gets no fixture, so the install fails like production would
    assert vt.fixtures_yaml("o11y", {"grafana-admin-creds": {"admin-user"}}, {}, existing={("Secret", "grafana-admin")}) == ""


def test_vcluster_job_is_fixed_and_credential_free():
    from sre_agent.plugins import vcluster_test as vt
    cm, job = vt.job_manifests("test-pulsar-1", "pulsar", "charts/apps/pulsar", "default", b"tgz", "")
    pod = job["spec"]["template"]["spec"]
    assert job["metadata"]["namespace"] == cm["metadata"]["namespace"] == "sbx"
    assert pod["automountServiceAccountToken"] is False
    assert pod["containers"][0]["image"] == vt.IMAGE
    assert pod["containers"][0]["command"][:2] == ["sh", "/input/test.sh"]
    assert {"name": "vc", "secret": {"secretName": "vc-sbx", "items": [{"key": "config", "path": "config"}]}} in pod["volumes"]
    assert cm["data"]["test.sh"] == vt.SCRIPT and "helm upgrade --install" in vt.SCRIPT and "--wait" in vt.SCRIPT
    assert job["spec"]["activeDeadlineSeconds"] == vt.JOB_DEADLINE and job["spec"]["backoffLimit"] == 0


def test_vcluster_result_parsing_and_messages():
    from sre_agent.plugins import vcluster_test as vt
    logs = "=== HELM\nRelease \"pulsar\" installed\n=== WORKLOADS\npulsar 1/1\nSRE_TEST_RESULT status=PASSED seconds=34"
    assert vt.parse_result(logs) == ("PASSED", 34)
    assert vt.parse_result("garbage") == ("UNAVAILABLE", None)
    assert "SRE_TEST_RESULT" not in vt.excerpt(logs)
    assert "PASSED" in vt.slack_text("result", "pulsar", "f", "PASSED", 34, "ok")
    assert "FAILED" in vt.slack_text("result", "pulsar", "f", "FAILED", 9, "ImagePullBackOff") and "ImagePullBackOff" in vt.slack_text("result", "pulsar", "f", "FAILED", 9, "ImagePullBackOff")
    assert "Testing the fix in vcluster" in vt.slack_text("start", "pulsar", "charts/apps/pulsar/values.yaml")


def test_chart_tarball_swaps_in_the_proposal(repo):
    import io
    import tarfile as tf
    from sre_agent.plugins import vcluster_test as vt
    new = VALUES.replace("failEvery: 3", "failEvery: 0")
    data = vt.chart_tarball("pulsar", "charts/apps/pulsar/values.yaml", new, root=repo)
    with tf.open(fileobj=io.BytesIO(data)) as t:
        assert t.extractfile("charts/apps/pulsar/values.yaml").read().decode() == new
        assert "charts/apps/pulsar/templates/deployment.yaml" in t.getnames()


def test_verdict_from_history_gates_and_labels_the_card(monkeypatch, repo):
    from langchain_core.messages import AIMessage, ToolMessage
    from sre_agent.plugins import vcluster_test as vt
    monkeypatch.setattr(project, "GITOPS_DIR", repo)
    f, new = "charts/apps/pulsar/values.yaml", VALUES.replace("failEvery: 3", "failEvery: 0")
    args = {"app": "pulsar", "file_path": f, "new_content": new}
    def history(verdict):
        return [AIMessage(content="", tool_calls=[{"name": "test_in_vcluster", "args": args, "id": "t1"}]),
                ToolMessage(content=verdict, tool_call_id="t1")]
    assert vt.tested(history("PASSED in 34s\n..."), f, new) == ("PASSED", 34)
    assert vt.tested(history("PASSED in 34s"), f, new + "\n# other") is None          # a different change is untested
    assert "PASSED in 34s" in vt.card_line(("PASSED", 34)) and "NOT TESTED" in vt.card_line(None)
    ext = vt.plugin(project.PROJECT, {}).extends["helm-repair-agent"]
    card = tools.describe_fix({"args": {**args, "title": "t"}}, {"messages": history("FAILED in 9s\nboom")}, None, [ext])
    assert card.startswith(":x: Tested in vcluster sbx: FAILED")
    assert tools.describe_fix({"args": {**args, "title": "t"}}, {"messages": []}, None).startswith("Open a PR")  # plugin off

    from types import SimpleNamespace
    call = SimpleNamespace(tool_call={"name": "propose_fix_pr", "id": "p1", "args": {**args, "title": "t", "body": "b"}},
                           state={"messages": history("FAILED in 9s\nboom")})
    out = asyncio.run(tools.PrGuards("propose_fix_pr", [ext]).awrap_tool_call(call, None))   # refused before the tool runs
    assert out.content.startswith("No PR opened: this exact change FAILED its vcluster test")


# --- remediation-agent (sandbox) ---

class LocalBox:
    """Stands in for the sandbox pod: runs commands with sh on this machine, inside a temp dir."""

    def __init__(self, cwd):
        self.cwd = cwd

    def execute(self, command, *, timeout=None):
        import subprocess
        from types import SimpleNamespace
        r = subprocess.run(["sh", "-c", command], cwd=self.cwd, capture_output=True, text=True, timeout=60)
        return SimpleNamespace(output=r.stdout + r.stderr, exit_code=r.returncode)

    def download_files(self, paths):
        from types import SimpleNamespace
        from pathlib import Path
        return [SimpleNamespace(path=p, content=Path(p).read_bytes() if Path(p).is_file() else None,
                                error=None if Path(p).is_file() else "file_not_found") for p in paths]


@pytest.fixture
def workcopy(tmp_path, monkeypatch):
    """A git checkout like the agent's /app/work/repo, with app code and its chart."""
    import subprocess
    from sre_agent.plugins import remediation
    repo = tmp_path / "repo"
    (repo / "src/voyager").mkdir(parents=True)
    (repo / "src/voyager/app.py").write_text("def journey(r):\n    return r['pulse_rate']\n")
    (repo / "charts/apps/voyager").mkdir(parents=True)
    (repo / "charts/apps/voyager/values.yaml").write_text("replicaCount: 1\n")
    (repo / "charts/apps/pulsar").mkdir(parents=True)
    (repo / "charts/apps/pulsar/values.yaml").write_text("replicaCount: 1\n")
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(remediation, "REPO", str(repo))
    return repo


def test_snapshot_sees_the_change_and_its_id_follows_the_content(workcopy):
    from sre_agent.plugins import remediation as rm
    box = LocalBox(workcopy.parent)
    assert rm.snapshot(box)["files"] == []
    (workcopy / "src/voyager/app.py").write_text("def journey(r):\n    return r.get('pulse_rate')\n")
    (workcopy / "src/voyager/test_app.py").write_text("def test_x():\n    pass\n")
    (workcopy / "src/voyager/__pycache__").mkdir()                       # left behind by a test run
    (workcopy / "src/voyager/__pycache__/app.cpython-312.pyc").write_bytes(b"\x00\x01")
    (workcopy / "src/voyager/.pytest_cache").mkdir()
    (workcopy / "src/voyager/.pytest_cache/README.md").write_text("cache")
    snap = rm.snapshot(box)
    assert snap["files"] == [("M", "src/voyager/app.py"), ("A", "src/voyager/test_app.py")]
    assert "+    return r.get('pulse_rate')" in snap["patch"] and len(snap["change_id"]) == 12
    assert rm.read_files(box, snap["files"])["src/voyager/app.py"].endswith("r.get('pulse_rate')\n")
    (workcopy / "src/voyager/app.py").write_text("def journey(r):\n    return 42\n")
    assert rm.snapshot(box)["change_id"] != snap["change_id"]   # an edit after the check is noticed


def test_change_paths_stay_inside_the_apps_own_dirs():
    from sre_agent.plugins.remediation import allowed_dirs, path_problem
    assert allowed_dirs("voyager") == ["charts/apps/voyager/", "src/voyager/"]
    assert allowed_dirs("loki") == ["charts/infra/loki/"]                       # infra charts: no source
    assert path_problem("voyager", [("M", "src/voyager/app.py"), ("M", "charts/apps/voyager/values.yaml")]) is None
    assert "outside" in path_problem("voyager", [("M", "charts/apps/pulsar/values.yaml")])
    assert "outside" in path_problem("voyager", [("M", "charts/infra/sre-agent/values.yaml")])
    assert "outside" in path_problem("voyager", [("M", "src/voyager/../../apps/x.yaml")])
    assert "no changes" in path_problem("voyager", [])


def test_run_checks_runs_the_apps_tests_only_when_its_code_changed():
    from types import SimpleNamespace
    from sre_agent.plugins.remediation import run_checks
    seen = []

    class Box:
        def execute(self, command, timeout=None):
            seen.append(command)
            failing = "pytest" in command
            return SimpleNamespace(output="1 failed, 2 passed" if failing else "Valid: 2", exit_code=1 if failing else 0)

    ok, lines = run_checks(Box(), "voyager", ["src/voyager/app.py"], repo="/r")
    assert not ok and lines[0].startswith("FAIL tests src/voyager") and len(seen) == 1
    seen.clear()
    ok, lines = run_checks(Box(), "voyager", ["charts/apps/voyager/templates/deployment.yaml"], repo="/r")
    assert ok and "kubeconform" in seen[0] and lines[0].startswith("PASS helm template")


def test_remediation_pr_pauses_for_human_with_the_checked_change(monkeypatch, workcopy):
    from sre_agent.plugins import remediation as rm
    box = LocalBox(workcopy.parent)
    monkeypatch.setattr(rm, "SANDBOX", box)
    monkeypatch.setattr(rm, "run_checks", lambda *_a, **_k: (True, ["PASS tests src/voyager: 3 passed"]))

    async def no_pending(*_a):
        return None
    monkeypatch.setattr(rm, "pending_change_for", no_pending)
    from sre_agent.plugins import image_build
    monkeypatch.setattr(image_build, "guard", lambda *_a, **_k: None)      # its own test below
    (workcopy / "src/voyager/app.py").write_text("def journey(r):\n    return r.get('pulse_rate')\n")
    change_id = rm.snapshot(box)["change_id"]
    graph = make_graph(
        monkeypatch,
        AIMessage(content="", tool_calls=[{"name": "task", "id": "c1", "args": {
            "subagent_type": "remediation-agent", "description": "voyager KeyError in journey"}}]),
        AIMessage(content="", tool_calls=[{"name": "check_change", "id": "c2", "args": {"app": "voyager"}}]),
        AIMessage(content="", tool_calls=[{"name": "propose_change_pr", "id": "c3", "args": {
            "app": "voyager", "title": "fix(voyager): tolerate missing pulse_rate", "body": "b"}}]),
    )
    out = asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": "alert"}]}))
    (intr,) = out["__interrupt__"]
    (req,) = intr.value["action_requests"]
    assert req["name"] == "propose_change_pr"
    assert req["description"].splitlines()[2] == f"READY (change {change_id})"   # what the human approves
    assert "+    return r.get('pulse_rate')" in req["description"]


def test_propose_change_pr_refuses_unchecked_or_edited_changes(monkeypatch, workcopy):
    from types import SimpleNamespace
    from sre_agent.plugins import remediation as rm
    from langchain_core.messages import ToolMessage
    box = LocalBox(workcopy.parent)
    monkeypatch.setattr(rm, "SANDBOX", box)
    (workcopy / "src/voyager/app.py").write_text("x = 1\n")
    call = lambda msgs: asyncio.run(rm.propose_change_pr.coroutine(  # noqa: E731
        app="voyager", title="t", body="b", runtime=SimpleNamespace(state={"messages": msgs})))
    assert "Run check_change first" in call([])
    stale = ToolMessage(content="READY (change 000000000000)\n...", tool_call_id="x", name="check_change")
    assert "changed after check_change" in call([stale])


def test_slack_card_names_the_app_for_a_code_change():
    from sre_agent.plugins.slack import target
    assert target({"args": {"file_path": "charts/apps/pulsar/values.yaml"}}) == "charts/apps/pulsar/values.yaml"
    assert target({"args": {"app": "voyager", "title": "t"}}) == "voyager (code/chart change)"


def test_remediation_agent_gets_the_sandbox_shell():
    from sre_agent.agent import CONTEXT_NS, ModelDeadline
    from sre_agent.plugins import Kit
    from sre_agent.plugins.remediation import ThreadSandbox, build_agent
    kit = Kit(model=FakeToolModel(messages=iter([])), fallback=[], deadline=ModelDeadline, context_ns=CONTEXT_NS)
    graph = build_agent(kit, 35, sandbox=ThreadSandbox())  # no cluster I/O
    tools_node = graph.nodes["tools"].bound
    names = set(tools_node.tools_by_name)
    assert {"execute", "check_change", "propose_change_pr", "read_file", "edit_file"} <= names
    assert "propose_fix_pr" not in names and "validate_fix" not in names
    assert "task" in names  # registered by Deep Agents, but HideTools keeps it from the model



def test_hide_tools_keeps_task_from_the_remediation_model():
    """Deep Agents registers `task` (a general-purpose sub-subagent); HideTools removes it from
    every model call and refuses it if called anyway."""
    from types import SimpleNamespace
    from sre_agent.plugins import HideTools
    hide = HideTools({"task"})
    tools = [SimpleNamespace(name=n) for n in ("task", "execute", "check_change")]
    req = SimpleNamespace(tools=tools, override=lambda tools: tools)

    async def handler(tools):
        return [t.name for t in tools]
    assert asyncio.run(hide.awrap_model_call(req, handler)) == ["execute", "check_change"]
    call = SimpleNamespace(tool_call={"name": "task", "id": "1", "args": {}})
    out = asyncio.run(hide.awrap_tool_call(call, None))
    assert "not available" in out.content


def test_remediation_progress_lines_are_short_and_skip_the_diff():
    from sre_agent.plugins.remediation import check_summary, install_summary
    ready = "READY (change 0123456789ab)\nFiles: M src/voyager/app.py\nChecks:\nPASS tests src/voyager: 3 passed\nDiff:\n```diff\n+x\n```"
    line = check_summary(ready)
    assert line.startswith(":white_check_mark: *Sandbox check:* READY (change 0123456789ab)")
    assert "PASS tests" in line and "+x" not in line                      # the diff stays on the card
    assert check_summary("FAILED (change 0123456789ab): fix it\nChecks:\nFAIL tests").startswith(":x:")
    assert check_summary("DUPLICATE: PR #3 already open").startswith(":repeat:")
    assert check_summary("some other text") is None
    out = "Release \"pulsar\" has been upgraded.\n[Command succeeded with exit code 0]"
    assert install_summary("helm upgrade --install pulsar repo/charts/apps/pulsar -n default --wait", out).startswith(
        ":white_check_mark: *vcluster install from the sandbox:* PASSED")
    assert "FAILED" in install_summary("cd repo && helm install x y", "Error: timed out\n[Command failed with exit code 1]")
    assert install_summary("helm template pulsar repo/charts/apps/pulsar", out) is None   # not an install


def test_one_incident_fixes_an_app_the_oldest_wins():
    from sre_agent.plugins.remediation import first_holder
    me = {"thread_id": "b", "created_at": "2026-12-09T06:26", "status": "busy"}
    older = {"thread_id": "a", "created_at": "2026-12-09T06:24", "status": "interrupted"}   # card waiting
    newer = {"thread_id": "c", "created_at": "2026-12-09T06:28", "status": "busy"}
    done = {"thread_id": "z", "created_at": "2026-12-09T05:00", "status": "idle"}          # finished: no hold
    assert first_holder(me, [me, older, newer, done]) == older
    assert first_holder(older, [me, older, newer]) is None
    assert first_holder(me, [me, done]) is None


def test_sandbox_is_locked_until_start_fix(monkeypatch):
    from types import SimpleNamespace
    from sre_agent.plugins import remediation as rm
    box = rm.ThreadSandbox()
    monkeypatch.setattr(rm, "thread_id", lambda: "t1")
    monkeypatch.setattr(box, "_client", lambda: SimpleNamespace(list_all_sandboxes=lambda **_: []))
    monkeypatch.setattr(box, "box", lambda tid=None: SimpleNamespace(execute=lambda c, timeout=None: SimpleNamespace(output="ran", exit_code=0)))
    out = box.execute("git clone x")
    assert out.exit_code == 1 and "start_fix" in out.output                     # nothing claimed yet
    assert box.download_files(["/app/work/a"])[0].error.startswith("no sandbox yet")
    box.cleared.add("t1")
    assert box.execute("git clone x").output == "ran"
    other = rm.ThreadSandbox()                                                  # a resumed run, another process
    monkeypatch.setattr(other, "_client", lambda: SimpleNamespace(list_all_sandboxes=lambda **_: ["claim-1"]))
    monkeypatch.setattr(other, "box", box.box)
    assert other.execute("ls").output == "ran"                                  # its claim exists: re-attach


def test_branch_names_say_what_changed():
    from sre_agent.plugins.remediation import change_kind
    assert change_kind("voyager", ["src/voyager/app.py"]) == "code"
    assert change_kind("pulsar", ["charts/apps/pulsar/templates/deployment.yaml"]) == "chart"
    assert change_kind("voyager", ["src/voyager/app.py", "charts/apps/voyager/values.yaml"]) == "change"


def test_image_tag_names_the_source_exactly(workcopy):
    from sre_agent.plugins.image_build import source_tag
    box = LocalBox(workcopy.parent)
    tag = source_tag(box, "voyager")
    assert re.fullmatch(r"src-[0-9a-f]{12}", tag)
    (workcopy / "src/voyager/__pycache__").mkdir(exist_ok=True)
    (workcopy / "src/voyager/__pycache__/x.pyc").write_bytes(b"\x00")
    assert source_tag(box, "voyager") == tag                       # caches don't change the image
    (workcopy / "src/voyager/app.py").write_text("def journey(r):\n    return 1\n")
    assert source_tag(box, "voyager") != tag                       # code does


def test_kaniko_job_is_fixed_and_unprivileged():
    from sre_agent.plugins.image_build import job_manifests
    cm, job = job_manifests("build-voyager-x", "voyager", "src-0123456789ab", b"tgz")
    spec = job["spec"]["template"]["spec"]
    args = spec["containers"][0]["args"]
    assert "--destination=registry.registry.svc.cluster.local:5000/voyager:src-0123456789ab" in args
    assert spec["automountServiceAccountToken"] is False and "privileged" not in str(spec)
    assert cm["binaryData"]["context.tar.gz"] == "dGd6"            # base64 of the context


def test_code_change_ships_only_with_its_own_image(workcopy):
    from langchain_core.messages import ToolMessage
    from sre_agent.plugins.image_build import guard, source_tag
    box = LocalBox(workcopy.parent)
    args = {"app": "voyager", "title": "t", "body": "b"}
    assert guard([], args, box) is None                              # nothing changed: nothing to build
    (workcopy / "src/voyager/app.py").write_text("def journey(r):\n    return r.get('pulse_rate')\n")
    assert "no image was built" in guard([], args, box)
    tag = source_tag(box, "voyager")
    built = [ToolMessage(content=f"BUILT localhost:5000/voyager:{tag}", tool_call_id="b1", name="build_image")]
    assert "set image.tag" in guard(built, args, box)                # built, but the chart still has the old tag
    (workcopy / "charts/apps/voyager/values.yaml").write_text(f'image:\n  tag: "{tag}"\n')
    assert source_tag(box, "voyager") == tag                         # the chart edit doesn't change the code's tag
    assert guard(built, args, box) is None


def test_image_build_needs_remediation():
    from dataclasses import replace
    from sre_agent.plugins import image_build
    from sre_agent.project import PROJECT
    with pytest.raises(ValueError, match="needs plugin remediation"):
        image_build.plugin(replace(PROJECT, plugins={"image_build": {"enabled": True}}), {})


def test_a_guard_turns_a_ready_check_into_failed_before_any_card():
    """The image-tag rule must bite at check_change, not only after a human approved the card."""
    from types import SimpleNamespace
    from langchain_core.messages import ToolMessage
    from sre_agent.plugins import Extension, PrGuards
    ext = Extension(pr_guard=lambda messages, args: "set image.tag first" if args.get("app") == "voyager" else None)
    mw = PrGuards("propose_change_pr", [ext], check_tool="check_change")
    ready = "READY (change 0123456789ab)\nFiles: M src/voyager/app.py\nDiff:\n+x"

    async def handler(_req):
        return ToolMessage(content=ready, tool_call_id="c", name="check_change")
    call = SimpleNamespace(tool_call={"name": "check_change", "id": "c", "args": {"app": "voyager"}}, state={"messages": []})
    out = asyncio.run(mw.awrap_tool_call(call, handler))
    assert out.content.startswith("FAILED (change 0123456789ab): set image.tag first") and "Files:" in out.content
    from sre_agent.plugins.remediation import checked_id
    assert checked_id(out.content) is None                               # propose_change_pr will refuse it
    call.tool_call["args"] = {"app": "pulsar"}
    assert asyncio.run(mw.awrap_tool_call(call, handler)).content == ready   # guard has nothing to say


def test_every_skill_has_valid_frontmatter():
    """Deep Agents silently SKIPS a skill whose frontmatter is not valid YAML (gitops-repo-map was
    skipped for 10 days: an unquoted ': ' in its description)."""
    from sre_agent.agent import CONTEXT_DIR
    for f in CONTEXT_DIR.rglob("SKILL.md"):
        meta = yaml.safe_load(f.read_text().split("---")[1])
        assert meta["name"] == f.parent.name, f
        assert isinstance(meta["description"], str) and len(meta["description"]) > 40, f
