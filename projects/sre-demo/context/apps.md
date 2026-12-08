# Apps catalog: sre-demo

How to use it: skill `apps-catalog`. Update this file when an app is added or its calls change.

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
