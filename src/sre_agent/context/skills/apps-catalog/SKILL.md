---
name: apps-catalog
description: Which apps run on this cluster, where each app's source code and chart live, and which app calls which. Use for any alert or question on an app, to find who else is involved, and before reading app code. Behaviour, config and failure modes are not listed here; you find them in the source and the live evidence.
---

# Apps catalog

A map, not a manual: names, locations and call direction only. Everything else (endpoints,
config, how an app fails, what its errors mean) you work out from the source and the evidence.

## Apps

| App | Source | Chart |
|---|---|---|
| pulsar | `/gitops/src/pulsar/` | `/gitops/charts/apps/pulsar/` |
| voyager | `/gitops/src/voyager/` | `/gitops/charts/apps/voyager/` |
| loadgen | none (chart only) | `/gitops/charts/apps/loadgen/` |

## Calls (caller -> callee)

| Caller | Calls |
|---|---|
| loadgen | voyager |
| voyager | pulsar |

## How to use it in the flow

1. Find the alert's app in the table. Not listed: say so in the diagnosis and use
   `gitops-repo-map` to find its chart.
2. Errors in an app that calls others: check each callee (state, logs, recent changes) before
   blaming the caller. A failing app: its callers are the affected ones.
3. Need to know how an app behaves (what a call does, how it reports a failing callee, which
   config it reads): read its source, `README.md` first, then the code. Read only the files
   you need.
4. Confirm a call in the live config: find the setting in the caller's code (an env var or URL),
   then its value in the chart (`gitops-repo-map`). The chart is the truth for live values.
5. Your evidence shows a call that is not in the table, or a listed call that no longer exists:
   report it as **catalog drift** in the diagnosis. A human updates this skill; never change
   it in a fix PR.
