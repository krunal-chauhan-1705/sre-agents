"""Observability: the main agent's view of the cluster through the Grafana MCP server. Core.

Prometheus (kube-state-metrics for pod/workload state, cAdvisor/node metrics) and Loki (container
logs, Kubernetes events). Read-only: a Viewer token and --disable-write on the server. No
Kubernetes API access by design: when part of the pipeline is down, the agent says which signal
is missing. Skills: diagnose-workload, loki-queries.

project.yaml `observability`: grafana_mcp_url (default env GRAFANA_MCP_URL), drop_tools (tool
names not to offer the model).
"""
import os

from langchain_mcp_adapters.client import MultiServerMCPClient

from sre_agent.project import PROJECT


SETTINGS = PROJECT.section("observability")
# e.g. on sre-demo: query_loki_patterns -> 404 (pattern ingester off); query_loki_stats -> "entries: 0"
# for live streams (index-only); analyze_loki_labels audits label design, not incidents. Dropping
# tools also removes their schemas from every model call.
DROPPED = set(SETTINGS.get("drop_tools") or [])


async def load_tools() -> list:
    url = SETTINGS.get("grafana_mcp_url") or os.environ["GRAFANA_MCP_URL"]
    client = MultiServerMCPClient({"grafana": {"transport": "streamable_http", "url": url}})
    return [t for t in await client.get_tools() if t.name not in DROPPED]
