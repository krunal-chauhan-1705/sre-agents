---
name: gitops-repo-map
description: How to find, live in the sre-gitops checkout (/gitops/), which ArgoCD app, Helm chart, values file and key path control a workload, and where a value's known-good setting comes from. Nothing is listed here: you discover it. Use before reading or changing any chart value.
---

# Find where a setting lives (discover, never assume)

This skill lists no workloads, keys or values on purpose: they change, and a remembered value
is a guess. Every answer comes from the repo, git history or the chart itself.

## 1. Workload -> ArgoCD app -> chart

- Apps with a catalog entry (`/gitops/catalog/<app>.yaml`, see `service-catalog`) name their
  `chart`, `argocd_app` and `source` directly: start there.
- `ls /gitops/apps/`: one ArgoCD Application per chart. Read the one for your workload:
  `spec.source.path` is the chart directory, `spec.destination.namespace` the namespace,
  `spec.source.helm.releaseName` the release. Pods and Deployments are named after the release
  (`<release>-...`), so match the alert's namespace + workload name to an app.
- If no app matches, the workload is not managed from this repo: say so, no PR.

## 2. What kind of chart it is: read `<chart dir>/Chart.yaml`

- **No `dependencies`**: our own chart. `values.yaml` holds every setting and its current
  value; `templates/` shows how a value renders (grep the key to see where it ends up, e.g. as
  an env var or a container field).
- **`dependencies`**: a wrapper around an upstream chart. Every setting sits under the
  dependency's name (or `alias`) in the wrapper's `values.yaml`; a key without that prefix is
  silently ignored by Helm. Upstream keys and defaults: `chart_values(<app>, "<path>")`.

## 3. Find the key path

1. `grep` the current values file for the setting (e.g. `memory`, `image`, `tag`, the name
   in the error message).
2. Not there: `chart_values(<app>, "<path>")` lists the upstream keys and defaults and tells you
   the full path to set in the wrapper (nested subcharts included). Start with an empty path
   to see the top-level keys if you don't know where it lives.
3. `validate_fix` is the final check: `NO EFFECT` means the path is wrong.

## 4. Where a value comes from (state the source in the PR)

In this order, never from memory:
1. **The causing commit's old value**: `recent_changes(<app>)` diff, the `-` line.
2. **The current file** at `/gitops/<chart dir>/values.yaml`.
3. **The upstream default**: `chart_values`.
4. **A measured need**: e.g. a memory limit sized from the last hours of usage in Prometheus
   (`max_over_time` of working set) with headroom. Say it is a judgement, not a restore.

If none applies, do not propose a value: explain what a human must decide.

## 5. Fixable or not

Fixable charts are exactly the `app` values that `validate_fix` and `propose_fix_pr` accept.
The agent's own runtime (namespace `sre-agent`, `mcp-grafana`) is never fixed by you.
