---
name: loki-queries
description: How to query this cluster's Loki correctly and cheaply through the Grafana MCP (container logs and Kubernetes events, label discovery, the ANSI status-code trap, health-check noise, what to do when Grafana/Loki/fluent-bit is down). Use before any Loki query.
---

# Loki queries on this cluster

How to query, not what exists: discover streams and containers live. Ignoring these rules
gives empty results that look like "healthy", or floods of tokens.

## Tools (Grafana MCP)

Loki is reached through Grafana. Get its datasource UID with `list_datasources` (type `loki`).

| Tool | Use it for |
|---|---|
| `query_loki_logs` | Everything: counts (metric LogQL, `queryType: "instant"`) and lines (`"range"`) |
| `list_loki_label_values` | Discover what exists: containers (`kubernetes_container_name`), namespaces, event reasons; and check whether a container logged at all (24h window) |
| `list_loki_label_names` | Only if a selector you expected returns nothing |

Call shape for `query_loki_logs`: `datasourceUid`, `logql`, `startRfc3339`, `endRfc3339`
(relative values like `"now-30m"` and `"now"` work), `limit` (always set; at most 20 for
lines), `queryType`.

## Quoting

LogQL strings take **double quotes or backticks only**. Single quotes are a parse error
(`invalid char literal`): write `{kubernetes_container_name="<container>"}`.

## Streams and labels

- `job="fluentbit"`: container logs. Select with `kubernetes_namespace_name` and
  `kubernetes_container_name`. Don't hard-code container names: list them with
  `list_loki_label_values` (`labelName: "kubernetes_container_name"`) for the namespace.
- `job="k8s-events"`: Kubernetes events, labels `involvedObject_namespace`,
  `involvedObject_kind`, `type`, `reason` (query pattern in `diagnose-workload`).
- `kubernetes_pod_name` changes on every restart; avoid it.
- A selector that returns nothing: check the label values over 24h before concluding the
  service has no logs. Absence of logs is not absence of a service.

## Status codes: the ANSI trap

Some web servers colour non-2xx access lines; the colour reset sits right before the closing
quote. Match status codes as quote-space-code-space: `|~ "\" 5[0-9][0-9] "`. A pattern
anchored on `HTTP/1.1" 5..` misses every error.

## Count first, then lines

1. Count (one call, about 50 tokens however many lines match), `queryType: "instant"`:
   `sum by (kubernetes_container_name) (count_over_time({kubernetes_namespace_name="<ns>"} |~ "Traceback|level=error|panic|\" 5[0-9][0-9] " [15m]))`
2. Then at most 20 lines of ONE container, without health checks, extracting only the app
   message: `{kubernetes_namespace_name="<ns>", kubernetes_container_name="<container>"} !~ "/health" |~ "Traceback|Error|error|\" 5[0-9][0-9] " | json log="log" | line_format "{{.log}}"`
   Use `| json log="log"`, not bare `| json` (which returns the whole kubernetes blob).

## Windows

Default to the last 15-30 minutes around the alert's `startsAt`. Always pass a limit.

## When Grafana, Loki or fluent-bit is the broken component

Every Loki query fails or returns nothing new when Grafana, Loki or fluent-bit is down. That
is not "no errors". Say in the evidence that logs and events are unavailable, and diagnose
from Prometheus (if Grafana is up) and git.

## What is not in the logs

Response bodies are usually not logged: detect an upstream failure from status codes. There
are no trace ids: correlate services by timestamp + status.
