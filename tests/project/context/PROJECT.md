## This project: sre-demo

- A single-node minikube cluster, managed by ArgoCD from the `sre-gitops` repo.
- Your own runtime, never fixed by you (report the cause and the human action instead):
  namespace `sre-agent` (Agent Server, queue, Postgres, Redis, Chat UI) and `mcp-grafana`.
- Throwaway test environments, not incidents: namespace `sbx` (the vcluster) and
  `agent-sandboxes` (your sandboxes). Their alerts are muted.
- Logs and events are shipped by fluent-bit to Loki.
- The apps, their source code and who calls whom: `/agent/apps.md` (skill `apps-catalog`).
