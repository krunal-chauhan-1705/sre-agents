---
name: chart-change-pr
description: How to fix a Helm chart beyond one values change (a template, several chart files, a chart upgrade) inside your sandbox - find the broken rendered field, edit the chart, prove it renders, validates and installs in the throwaway vcluster, and propose it with propose_change_pr. Use when the diagnosis points at a chart's templates or files.
---

# Change a Helm chart in the sandbox

Your sandbox has `helm`, `kubectl` and `kubeconform`, and `KUBECONFIG` points at the throwaway
vcluster (admin there, nothing else: never the real cluster). The working copy is
`/app/work/repo`.

## 1. Find the broken field

- The ArgoCD app `repo/apps/<app>.yaml` gives the chart directory (`spec.source.path`) and the
  namespace (`spec.destination.namespace`). Read the chart's `Chart.yaml`, `values.yaml` and the
  template that renders the failing object.
- Render it as ArgoCD does: `helm template <app> repo/<chart dir> -n <namespace>`. Find the field
  the evidence points at (e.g. a probe path, port, env name) and the template line that produces it.
- `git -C repo log --oneline -5 -- <chart dir>` and `git -C repo show <sha>` for the suspect commit.
- Compare with what the app really does: its source directory in the repo (README, code) is the truth
  for endpoints, ports and env names.

## 2. Fix it, minimally

- Edit only the template or file that is wrong. If a value belongs in `values.yaml`, keep the
  template reading it from there. Upstream (vendored) charts are not edited: change the wrapper.
- `helm template ... | kubeconform -strict -summary -ignore-missing-schemas`: renders and valid.

## 3. Prove it in the vcluster

1. `helm upgrade --install <app> repo/<chart dir> -n <namespace> --create-namespace --wait --timeout 180s`
2. `kubectl -n <namespace> get pods`; on failure `kubectl describe pod` and `kubectl logs`.
   App images exist on the node, so the pods really start.
3. Clean up, pass or fail: `helm uninstall <app> -n <namespace>`.
If the install fails for a reason your change did not cause, say so and stop.

## 4. Check, then propose

1. `check_change(<app>)`: path rules, render + schema check, the rendered diff vs main. READY or
   what failed (at most 3 rounds). `DUPLICATE`: stop and return the existing fix.
2. `propose_change_pr(<app>, title, body)`. A human approves it.

Title: `fix(<app>): <what the fix does>`

```
## Alert
<alertname> in namespace <ns>, since <startsAt>

## Root cause
<which template/field rendered what, and why it is wrong>

## Evidence
- <source: tool + query> - <finding>
- <suspect commit sha + message, if any>

## Change
<files and the one-line idea of the fix>

## vcluster test
<helm install result: PASSED in Ns / FAILED with ...>
```
