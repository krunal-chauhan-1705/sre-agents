# Apps catalog

Basic facts and dependencies only. For endpoints, config, error behaviour and tests, read the
app's source: `README.md` first, then the code. Chart values are the truth for live settings
(`gitops-repo-map`). Update this file when an app is added or its calls change.

| App | What it does | Namespace | Source | Chart |
|---|---|---|---|---|
| pulsar | Signal source; the downstream service voyager depends on | default | `/gitops/src/pulsar/` | `/gitops/charts/apps/pulsar/` |
| voyager | Spacecraft status service; calls pulsar on every journey request | default | `/gitops/src/voyager/` | `/gitops/charts/apps/voyager/` |
| loadgen | Synthetic traffic (curl image, no app code) | default | none | `/gitops/charts/apps/loadgen/` |

## Dependencies (caller -> callee)

| Caller | Callee | Call | Address set by | Failure seen at the caller |
|---|---|---|---|---|
| loadgen | voyager | `GET /voyager/journey`, every `intervalSeconds` | loadgen `values.yaml` `target` | none of its own |
| voyager | pulsar | `GET /pulsar/pulse` (3s timeout), from `GET /voyager/journey` | voyager `values.yaml` `pulsar.serviceUrl` (env `PULSAR_URL`) | voyager returns 503 for any pulsar failure (down, timeout or a pulsar 500); only the status code is logged, so check pulsar itself |

## How to use it

- Errors in a caller: check its callees (state, logs, recent changes) before blaming it. The
  fix usually belongs to the callee.
- A failing callee: name its callers as affected.
- An app not listed here, or a call in logs/config that is not in the table: say so in the
  diagnosis as **catalog drift** (a human updates this file). Never change it in a fix PR.
