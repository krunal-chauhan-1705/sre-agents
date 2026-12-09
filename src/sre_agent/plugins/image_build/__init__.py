"""image_build (plugin, needs `remediation`): remediation-agent builds the fixed app image before
the PR, so the vCluster can run the real fix and the PR can ship the tested image.

    sandbox: fix + tests ─► build_image(app) ─► Kaniko Job (ns image-builds) ─► registry
        ─► agent installs the chart with that image into the vCluster, calls it, reads the logs
        ─► PR = code change + the chart's image.tag set to that build ─► merge ─► ArgoCD runs it

The image is tagged by its source: `src-<git tree hash of the app's source dir>`, so a tag names
exactly one code state. Kaniko runs as root in its own container, so it never runs in a sandbox:
the worker starts it in its own namespace with the build context in a ConfigMap (fixed manifests,
no ServiceAccount token, quota-bound). The model chooses only the app.

Settings: namespace, kaniko_image, push_registry (Kaniko pushes here), pull_registry (the node pulls
from here; the chart's image.repository is <pull_registry>/<app>).
"""
import asyncio
import base64
import logging
import re
import shlex

import httpx
from langchain.tools import tool

from sre_agent import k8s
from sre_agent.notify import post_progress
from sre_agent.plugins import Extension, Plugin
from sre_agent.plugins import remediation as rem
from sre_agent.plugins.remediation import NAME, snapshot, stage, thread_id
from sre_agent.project import CHARTS, PROJECT, App

log = logging.getLogger(__name__)
SETTINGS = PROJECT.plugins.get("image_build") or {}
NAMESPACE = SETTINGS.get("namespace", "image-builds")
KANIKO = SETTINGS.get("kaniko_image", "gcr.io/kaniko-project/executor:v1.23.2")
PUSH = SETTINGS.get("push_registry", "registry.registry.svc.cluster.local:5000")
PULL = SETTINGS.get("pull_registry", "localhost:5000")
BUILD_DEADLINE = 600
MAX_CONTEXT = 900_000            # bytes; a ConfigMap holds at most ~1 MiB
# Kaniko pushes an OCI image manifest; the registry answers 404 unless the Accept header names it
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.oci.image.index.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json",
                  "application/vnd.docker.distribution.manifest.list.v2+json")
BUILT = re.compile(r"^BUILT (\S+):(src-[0-9a-f]{12})", re.M)


def source_tag(box, app: str, repo: str | None = None) -> str:
    """`src-` + the git tree hash of the app's source dir in the working copy (staged), 12 hex."""
    q, src = shlex.quote(repo or rem.REPO), shlex.quote(CHARTS[app].source)
    stage(box, repo)
    r = box.execute(f"git -C {q} write-tree --prefix={src}/")
    tree = (r.output or "").strip().splitlines()[-1] if r.exit_code == 0 else ""
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise ValueError(f"cannot hash {CHARTS[app].source}: {(r.output or '').strip()[-300:]}")
    return f"src-{tree[:12]}"


def build_context(box, app: str, repo: str | None = None) -> bytes:
    """The app's source dir (what its Dockerfile builds), tar.gz, from the sandbox."""
    src = f"{repo or rem.REPO}/{CHARTS[app].source}"
    path = f"/app/work/.build-{app}.tar.gz"
    r = box.execute(f"tar czf {shlex.quote(path)} --exclude=__pycache__ --exclude=.pytest_cache "
                    f"--exclude=.git -C {shlex.quote(src)} .")
    if r.exit_code != 0:
        raise ValueError(f"cannot pack {src}: {(r.output or '').strip()[-300:]}")
    (resp,) = box.download_files([path])
    if resp.error or resp.content is None:
        raise ValueError(f"cannot read the build context: {resp.error}")
    if len(resp.content) > MAX_CONTEXT:
        raise ValueError(f"build context is {len(resp.content)} bytes; at most {MAX_CONTEXT}")
    return resp.content


def job_manifests(name: str, app: str, tag: str, context: bytes) -> tuple[dict, dict]:
    labels = {"app.kubernetes.io/managed-by": "sre-agent", "sre-agent/build": app}
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "labels": labels},
          "binaryData": {"context.tar.gz": base64.b64encode(context).decode()}}
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": labels}, "spec": {
        "backoffLimit": 0, "activeDeadlineSeconds": BUILD_DEADLINE, "ttlSecondsAfterFinished": 600,
        "template": {"metadata": {"labels": labels}, "spec": {
            "restartPolicy": "Never", "automountServiceAccountToken": False,
            "containers": [{"name": "kaniko", "image": KANIKO, "args": [
                "--context=tar:///ctx/context.tar.gz", "--dockerfile=Dockerfile",
                f"--destination={PUSH}/{app}:{tag}", "--insecure", "--verbosity=warn"],
                "volumeMounts": [{"name": "ctx", "mountPath": "/ctx", "readOnly": True}]}],
            "volumes": [{"name": "ctx", "configMap": {"name": name}}]}}}}
    return cm, job


async def exists(app: str, tag: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.head(f"http://{PUSH}/v2/{app}/manifests/{tag}",
                             headers={"Accept": ", ".join(MANIFEST_TYPES)})
            return r.status_code == 200
    except httpx.HTTPError:
        return False


@tool
async def build_image(app: App) -> str:
    """Build the app's container image from your sandbox working copy (its source dir and
    Dockerfile) and push it to the cluster's registry. Call it after the app's tests pass. Returns
    `BUILT <image>:<tag>` (then set the chart's image.tag to <tag> in your working copy and install
    the chart into the vcluster with it) or `FAILED` with the build log. The tag names the exact
    source, so any later code edit needs a new build."""
    if not CHARTS[app].source:
        return f"ERROR: {app} has no source code in the repo; nothing to build."
    tid = thread_id()
    try:
        tag = await asyncio.to_thread(source_tag, rem.SANDBOX, app)
        image = f"{PULL}/{app}"
        if await exists(app, tag):
            return f"BUILT {image}:{tag} (already in the registry: same source)"
        context = await asyncio.to_thread(build_context, rem.SANDBOX, app)
    except ValueError as e:
        return f"ERROR: {e}"
    await post_progress(tid, f":building_construction: *Building image* `{image}:{tag}` from the sandbox change (Kaniko)…")
    cm, job = job_manifests(f"build-{app}-{tag[4:]}-{tid.replace('-', '')[:6]}", app, tag, context)
    try:
        async with k8s.client() as c:
            ok, logs = await k8s.run_job(c, NAMESPACE, cm, job, BUILD_DEADLINE + 30)
    except Exception as e:  # noqa: BLE001
        ok, logs = False, f"could not run the build Job: {e}"
    tail = "\n".join(logs.strip().splitlines()[-25:])
    if ok and await exists(app, tag):
        await post_progress(tid, f":white_check_mark: *Image built:* `{image}:{tag}`")
        return f"BUILT {image}:{tag}"
    await post_progress(tid, f":x: *Image build failed* for {app}\n```\n{tail[-1500:]}\n```")
    return f"FAILED: the image did not build.\n{tail}"


# --- card line and PR guard (read the history; the guard also looks into the sandbox) ---

def last_build(messages, app: str) -> str | None:
    """The tag of the last successful build_image for this app in the history, or None."""
    for m in reversed(messages or []):
        name = getattr(m, "name", None) or (m.get("name") if isinstance(m, dict) else None)
        if name == "build_image":
            content = getattr(m, "content", None) or (m.get("content") if isinstance(m, dict) else "")
            hit = BUILT.search(content if isinstance(content, str) else str(content))
            if hit and hit.group(1).endswith(f"/{app}"):
                return hit.group(2)
    return None


def card_line(messages, args: dict) -> str | None:
    tag = last_build(messages, args.get("app", ""))
    return f":building_construction: Image built from this change: `{PULL}/{args.get('app')}:{tag}`" if tag else None


def guard(messages, args: dict, box=None, repo: str | None = None) -> str | None:
    """A code change ships only with the image built from exactly that code, set in the chart."""
    app = args.get("app", "")
    if app not in CHARTS or not CHARTS[app].source:
        return None
    box = box or rem.SANDBOX
    try:
        snap = snapshot(box, repo)
        if not any(p.startswith(f"{CHARTS[app].source}/") for _s, p in snap["files"]):
            return None                                   # no code change: nothing to build
        tag = source_tag(box, app, repo)
    except ValueError as e:
        return f"could not check the image for {app}: {e}"
    if last_build(messages, app) != tag:
        return f"the code changed but no image was built from it (expected tag {tag}): call build_image({app}) first."
    values = f"{repo or rem.REPO}/{CHARTS[app].dir}/values.yaml"
    if box.execute(f"grep -q {shlex.quote(tag)} {shlex.quote(values)}").exit_code != 0:
        return f"set image.tag: \"{tag}\" in {CHARTS[app].dir}/values.yaml so the PR ships the tested image."
    return None


PROMPT_STEP = (
    " For an app code fix: after the app's tests pass, call build_image(app); set the chart's "
    "image.tag to the returned tag in your working copy; install the chart into the vcluster with it "
    "(helm upgrade --install --wait), call the endpoint the evidence names (e.g. kubectl run a curl "
    "pod in the vcluster), and read the pod logs for errors before check_change; uninstall after. "
    "A code change is only accepted with its own image tag in the chart."
)


def plugin(project, settings: dict) -> Plugin:
    if "remediation" not in project.enabled_plugins:
        raise ValueError("plugin image_build needs plugin remediation (it extends remediation-agent)")
    return Plugin(name="image_build", extends={NAME: Extension(
        tools=[build_image], prompt=PROMPT_STEP, card_line=card_line, pr_guard=guard,
        description=(" For a code fix it also builds the app image and sets the chart's image.tag to it,"
                     " so its PR touches the code AND the chart's values file: don't restrict it to code."))})
