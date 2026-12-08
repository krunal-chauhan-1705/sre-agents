# sre-agents

A reusable SRE agent harness on a self-hosted LangGraph Agent Server (split API/queue). An alert
starts a run; the main agent diagnoses it with what the enabled **plugins** give it, and hands a
fix to a plugin's fix agent; a human approves (HITL) and merges the PR. Everything about one
cluster/team lives in a **project** directory, so a new project's agent is a new project dir,
not a code change.

```
src/sre_agent/                 THE HARNESS (shared by every project)
  agent.py                     core graph: main agent, memory/skills from the Store, cost caps, fallback model
  webhook.py                   the API server's routes + lifespans, collected from the plugins
  project.py                   loads the project (SRE_PROJECT=<name> or SRE_PROJECT_DIR=<dir>)
  plugins/__init__.py          the Plugin contract (tools, backend routes, subagents, memory, routes)
  plugins/alertmanager/        POST /alertmanager -> one run per incident, priority, cooldown
  plugins/slack/               incident threads, approval cards (HITL), /agent-events, /progress
  plugins/grafana/             Prometheus + Loki via the Grafana MCP server
  plugins/gitops/              /gitops/ (git-sync checkout), recent_changes, chart_values
  plugins/helm_repair/         helm-repair-agent: one values change -> validate, vcluster test, PR
  plugins/remediation/         remediation-agent: code / templates / several files, in an agent-sandbox pod
  helm.py github.py progress.py  shared helpers (offline helm render/diff, GitHub API, progress lines)
  context/                     AGENTS.md (core memory), memory/<plugin>.md, skills/, *-skills/ (subagents)
projects/sre-demo/             ONE PROJECT
  project.yaml                 gitops repo, fixable charts (+ their source dirs), plugins + settings, limits
  context/PROJECT.md           the project's memory section (cluster, own runtime, quirks)
  context/skills/apps-catalog/ project skills (a file with the same path as a harness one overrides it)
tests/                         no network, fake model
deploy/chat-ui/Dockerfile      Agent Chat UI for assistant sre_agent
```

## A new project

1. `cp -r projects/sre-demo projects/<name>` and edit `project.yaml`: `gitops_repo`, `charts`
   (only these can be fixed; never list the agent's own runtime), `plugins` (delete a block to
   switch a feature off) and each plugin's settings.
2. Rewrite `context/PROJECT.md` (the cluster, the agent's own runtime, quirks) and the project
   skills (e.g. `apps-catalog`: apps, source dirs, who calls whom).
3. Deploy the same image with `SRE_PROJECT=<name>`, or mount the project dir anywhere and set
   `SRE_PROJECT_DIR`. Secrets and endpoints stay in env (`MODEL`, `GITHUB_PAT`,
   `GRAFANA_MCP_URL`, `SLACK_*`, `AGENT_EVENTS_URL`, optional `AGENT_API_URL`).

## A new plugin

A module `sre_agent/plugins/<name>/` (or any importable module, listed by full path) with
`plugin(project, settings) -> Plugin`. Code only: its skills and memory text go in the harness
`context/` (memory: `context/memory/<name>.md`). Add it to a project's `plugins:` block.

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
