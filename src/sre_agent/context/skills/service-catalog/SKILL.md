---
name: service-catalog
description: How to use the app catalog in the GitOps checkout (/gitops/catalog/) to find an app's source code, chart, tests and the services it calls or is called by, and how to check those edges against live evidence. Use for any app alert, any error that may come from another service, and before reading app code.
---

# Service catalog (read live, never assumed)

The catalog lists no apps here on purpose: `/gitops/catalog/` is the source of truth and
changes with the repo. One file per app: `<app>.yaml`.

## Read it

1. `ls /gitops/catalog/`, then read the entry for the alert's workload (match the name to
   the alert's pod/container/app label).
2. The entry gives:
   - `source`: the app code directory (`none` = no code in this repo, only a chart).
     Read its `README.md` before the code.
   - `chart` and `argocd_app`: where its settings live (then `gitops-repo-map`).
   - `test` / `build`: how the code is tested and built.
   - `depends_on`: the services this app **calls**, with `call`, `configured_by` (the chart
     key that holds the address) and `failure` (what a failure looks like from this side).
3. Callers are not listed: grep the other entries for `service: <app>` to find who calls it
   (the blast radius of a fault in this app).

## Use the edges

- A caller with errors: check every service in its `depends_on` (state, logs, recent changes)
  before blaming the caller. The fix usually belongs in the callee's chart or code.
- A failing callee: its callers will show symptoms; name them as affected in the diagnosis.
- Confirm an edge with the live value at its `configured_by` key: the chart is the truth, the
  catalog only says where to look.

## When the catalog and reality disagree

- No entry for the workload: say so in the diagnosis and fall back to `gitops-repo-map`.
- Logs or config show a call to a service that is not in `depends_on`, or a `configured_by`
  key that does not exist: report it as **catalog drift** in the diagnosis (a human updates
  the catalog). Never change the catalog in a fix PR.
