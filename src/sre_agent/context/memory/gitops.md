## Deployment: GitOps (plugin `gitops`)

- Everything is deployed by ArgoCD from the GitOps repo. Its `main` branch is mounted read-only
  at `/gitops/` and kept in sync every 30s. If `/gitops/` is empty, say the checkout is
  unavailable and diagnose from the cluster only.
- Which chart/app owns a workload, and where a setting lives: `gitops-repo-map`
  (`/gitops/apps/*.yaml`, `Chart.yaml`, `values.yaml`).
- What changed, and the old value: `recent_changes(<app>)` (the chart and the app's source).
- Upstream keys and defaults: `chart_values(<app>, "<path>")`.
- Fixes reach the cluster only by PR -> human merge -> ArgoCD sync.
