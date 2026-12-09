"""The worker's own, narrow access to the real Kubernetes API: run a one-shot Job (with its input in
a ConfigMap) in a namespace where the worker's ServiceAccount has a Role for exactly that, read the
pod's log, delete both. Used by plugins (vcluster_test, image_build); fixed manifests, built in code.
"""
import asyncio
import contextlib
import logging
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)
K8S = "https://kubernetes.default.svc"
SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")


@contextlib.asynccontextmanager
async def client():
    headers = {"Authorization": f"Bearer {(SA / 'token').read_text().strip()}"}
    async with httpx.AsyncClient(verify=str(SA / "ca.crt"), headers=headers, timeout=30) as c:
        yield c


async def call(c: httpx.AsyncClient, method: str, path: str, **kw):
    r = await c.request(method, f"{K8S}{path}", **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:200]}")
    return r


async def active_jobs(c: httpx.AsyncClient, namespace: str, selector: str) -> int:
    items = (await call(c, "GET", f"/apis/batch/v1/namespaces/{namespace}/jobs",
                        params={"labelSelector": selector})).json()["items"]
    return sum(1 for j in items if (j.get("status") or {}).get("active"))


async def run_job(c: httpx.AsyncClient, namespace: str, configmap: dict, job: dict, deadline_s: int) -> tuple[bool, str]:
    """Create the ConfigMap and the Job, wait for it to finish (or the deadline), return
    (succeeded, pod log). Both objects are deleted afterwards, whatever happened."""
    name = job["metadata"]["name"]
    await call(c, "POST", f"/api/v1/namespaces/{namespace}/configmaps", json=configmap)
    try:
        await call(c, "POST", f"/apis/batch/v1/namespaces/{namespace}/jobs", json=job)
        st, end = {}, time.monotonic() + deadline_s
        while time.monotonic() < end:
            st = (await call(c, "GET", f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}")).json().get("status") or {}
            if st.get("succeeded") or st.get("failed"):
                break
            await asyncio.sleep(5)
        pods = (await call(c, "GET", f"/api/v1/namespaces/{namespace}/pods",
                           params={"labelSelector": f"job-name={name}"})).json()["items"]
        logs = ""
        if pods:
            r = await c.get(f"{K8S}/api/v1/namespaces/{namespace}/pods/{pods[0]['metadata']['name']}/log")
            logs = r.text if r.status_code < 400 else ""
        return bool(st.get("succeeded")), logs
    finally:
        for path in (f"/apis/batch/v1/namespaces/{namespace}/jobs/{name}",
                     f"/api/v1/namespaces/{namespace}/configmaps/{configmap['metadata']['name']}"):
            try:
                await c.delete(f"{K8S}{path}", params={"propagationPolicy": "Background"})
            except Exception:  # noqa: BLE001
                log.warning("could not delete %s", path)
