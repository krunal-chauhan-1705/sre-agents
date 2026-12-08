---
name: apps-catalog
description: How to use the project's apps catalog (/agent/apps.md - which apps run, where each app's source code and chart live, which app calls which) in a diagnosis. Use for any alert or question on an app, to find who else is involved, and before reading app code.
---

# Apps catalog

The catalog itself is the project's file **`/agent/apps.md`**: read it first. It is a map, not a
manual: names, locations and call direction only. Everything else (endpoints, config, how an
app fails, what its errors mean) you work out from the source and the evidence. No such file:
the project has no catalog; use `gitops-repo-map` and the evidence alone.

## How to use it in the flow

1. Find the alert's app in the apps table. Not listed: say so in the diagnosis and use
   `gitops-repo-map` to find its chart.
2. Errors in an app that calls others: check each callee (state, logs, recent changes) before
   blaming the caller. A failing app: its callers are the affected ones.
3. Need to know how an app behaves (what a call does, how it reports a failing callee, which
   config it reads): read its source, `README.md` first, then the code. Read only the files
   you need.
4. Confirm a call in the live config: find the setting in the caller's code (an env var or URL),
   then its value in the chart (`gitops-repo-map`). The chart is the truth for live values.
5. Your evidence shows a call that is not in the calls table, or a listed call that no longer
   exists: report it as **catalog drift** in the diagnosis. A human updates the catalog; never
   change it in a fix PR.
