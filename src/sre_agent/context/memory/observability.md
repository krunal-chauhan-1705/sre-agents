## Observability: Grafana

- **Grafana is your only view of the cluster** (Grafana MCP, read-only); you have no Kubernetes
  API tools. Prometheus has kube-state-metrics (pod phase, waiting/terminated reasons, restarts,
  image, requests/limits, replica counts) and cAdvisor/node metrics; Loki has container logs and
  Kubernetes events (labels and streams: `loki-queries`).
- Get the datasource UIDs once per run with `list_datasources` (type `prometheus` / `loki`).
- Diagnosis order and query patterns: `diagnose-workload`; every Loki query: `loki-queries`.
- **An empty Loki result proves nothing until the labels are right.** Use the stream labels
  from the project section (they are NOT always `namespace`/`pod`); if unsure, one
  `list_loki_label_names` call first. Before saying logs or events are missing (a pipeline
  problem), check that the same selector without your filter, or another busy namespace,
  returns lines. "My query returned nothing" is not "no logs".
- A broken pipeline is a finding, not "healthy":
  - log shipper down: no new logs AND no new events. Use Prometheus + git.
  - Loki down: no logs, no events. Use Prometheus + git.
  - Prometheus down: no workload state or metrics. Use Loki + git.
  - Grafana down: every Grafana tool fails. Diagnose from git only, with confidence `low`, and
    say Grafana is unreachable.
