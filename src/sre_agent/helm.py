"""Offline Helm helpers shared by the plugins: render a chart (before/after a change), diff the
rendered objects, read a chart's default values. Fixed argv, no cluster, no shell, bounded time."""
import difflib
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import yaml

from sre_agent import project
from sre_agent.project import CHARTS


def _helm_template(chart: Path, release: str, namespace: str) -> str:
    """Offline render. No cluster, no kubeconfig, no shell; fixed argv; bounded time."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(chart.parent),
           "KUBECONFIG": "/dev/null"}
    r = subprocess.run(["helm", "template", release, str(chart), "--namespace", namespace],
                       capture_output=True, text=True, timeout=30, env=env)
    if r.returncode != 0:
        raise ValueError(r.stderr.strip()[-1500:] or "helm template failed")
    return r.stdout


def _objects(rendered: str) -> dict[str, dict]:
    out = {}
    for doc in yaml.safe_load_all(rendered):
        if isinstance(doc, dict) and doc.get("kind"):
            out[f"{doc['kind']}/{doc.get('metadata', {}).get('name', '?')}"] = doc
    return out


def rendered_change(app: str, file_path: str, new_content: str, root=None, max_lines: int = 60) -> str:
    """Render the chart before and after the change; return the changed Kubernetes objects.

    Raises ValueError when the proposal renders with an error or changes nothing.
    """
    return rendered_changes(app, {file_path: new_content}, root=root, max_lines=max_lines)


def rendered_changes(app: str, files: dict[str, str | None], root=None, max_lines: int = 60) -> str:
    """rendered_change for several chart files at once (None = file deleted)."""
    root = root or project.GITOPS_DIR
    chart_dir, namespace = CHARTS[app].dir, CHARTS[app].namespace
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / app
        shutil.copytree(root / chart_dir, chart)
        before = _objects(_helm_template(chart, app, namespace))
        for file_path, new_content in files.items():
            target = chart / Path(file_path).relative_to(chart_dir)
            if new_content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(new_content)
        try:
            after = _objects(_helm_template(chart, app, namespace))
        except ValueError as e:
            raise ValueError(f"the proposed chart does not render: {e}") from None
    lines = diff_objects(before, after)
    if not lines:
        raise ValueError("the change has NO EFFECT on the rendered Kubernetes objects. In a wrapper "
                         "chart (one with `dependencies` in Chart.yaml) every value must be nested under "
                         "the dependency's name (e.g. `<dependency>:` -> `<key>:` -> ...); check the key path")
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)"]
    return "\n".join(lines)


WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "CronJob", "Job")


def _without_labels(obj: dict | None) -> dict:
    """The object minus labels/annotations (its own and its pod template's): a chart version bump
    rewrites `app.kubernetes.io/version` on every object, which buried the real change."""
    o = yaml.safe_load(yaml.safe_dump(obj or {}))
    for meta in (o.get("metadata") or {}, ((o.get("spec") or {}).get("template") or {}).get("metadata") or {}):
        meta.pop("labels", None)
        meta.pop("annotations", None)
    return o


def diff_objects(before: dict[str, dict], after: dict[str, dict]) -> list[str]:
    """Changed objects, workloads first, each diffed without label/annotation noise; objects
    whose only change is labels/annotations are collapsed into one summary line."""
    order = lambda k: (k.split("/")[0] not in WORKLOADS, k)  # noqa: E731
    lines, label_only = [], []
    for key in sorted(before.keys() | after.keys(), key=order):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if old and new and _without_labels(old) == _without_labels(new):
            label_only.append(key)
            continue
        lines += [f"~ {key}" if old and new else (f"+ {key} (new object)" if new else f"- {key} (removed)")]
        lines += list(difflib.unified_diff(yaml.safe_dump(_without_labels(old), sort_keys=True).splitlines(),
                                           yaml.safe_dump(_without_labels(new), sort_keys=True).splitlines(),
                                           lineterm="", n=1))[2:]
    if label_only:
        lines.append(f"~ labels/annotations only on {len(label_only)} objects: {', '.join(label_only[:6])}"
                     + (" ..." if len(label_only) > 6 else ""))
    return lines


def _show_values(chart: Path) -> dict:
    """`helm show values` of a local chart dir or .tgz: offline, fixed argv, bounded time."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(chart.parent)}
    r = subprocess.run(["helm", "show", "values", str(chart)], capture_output=True, text=True, timeout=30, env=env)
    if r.returncode != 0:
        raise ValueError(r.stderr.strip()[-500:] or "helm show values failed")
    return yaml.safe_load(r.stdout) or {}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _vendored(charts_dir: Path, name: str) -> Path | None:
    """A dependency vendored under charts/: an unpacked dir or a <name>-<version>.tgz."""
    if (charts_dir / name / "Chart.yaml").is_file():
        return charts_dir / name
    return next(iter(sorted(charts_dir.glob(f"{name}-*.tgz"))), None)


def _walk(values, keys: list[str]):
    """Follow a dotted path; a key may itself contain dots (e.g. "datasources.yaml")."""
    node, i, seen = values, 0, []
    while i < len(keys):
        if not isinstance(node, dict):
            raise ValueError(f"{'.'.join(seen)} is a {type(node).__name__}, not a map")
        for j in range(len(keys), i, -1):
            k = ".".join(keys[i:j])
            if k in node:
                node, i = node[k], j
                seen.append(k)
                break
        else:
            near = ", ".join(sorted(map(str, node))[:40])
            raise ValueError(f"no key {keys[i]!r} under {'.'.join(seen) or 'the top level'}; keys there: {near}")
    return node


def chart_values_text(app: str, path: str = "", root=None, max_lines: int = 120) -> str:
    root = root or project.GITOPS_DIR
    chart_dir = root / CHARTS[app].dir
    meta = yaml.safe_load((chart_dir / "Chart.yaml").read_text()) or {}
    deps = meta.get("dependencies") or []
    keys = [k for k in path.split(".") if k] if path else []
    if not deps:  # our own chart (apps): its values.yaml IS the default
        values, prefix, source = _show_values(chart_dir), "", f"{meta.get('name', app)} (this repo)"
    else:
        dep = deps[0]
        name = dep.get("alias") or dep["name"]
        vendored = _vendored(chart_dir / "charts", dep["name"])
        if vendored is None:
            raise ValueError(f"dependency {dep['name']} is not vendored under {CHARTS[app].dir}/charts/")
        with tempfile.TemporaryDirectory() as tmp:
            sub = vendored
            if vendored.suffix == ".tgz":
                with tarfile.open(vendored) as tf:
                    tf.extractall(tmp, filter="data")
                sub = next(Path(tmp).iterdir())
            values, prefix = _show_values(sub), name
            source = f"{dep['name']} {dep.get('version', '')} (vendored upstream chart)"
            # a nested subchart (e.g. prometheus -> alertmanager): its own defaults, overridden by
            # what the parent chart sets for it (Helm's merge order)
            if keys and (nested := _vendored(sub / "charts", keys[0])):
                nested_dir = nested
                if nested.suffix == ".tgz":
                    with tarfile.open(nested) as tf:
                        tf.extractall(Path(tmp) / "nested", filter="data")
                    nested_dir = next((Path(tmp) / "nested").iterdir())
                values = _merge(_show_values(nested_dir), values.get(keys[0]) or {})
                prefix = f"{name}.{keys[0]}"
                source += f", nested subchart {keys[0]}"
                keys = keys[1:]
    node = _walk(values, keys)
    where = ".".join(x for x in (prefix, ".".join(keys)) if x)
    head = (f"Defaults of {source}. Set these in {CHARTS[app].dir}/values.yaml under "
            f"`{where or '(top level)'}`" + ("; the wrapper's values.yaml overrides them." if deps else
                                             " (this chart's own values.yaml: these ARE the current values)."))
    if isinstance(node, dict) and not keys and len(yaml.safe_dump(node).splitlines()) > max_lines:
        body = "Top-level keys (pass one as `path` to see it): " + ", ".join(map(str, node))
    else:
        body = yaml.safe_dump(node, sort_keys=False).rstrip()
        lines = body.splitlines()
        if len(lines) > max_lines:
            body = "\n".join(lines[:max_lines]) + f"\n... ({len(lines) - max_lines} more lines: use a longer `path`)"
    return f"{head}\n{body}"
