# sre-agents

A reusable SRE agent harness on a self-hosted LangGraph Agent Server (split API/queue). An alert
starts a run; the main agent diagnoses it and hands a fix to a fix agent; a human approves (HITL)
and merges the PR. **Core** = what every SRE agent needs. **Plugins** = optional features a
project switches on. **Project** = everything about one cluster/team: a few files that live with
that team's deployment (the agent's Helm chart), not in this repo or its image. One image serves
every project.

```
src/sre_agent/                 THE HARNESS (shared by every project)
  agent.py                     core graph: main agent, memory/skills from the Store, cost caps, fallback model
  alerts.py                    POST /alertmanager -> one run per incident, priority, cooldown
  observability.py             Prometheus + Loki via the Grafana MCP server
  gitops.py                    /gitops/ (git-sync checkout), recent_changes, chart_values
  helm_repair.py               helm-repair-agent: one values change -> validate -> PR (extensible)
  notify.py                    where updates go (the notifier plugins), /progress from the worker
  webhook.py                   the API server's routes: /alertmanager, /agent-events, /progress (+ plugins')
  project.py                   loads the project from SRE_PROJECT_DIR (the chart mounts it at /project)
  helm.py github.py k8s.py     shared helpers (offline helm render/diff, GitHub API, one-shot Jobs)
  context/                     AGENTS.md + memory/*.md (core memory), skills/, *-skills/ (subagents)
  plugins/                     OPTIONAL features
    __init__.py                the Plugin contract (tools, subagents, extensions, notifier, routes)
    slack/                     notifier: incident threads, approval cards, progress (else: Chat UI)
    vcluster_test/             extends helm-repair-agent: install the change in a throwaway vcluster first
    remediation/               remediation-agent: code / templates / several files, in an agent-sandbox pod
    image_build/               extends remediation-agent: build_image (Kaniko Job -> registry), the PR ships that tag
tests/                         no network, fake model; tests/project/ = a project fixture (sre-demo)
deploy/chat-ui/Dockerfile      Agent Chat UI for assistant sre_agent
```

## A project (lives with its deployment, not here)

The agent's Helm chart has a `project/` folder; the chart turns it into a ConfigMap mounted at
`/project` in both pods (`SRE_PROJECT_DIR=/project`). For sre-demo:
`sre-gitops/charts/infra/sre-agent/project/`.

```
project/
  project.yaml          gitops repo, fixable charts (+ source dirs), core settings (alerts,
                        observability, helm_repair, limits), plugins: each `enabled` + settings,
                        pointing at the chart's values.yaml (rendered with Helm `tpl`)
  context/PROJECT.md    the project's memory section: the cluster, the agent's own runtime, quirks
  context/apps.md       the apps catalog data: apps, source dirs, charts, who calls whom
```
A new project = the same chart and image, another release with its own `values.yaml` and
`project/`. Change a project = a commit there; ArgoCD syncs; pods restart (`projectRevision`).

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
