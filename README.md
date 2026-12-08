# sre-agents

A reusable SRE agent harness on a self-hosted LangGraph Agent Server (split API/queue). An alert
starts a run; the main agent diagnoses it and hands a fix to a fix agent; a human approves (HITL)
and merges the PR. **Core** = what every SRE agent needs. **Plugins** = optional features a
project switches on. **Project** = everything about one cluster/team, in its own directory, so a
new project's agent is a new project dir, not a code change.

```
src/sre_agent/                 THE HARNESS (shared by every project)
  agent.py                     core graph: main agent, memory/skills from the Store, cost caps, fallback model
  alerts.py                    POST /alertmanager -> one run per incident, priority, cooldown
  observability.py             Prometheus + Loki via the Grafana MCP server
  gitops.py                    /gitops/ (git-sync checkout), recent_changes, chart_values
  helm_repair.py               helm-repair-agent: one values change -> validate -> PR (extensible)
  notify.py                    where updates go (the notifier plugins), /progress from the worker
  webhook.py                   the API server's routes: /alertmanager, /agent-events, /progress (+ plugins')
  project.py                   loads the project (SRE_PROJECT=<name> or SRE_PROJECT_DIR=<dir>)
  helm.py github.py            shared helpers (offline helm render/diff, GitHub API)
  context/                     AGENTS.md + memory/*.md (core memory), skills/, *-skills/ (subagents)
  plugins/                     OPTIONAL features
    __init__.py                the Plugin contract (tools, subagents, extensions, notifier, routes)
    slack/                     notifier: incident threads, approval cards, progress (else: Chat UI)
    vcluster_test/             extends helm-repair-agent: install the change in a throwaway vcluster first
    remediation/               remediation-agent: code / templates / several files, in an agent-sandbox pod
projects/sre-demo/             ONE PROJECT
  project.yaml                 gitops repo, fixable charts (+ source dirs), core settings, plugins + settings
  context/PROJECT.md           the project's memory section (cluster, own runtime, quirks)
  context/apps.md              the apps catalog data (apps, source, chart, who calls whom); how to use it:
                               the harness skill apps-catalog. Any context file with the same path as a
                               harness one overrides it
tests/                         no network, fake model
deploy/chat-ui/Dockerfile      Agent Chat UI for assistant sre_agent
```

## A new project

1. `cp -r projects/sre-demo projects/<name>` and edit `project.yaml`: `gitops_repo`, `charts`
   (only these can be fixed; never list the agent's own runtime), the core blocks (`alerts`,
   `observability`, `helm_repair`, `limits`), and `plugins` (delete a block to switch it off).
2. Rewrite `context/PROJECT.md` (the cluster, the agent's own runtime, quirks) and
   `context/apps.md` (apps, source dirs, charts, who calls whom).
3. Deploy the same image with `SRE_PROJECT=<name>`, or mount the project dir anywhere and set
   `SRE_PROJECT_DIR`. Secrets and endpoints stay in env (`MODEL`, `GITHUB_PAT`,
   `GRAFANA_MCP_URL`, `SLACK_*`, `AGENT_EVENTS_URL`, optional `AGENT_API_URL`).

## A new plugin

A module `sre_agent/plugins/<name>/` (or any importable module, listed by full path) with
`plugin(project, settings) -> Plugin`: extra main-agent tools, subagents, `extends` for a core
subagent (tools, a prompt step, an approval-card line, a PR guard), a `notifier` (e.g. Teams
instead of Slack), routes, a lifespan. Code only: its skills and memory text go in the harness
`context/`. Switch it on in a project's `plugins:` block.

## Test

```sh
uv venv -p 3.12 .venv && uv pip install -p .venv/bin/python -e . pytest
.venv/bin/python -m pytest -q tests
```

## Build into minikube (no registry; the chart uses pullPolicy IfNotPresent)

`langgraph build` generates the Agent Server image from `langgraph.json` (base image, this
package, the custom routes, and `dockerfile_lines`, which adds the `helm` binary that
`validate_fix` uses for offline rendering). Point the Docker CLI at minikube's daemon so the
image lands straight in the cluster:

```sh
eval $(minikube docker-env)
langgraph build -t sre-agent:<tag>
minikube image build -t sre-agent-chat-ui:0.1.0 -f Dockerfile deploy/chat-ui   # -f is relative to the context
eval $(minikube docker-env -u)
```

Bump the tag in `sre-gitops/charts/infra/sre-agent/values.yaml` for every rebuild: the same tag
is never re-pulled.

## Secret (created by hand, never committed)

```sh
kubectl --context=minikube create ns sre-agent
kubectl --context=minikube -n sre-agent create secret generic sre-agent-secrets \
  --from-literal=api_key=<LangSmith API key> \
  --from-literal=OPENROUTER_API_KEY=<key> \
  --from-literal=GITHUB_PAT=<fine-grained PAT: sre-gitops only, Contents RW + Pull requests RW>
```

## Use

```sh
kubectl --context=minikube -n sre-agent port-forward svc/sre-agent-chat-ui 3000:3000      # Chat UI, approvals + edits
kubectl --context=minikube -n sre-agent port-forward svc/sre-agent-api-server 8123:80     # API / LangSmith Studio
```
