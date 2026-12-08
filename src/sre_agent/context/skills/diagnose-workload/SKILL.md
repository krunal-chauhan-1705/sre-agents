---
name: diagnose-workload
description: Step order and query patterns for diagnosing any alert on a workload, node or the monitoring pipeline (workload state from kube-state-metrics, Kubernetes events and logs from Loki, recent git changes). Workloads and values are discovered live, never assumed. Use for every alert.
---

# Diagnose a workload

Everything goes through the Grafana MCP. Get the datasource UIDs once per run with
`list_datasources` (type `prometheus` and `loki`) and pass them as `datasourceUid`.
Prometheus: `query_prometheus`, `queryType: "instant"`, `endTime: "now"`. Loki:
`query_loki_logs`. Go in this order and stop once one root cause explains the alert.
Replace `<ns>`, `<pod>`, `<container>`, `<app>` with what the alert and your queries name.

## 1. Workload state (Prometheus, kube-state-metrics)

Always wrap in `max by (...)`: raw series carry many noise labels.

| Question | PromQL |
|---|---|
| Who is stuck or crashed, and why | `max by (pod,container,reason) (kube_pod_container_status_waiting_reason{namespace="<ns>"} == 1) or max by (pod,container,reason) (kube_pod_container_status_last_terminated_reason{namespace="<ns>"} == 1)` |
| Restarts | `max by (pod,container) (increase(kube_pod_container_status_restarts_total{namespace="<ns>"}[30m])) > 0` |
| Running image | `max by (pod,container,image_spec) (kube_pod_container_info{namespace="<ns>"})` |
| Requests / limits | `max by (pod,container,resource) (kube_pod_container_resource_limits{namespace="<ns>"})` (and `_requests`) |
| Pod phase / not ready | `max by (pod,phase) (kube_pod_status_phase{namespace="<ns>"} == 1)`; `max by (pod,container) (kube_pod_container_status_ready{namespace="<ns>"} == 0)` |
| Memory / CPU used | `max by (pod) (container_memory_working_set_bytes{namespace="<ns>",pod=~"<pod prefix>.*"})`, `max by (pod) (rate(container_cpu_usage_seconds_total{namespace="<ns>",pod=~"<pod prefix>.*"}[5m]))`. If the `container` label is empty on these cAdvisor series, select by `pod` |
| Usage trend (before resizing anything) | `max_over_time(<the usage query>[6h:5m])` |
| Replicas short | `max by (deployment) (kube_deployment_spec_replicas{namespace="<ns>"} - kube_deployment_status_replicas_available{namespace="<ns>"}) > 0`; DaemonSets: `kube_daemonset_status_number_unavailable` |
| What runs in a namespace | `count by (pod) (kube_pod_info{namespace="<ns>"})` |

The first query usually names the failure class (`ImagePullBackOff`, `CreateContainerConfigError`,
`CrashLoopBackOff`, `OOMKilled`). Waiting series only exist while a container is waiting.

## 2. Events (Loki, `job="k8s-events"`)

Events carry the exact error text (missing Secret, image not found, probe failures, failed
scheduling, OOM kills). Warnings for the namespace, at most 20:

`{job="k8s-events", involvedObject_namespace="<ns>", type="Warning"} | json | line_format "{{.lastTimestamp}} {{.involvedObject_kind}}/{{.involvedObject_name}} {{.reason}} x{{.count}}: {{.message}}"`

Narrow with `|= "<pod or object name>"`. ArgoCD events are in namespace `argocd`
(`involvedObject_kind="Application"`). If fluent-bit or Loki is the broken component, there
are no new events: skip to step 4.

## 3. Logs (Loki, `job="fluentbit"`)

Follow `loki-queries`: count errors first, then at most 20 lines of the one container that
matters. Skip for config/image failures where the container never started.

## 4. What changed, and where the setting lives

`recent_changes(<app>)` lists recent commits to that chart with diffs; a commit shortly before
the alert's `startsAt` that changes a related value is the prime suspect, and its `-` line is
the previous value. Use `gitops-repo-map` to find the chart for a workload and the key path,
and `chart_values` for keys/defaults that are not in our values file.

## Cluster, node, pipeline and event alerts

| Alert | First query |
|---|---|
| `NodeMemoryHigh` / `NodeCPUHigh` | top consumers: `topk(5, max by (namespace,pod) (container_memory_working_set_bytes{pod!=""}))` / the CPU equivalent with `rate(...[5m])` |
| `NodeDiskSpaceLow` / `NodeDiskFillingIn6h` | `min by (mountpoint) (node_filesystem_avail_bytes / node_filesystem_size_bytes)` on real filesystems; usually old images or logs: a human action, never a PR |
| `NodeNotReady`, `NodePressure`, `NodeUnschedulable` | `max by (condition,status) (kube_node_status_condition == 1)`, then `{job="k8s-events", involvedObject_kind="Node"}` |
| `KubeWarningEvents` / `KubeInfoEvents` | events (step 2) with the alert's `reason` and `namespace` |
| `PodProbeFailures` / `PodNotReady` | `reason="Unhealthy"` events: which pod, liveness or readiness, timeout or HTTP error |
| `ArgoCDSyncFailing` (a commit never deployed; the live app runs the old version) | the sync error in the controller logs: `{kubernetes_namespace_name="argocd", kubernetes_container_name="application-controller"} \|= "application=<app>" \|~ "Sync operation to .* failed\|Retrying operation" \| json log="log" \| line_format "{{.log}}"`; the message is the API's rejection. Then `recent_changes(<app>)` (ArgoCD app name = chart name) |
| `ArgoCDAppProblem` | `{job="k8s-events", involvedObject_kind="Application"} \|= "<app>"`: the last health messages |
| `TargetDown`, `KubeStateMetricsMissing`, `PrometheusRuleFailures` | the monitoring pipeline is broken: say which alerts are blind until it is back |
| PVC / PV alerts | events with `involvedObject_kind="PersistentVolumeClaim"` |
| Replica / rollout / job alerts | step 1 for that namespace, then step 2 |

## Cross-service rule

A service failing with 5xx because of something it calls is a symptom. Find what it calls in
the apps catalog (`/agent/apps-catalog.md`, in your memory); for an app not listed, in its chart
(`grep -i "url\|host\|endpoint" <chart dir>/values.yaml` and its templates' env). Then check
that upstream service's state, logs and recent changes before blaming the caller. The chart
you fix is the upstream's, not the caller's.

## Failure class -> where to look

| Symptom | Look at (key path via `gitops-repo-map`, value via its section 4) |
|---|---|
| App errors / 5xx right after a commit | the value that commit changed in that app's chart (feature or fault toggles, URLs, env) |
| OOMKilled / near memory limit | the memory limit; check the usage trend before raising it |
| ImagePullBackOff / ErrImagePull | the image repository/tag/pull policy vs the running `image_spec` |
| CreateContainerConfigError | a Secret/ConfigMap name; the event names the missing one |
| Pending | requests vs node capacity, or a PVC that can't bind; the event says which |
| ArgoCD sync rejected | the value named in the API error (e.g. requests above limits) |
| Crash right after a commit | a config value in that chart; the container's last log lines |
