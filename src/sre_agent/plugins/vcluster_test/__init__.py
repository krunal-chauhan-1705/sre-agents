"""vcluster_test (plugin): helm-repair-agent installs a proposed values change into a throwaway
vcluster before the PR (tool test_in_vcluster); the card shows the verdict; FAILED = no PR.

The agent's worker (its ServiceAccount needs a Role for Jobs/ConfigMaps/pod logs in `namespace`)
creates a ConfigMap + Job in `namespace` on the REAL cluster. The Job mounts the vcluster's
kubeconfig Secret (`kubeconfig_secret`, written there by vCluster) and runs a FIXED
script: unpack the exact chart validate_fix checked (proposed file swapped in), create fixture
Secrets/ConfigMaps, `helm upgrade --install --wait` into the vcluster, report, clean up. The model
only supplies the file content; image, script and mounts are fixed here.
"""
import asyncio
import base64
import io
import json
import logging
import os
import re
import tarfile
import time
from pathlib import Path

import httpx
import yaml
from langchain.tools import tool
from langgraph.config import get_config

from sre_agent import project
from sre_agent.helm import _helm_template, _objects
from sre_agent.notify import post_progress
from sre_agent.project import CHARTS, PROJECT, App

log = logging.getLogger(__name__)

# project.yaml: plugins.vcluster_test
SETTINGS = PROJECT.plugins.get("vcluster_test") or {}
NAMESPACE = SETTINGS.get("namespace", "sbx")                         # where the Job runs (real cluster)
KUBECONFIG_SECRET = SETTINGS.get("kubeconfig_secret", "vc-sbx")      # written by vCluster (exportKubeConfig)
IMAGE = SETTINGS.get("image", "alpine/k8s:1.30.14")                  # kubectl + helm
HELM_TIMEOUT = 180                                 # helm --wait, seconds
JOB_DEADLINE = 300                                 # whole Job, seconds
K8S = "https://kubernetes.default.svc"
SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
PROMETHEUS = SETTINGS.get("prometheus_url")   # to see which Secrets/ConfigMaps exist (fixtures); unset = none

# Fixed test script (sh). Args: release namespace chart_dir helm_timeout
SCRIPT = r"""#!/bin/sh
set -u
APP="$1"; NS="$2"; CHART_DIR="$3"; TIMEOUT="$4"
export KUBECONFIG=/vc/config
mkdir -p /work && cd /work && tar -xzf /input/chart.tgz
start=$(date +%s)
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null 2>&1
if [ -s /input/fixtures.yaml ]; then kubectl apply -f /input/fixtures.yaml >/dev/null 2>&1; fi
if helm upgrade --install "$APP" "/work/$CHART_DIR" -n "$NS" --wait --timeout "${TIMEOUT}s" >/work/helm.log 2>&1; then
  STATUS=PASSED; else STATUS=FAILED; fi
SECS=$(( $(date +%s) - start ))
echo "=== HELM"; tail -n 8 /work/helm.log
if [ "$STATUS" = FAILED ]; then
  NOTREADY=$(kubectl -n "$NS" get pods --no-headers 2>/dev/null | awk '{split($2,a,"/"); if (a[1]!=a[2]) print $1}')
  echo "=== NOT READY"; kubectl -n "$NS" get pods --no-headers 2>/dev/null | awk '{split($2,a,"/"); if (a[1]!=a[2]) print}'
  echo "=== WARNINGS"
  for p in $NOTREADY; do
    kubectl -n "$NS" get events --field-selector "type=Warning,involvedObject.name=$p" \
      -o custom-columns=REASON:.reason,MESSAGE:.message --no-headers 2>/dev/null | sort -u | tail -5
  done
  for p in $NOTREADY; do echo "=== LOGS $p"; kubectl -n "$NS" logs "$p" --all-containers --tail=15 2>&1 | tail -15; done
fi
echo "=== WORKLOADS"; kubectl -n "$NS" get deploy,statefulset,daemonset -o wide 2>&1 | head -12
echo "SRE_TEST_RESULT status=$STATUS seconds=$SECS"
helm uninstall "$APP" -n "$NS" --wait --timeout 60s >/dev/null 2>&1
[ "$NS" = default ] || kubectl delete namespace "$NS" --wait=false >/dev/null 2>&1
exit 0
"""


def chart_tarball(app: str, file_path: str, new_content: str, root=None) -> bytes:
    """The chart validate_fix rendered, with the proposed file swapped in, as chart.tgz."""
    root = root or project.GITOPS_DIR
    chart_dir = CHARTS[app].dir
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for f in sorted((root / chart_dir).rglob("*")):
            if f.is_file():
                rel = f.relative_to(root).as_posix()
                data = new_content.encode() if rel == file_path else f.read_bytes()
                info = tarfile.TarInfo(rel)
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def referenced(objects: list[dict]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Secrets and ConfigMaps the workloads reference but the chart does NOT create: they must
    already exist in the real namespace. Returns ({secret: keys}, {configmap: keys})."""
    created = {(o["kind"], o["metadata"]["name"]) for o in objects if o.get("kind") in ("Secret", "ConfigMap")}
    secrets: dict[str, set[str]] = {}
    configmaps: dict[str, set[str]] = {}

    def note(kind, name, key=None):
        if not name or ((kind, name) in created):
            return
        bucket = secrets if kind == "Secret" else configmaps
        bucket.setdefault(name, set())
        if key:
            bucket[name].add(key)

    for o in objects:
        spec = (o.get("spec") or {}).get("template", {}).get("spec") or (o.get("spec") if o.get("kind") == "Pod" else None)
        if not spec:
            continue
        for s in spec.get("imagePullSecrets") or []:
            note("Secret", s.get("name"))
        for v in spec.get("volumes") or []:
            if v.get("secret"):
                note("Secret", v["secret"].get("secretName"))
                for it in v["secret"].get("items") or []:
                    note("Secret", v["secret"].get("secretName"), it.get("key"))
            if v.get("configMap"):
                note("ConfigMap", v["configMap"].get("name"))
                for it in v["configMap"].get("items") or []:
                    note("ConfigMap", v["configMap"].get("name"), it.get("key"))
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            for e in c.get("env") or []:
                ref = (e.get("valueFrom") or {})
                if ref.get("secretKeyRef"):
                    note("Secret", ref["secretKeyRef"].get("name"), ref["secretKeyRef"].get("key"))
                if ref.get("configMapKeyRef"):
                    note("ConfigMap", ref["configMapKeyRef"].get("name"), ref["configMapKeyRef"].get("key"))
            for ef in c.get("envFrom") or []:
                if ef.get("secretRef"):
                    note("Secret", ef["secretRef"].get("name"))
                if ef.get("configMapRef"):
                    note("ConfigMap", ef["configMapRef"].get("name"))
    return secrets, configmaps


def fixtures_yaml(namespace: str, secrets: dict, configmaps: dict, existing: set[tuple[str, str]]) -> str:
    """Dummy copies of referenced Secrets/ConfigMaps, ONLY for names that exist in the real
    namespace (from kube-state-metrics). A wrong name gets no fixture, so the test fails like
    production would. Values are dummies: real secrets never enter the sandbox."""
    docs = []
    for kind, refs in (("Secret", secrets), ("ConfigMap", configmaps)):
        for name, keys in sorted(refs.items()):
            if (kind, name) in existing:
                data = {k: "sre-agent-test-fixture" for k in sorted(keys)} or {"fixture": "sre-agent-test-fixture"}
                body = {"stringData": data} if kind == "Secret" else {"data": data}
                docs.append({"apiVersion": "v1", "kind": kind, "metadata": {"name": name, "namespace": namespace}, **body})
    return yaml.safe_dump_all(docs, sort_keys=False) if docs else ""


def job_manifests(name: str, app: str, chart_dir: str, namespace: str, chart_tgz: bytes, fixtures: str) -> tuple[dict, dict]:
    """The ConfigMap (inputs) and Job (fixed image, script and mounts) for one test."""
    labels = {"app.kubernetes.io/managed-by": "sre-agent", "sre-agent/test": app}
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels},
          "data": {"test.sh": SCRIPT, "fixtures.yaml": fixtures},
          "binaryData": {"chart.tgz": base64.b64encode(chart_tgz).decode()}}
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels},
           "spec": {"backoffLimit": 0, "activeDeadlineSeconds": JOB_DEADLINE, "ttlSecondsAfterFinished": 600,
                    "template": {"metadata": {"labels": labels}, "spec": {
                        "restartPolicy": "Never", "automountServiceAccountToken": False,
                        "containers": [{"name": "test", "image": IMAGE,
                                        "command": ["sh", "/input/test.sh", app, namespace, chart_dir, str(HELM_TIMEOUT)],
                                        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
                                        "volumeMounts": [{"name": "vc", "mountPath": "/vc", "readOnly": True},
                                                         {"name": "input", "mountPath": "/input", "readOnly": True}]}],
                        "volumes": [{"name": "vc", "secret": {"secretName": KUBECONFIG_SECRET, "items": [{"key": "config", "path": "config"}]}},
                                    {"name": "input", "configMap": {"name": name}}]}}}}
    return cm, job


def parse_result(logs: str) -> tuple[str, int | None]:
    """(PASSED|FAILED|UNAVAILABLE, seconds) from the script's last line."""
    m = re.search(r"SRE_TEST_RESULT status=(PASSED|FAILED) seconds=(\d+)", logs or "")
    return (m.group(1), int(m.group(2))) if m else ("UNAVAILABLE", None)


def excerpt(logs: str, max_lines: int = 45) -> str:
    """The useful part of the Job log for Slack and the agent. The script prints the most
    important part first (helm error, not-ready pods, warnings, logs), so keep the top."""
    lines = [ln for ln in (logs or "").splitlines() if not ln.startswith("SRE_TEST_RESULT")]
    return "\n".join(lines[:max_lines])


def slack_text(stage: str, app: str, file_path: str, status: str = "", seconds=None, details: str = "") -> str:
    if stage == "start":
        return (f":test_tube: *Testing the fix in vcluster `{NAMESPACE}`* before proposing it: "
                f"`helm upgrade --install {app}` with the proposed `{file_path}`, waiting up to {HELM_TIMEOUT}s for every workload to be Ready.")
    took = f" in {seconds}s" if seconds is not None else ""
    if status == "PASSED":
        return f":white_check_mark: *vcluster test PASSED*{took}: `{app}` installed and every workload became Ready.\n```{details[:1500]}```"
    if status == "FAILED":
        return (f":x: *vcluster test FAILED*{took}: this change will not be proposed as-is.\n"
                f"```{details[:2500]}```")
    return f":warning: *vcluster test could not run* ({details[:300]}); the fix will be marked NOT TESTED on the approval card."


async def _k8s(c: httpx.AsyncClient, method: str, path: str, **kw):
    r = await c.request(method, f"{K8S}{path}", **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:200]}")
    return r


async def _existing(namespace: str) -> set[tuple[str, str]]:
    """Secret/ConfigMap names in the real namespace, from kube-state-metrics (names only)."""
    found: set[tuple[str, str]] = set()
    if not PROMETHEUS:
        return found
    async with httpx.AsyncClient(timeout=15) as c:
        for kind, metric, label in (("Secret", "kube_secret_info", "secret"), ("ConfigMap", "kube_configmap_info", "configmap")):
            r = await c.get(f"{PROMETHEUS}/api/v1/query", params={"query": f'{metric}{{namespace="{namespace}"}}'})
            for s in r.json().get("data", {}).get("result", []):
                found.add((kind, s["metric"].get(label, "")))
    return found


async def run_test(app: str, file_path: str, new_content: str) -> dict:
    chart_dir, namespace = CHARTS[app].dir, CHARTS[app].namespace
    tgz = await asyncio.to_thread(chart_tarball, app, file_path, new_content)

    def render():  # the proposed chart, as helm will install it
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / app
            shutil.copytree(project.GITOPS_DIR / chart_dir, chart)
            (chart / Path(file_path).relative_to(chart_dir)).write_text(new_content)
            return list(_objects(_helm_template(chart, app, namespace)).values())

    secrets, configmaps = referenced(await asyncio.to_thread(render))
    try:
        existing = await _existing(namespace) if (secrets or configmaps) else set()
    except Exception as e:  # noqa: BLE001
        log.warning("fixture lookup failed: %s", e)
        existing = set()
    name = f"test-{app}-{int(time.time())}"
    cm, job = job_manifests(name, app, chart_dir, namespace, tgz, fixtures_yaml(namespace, secrets, configmaps, existing))
    headers = {"Authorization": f"Bearer {(SA / 'token').read_text().strip()}"}
    async with httpx.AsyncClient(verify=str(SA / "ca.crt"), headers=headers, timeout=30) as c:
        running = (await _k8s(c, "GET", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs",
                              params={"labelSelector": "app.kubernetes.io/managed-by=sre-agent"})).json()["items"]
        if any((j.get("status") or {}).get("active") for j in running):
            return {"status": "UNAVAILABLE", "seconds": None, "details": "another vcluster test is running"}
        await _k8s(c, "POST", f"/api/v1/namespaces/{NAMESPACE}/configmaps", json=cm)
        try:
            await _k8s(c, "POST", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs", json=job)
            deadline = time.monotonic() + JOB_DEADLINE + 30
            while time.monotonic() < deadline:
                st = (await _k8s(c, "GET", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{name}")).json().get("status") or {}
                if st.get("succeeded") or st.get("failed"):
                    break
                await asyncio.sleep(5)
            pods = (await _k8s(c, "GET", f"/api/v1/namespaces/{NAMESPACE}/pods",
                               params={"labelSelector": f"job-name={name}"})).json()["items"]
            logs = ""
            if pods:
                r = await c.get(f"{K8S}/api/v1/namespaces/{NAMESPACE}/pods/{pods[0]['metadata']['name']}/log")
                logs = r.text if r.status_code < 400 else ""
            status, seconds = parse_result(logs)
            details = excerpt(logs) if logs else "the test Job produced no output (not scheduled, image pull or quota?)"
            return {"status": status, "seconds": seconds, "details": details}
        finally:
            for kind, path in (("job", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{name}"),
                               ("configmap", f"/api/v1/namespaces/{NAMESPACE}/configmaps/{name}")):
                try:
                    await c.delete(f"{K8S}{path}", params={"propagationPolicy": "Background"})
                except Exception:  # noqa: BLE001
                    log.warning("could not delete test %s %s", kind, name)


def _get(m, key):
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


def tested(messages, file_path: str, new_content: str) -> tuple[str, int | None] | None:
    """The latest test_in_vcluster verdict for EXACTLY this file content, from the run's own
    message history (checkpointed, so it survives the approval pause). None = never tested."""
    calls = {}
    for m in messages or []:
        for tc in _get(m, "tool_calls") or []:
            a = tc.get("args") or {}
            if tc.get("name") == "test_in_vcluster" and a.get("file_path") == file_path and a.get("new_content") == new_content:
                calls[tc.get("id")] = True
    verdict = None
    for m in messages or []:
        if _get(m, "type") in ("tool", "ToolMessage") or m.__class__.__name__ == "ToolMessage":
            if _get(m, "tool_call_id") in calls:
                text = str(_get(m, "content") or "")
                mm = re.match(r"(PASSED|FAILED|UNAVAILABLE)(?: in (\d+)s)?", text)
                if mm:
                    verdict = (mm.group(1), int(mm.group(2)) if mm.group(2) else None)
    return verdict


def card_line(verdict) -> str:
    if verdict is None:
        return ":warning: NOT TESTED in vcluster (no test ran for this exact change)"
    status, seconds = verdict
    took = f" in {seconds}s" if seconds is not None else ""
    return {"PASSED": f":white_check_mark: Tested in vcluster {NAMESPACE}: PASSED{took} (every workload Ready)",
            "FAILED": f":x: Tested in vcluster {NAMESPACE}: FAILED{took} (the PR tool will refuse this)",
            }.get(status, ":warning: NOT TESTED: the vcluster test could not run")


@tool
async def test_in_vcluster(app: App, file_path: str, new_content: str) -> str:
    """Install the proposed change into the throwaway vcluster and wait until every workload
    is Ready (helm upgrade --install --wait). Call it after validate_fix returns VALID, with the
    same arguments you will give propose_fix_pr. PASSED: propose it. FAILED: read the errors, fix
    the draft and validate + test again, or report that no working fix was found. UNAVAILABLE:
    the test could not run; you may still propose (the card says NOT TESTED). Takes up to ~5 min."""
    try:
        from sre_agent.helm_repair import check_fix  # noqa: PLC0415
        await asyncio.to_thread(check_fix, app, file_path, new_content)
    except ValueError as e:
        return f"INVALID: {e}. Fix the draft and run validate_fix first."
    thread_id = str(get_config()["configurable"]["thread_id"])
    await post_progress(thread_id, slack_text("start", app, file_path))
    try:
        result = await run_test(app, file_path, new_content)
    except Exception as e:  # noqa: BLE001 - infrastructure problem, not a verdict on the fix
        log.exception("vcluster test failed to run")
        result = {"status": "UNAVAILABLE", "seconds": None, "details": str(e)[:300]}
    await post_progress(thread_id, slack_text("result", app, file_path, result["status"], result["seconds"], result["details"]))
    return f"{result['status']}" + (f" in {result['seconds']}s" if result["seconds"] is not None else "") + f"\n{result['details']}"


def plugin(project, settings: dict):
    from sre_agent.plugins import Extension, Plugin  # noqa: PLC0415

    def guard(messages, a):
        verdict = tested(messages, a.get("file_path", ""), a.get("new_content", ""))
        if verdict and verdict[0] == "FAILED":
            return "this exact change FAILED its vcluster test. Report the test errors instead."
        return None

    return Plugin(name="vcluster_test", extends={"helm-repair-agent": Extension(
        tools=[test_in_vcluster],
        prompt=(", then install it in the throwaway vcluster with test_in_vcluster (same arguments). "
                "If the test FAILED, fix the draft and validate + test again (at most 2 more times), "
                "or report that no working fix was found"),
        card_line=lambda messages, a: card_line(tested(messages, a.get("file_path", ""), a.get("new_content", ""))),
        pr_guard=guard,
    )})
