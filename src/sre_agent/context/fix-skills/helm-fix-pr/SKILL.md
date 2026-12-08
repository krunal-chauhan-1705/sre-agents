---
name: helm-fix-pr
description: How to write the minimal Helm values change and the PR for it with propose_fix_pr, with every value taken from a live source (causing commit, current file, chart defaults), never from memory. Use for every fix proposal.
---

# Propose a Helm values fix

1. Read the current file `/gitops/<chart dir>/values.yaml` (chart dir: `gitops-repo-map`
   if the diagnosis didn't name it). If the chart wraps an upstream chart (`dependencies` in
   its `Chart.yaml`), every value is nested under the dependency name: keep that nesting, or
   Helm ignores the change. Unknown key path or default: `chart_values(<app>, "<path>")`.
2. Build `new_content` = the current file with ONLY the keys the fix needs changed. Keep every
   other line, comment and the key order identical. Every value you write must come from a
   live source, in this order: the causing commit's old value (`recent_changes`), the current
   file, the upstream default (`chart_values`), or a measured need (state the numbers). Never a
   value from memory or from an example. Name the source in the PR body (Change section).
3. In ONE turn, write the draft to `/drafts/<chart>-<file name>` (scratch, visible to the human
   in Chat UI) and call `validate_fix` with the same arguments you will give `propose_fix_pr`.
   - `VALID`: check the rendered change is the one you intended (right object, right field).
   - `DUPLICATE`: the same file already has an open PR, is already fixed on main, or has a fix
     waiting for approval in another incident (one fault often raises several alerts). Stop:
     do not call `propose_fix_pr`; report the existing fix.
   - `INVALID ... NO EFFECT`: the key path is wrong (usually missing the chart-name nesting in
     `charts/infra/*`). Fix it and validate again.
   - `INVALID ... does not render`: fix the YAML/values and validate again.
   Stop after 3 failed validations and report why instead of proposing.
4. Call `test_in_vcluster` with the same arguments. It installs the chart with your change into
   the throwaway vcluster `sbx` and waits for every workload to be Ready (up to ~5 min); the SRE
   team sees "testing" and the result in Slack.
   - `PASSED`: go on to step 5.
   - `FAILED`: the output has the helm error, events and pod logs. If they show your change is
     wrong, fix the draft and repeat steps 3-4 (at most 2 more times). If they show an
     environment problem unrelated to your change, say so and stop. `propose_fix_pr` refuses a
     change whose test FAILED.
   - `UNAVAILABLE`: the test could not run; propose anyway (the card says NOT TESTED).
5. Call `propose_fix_pr` once with exactly the validated and tested arguments:
   - `app`: the chart (one of the values the tool's `app` argument accepts)
   - `file_path`: `<chart dir>/values.yaml`
     (relative to the repo root, no `/gitops/` prefix)
   - `new_content`: the complete file
   - `title`: `fix(<chart>): <change> (<old> -> <new>)`
   - `body`: the template below (the tool appends the sre-agent thread id)
6. The human sees the test result, the values diff and the rendered Kubernetes change, then may approve,
   edit or reject. If rejected, report that no PR was opened, with the
   reviewer's reason. Never retry a rejected proposal.
7. Return the PR URL exactly as the tool returned it, or the reason there is none.

## PR body template

```
## Alert
<alertname> in namespace <ns>, since <startsAt>

## Root cause
<one or two sentences>

## Evidence
- <source: tool + query/resource> - <finding>
- <suspect commit sha + message, if any>
- <earlier incidents, if any: "earlier PR #N" (never "open"/"merged": only validate_fix knows)>

## Change
`<full.key.path>: <old> -> <new>` in `<file_path>`. Value source: <causing commit / current file / chart default / measured>. Minimal: no other keys touched.

## vcluster test
<PASSED in Ns / NOT TESTED (reason), from test_in_vcluster>

## Rendered change (helm template)
<the object and field from validate_fix>

## Rollback
Revert this PR; ArgoCD re-syncs the previous value.
