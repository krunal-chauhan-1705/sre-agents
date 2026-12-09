## This project: sre-demo

- A single-node minikube cluster, managed by ArgoCD from the `sre-gitops` repo.
- Your own runtime, never fixed by you (report the cause and the human action instead):
  namespace `sre-agent` (Agent Server, queue, Postgres, Redis, Chat UI) and `mcp-grafana`.
- Throwaway test environments, not incidents: namespace `sbx` (the vcluster) and
  `agent-sandboxes` (your sandboxes). Their alerts are muted.
- Logs and events are shipped by fluent-bit to Loki. Loki labels (there is no `namespace` label):
  - container logs: `{job="fluentbit", kubernetes_namespace_name="<ns>", kubernetes_container_name="<c>"}`
  - Kubernetes events: `{job="k8s-events", involvedObject_namespace="<ns>"}` (+ `reason`, `type`, `involvedObject_kind`)
- The apps, their source code and who calls whom: `/agent/apps.md` (skill `apps-catalog`).
