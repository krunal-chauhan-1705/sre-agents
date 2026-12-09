---
name: code-fix-pr
description: How to fix a bug in an app's code (its source directory in the GitOps repo) inside your sandbox - reproduce it with a failing test, make the smallest fix, prove it with the tests, and propose it with propose_change_pr. Use when the diagnosis points into the app's code.
---

# Fix an app's code in the sandbox

Everything happens in your sandbox under `/app/work`: `execute` runs shell commands there, the
file tools read and edit its files. Nothing you do here touches the cluster or GitHub; only
`propose_change_pr` (after a human approves) does.

## 1. Get the code

- The working copy is `/app/work/repo` (clone it as your prompt says if it is not there).
- `<source>` below is the app's source directory in the repo (the apps catalog in the delegation,
  or ask: the main agent knows it). `cd repo/<source>`: read `README.md` first (endpoints,
  config, how it talks to other services), then only the code the evidence points at.
- `git -C repo log --oneline -5 -- <source>` and `git -C repo show <sha> -- <source>` show the
  suspect commit from the diagnosis.
- Install the app's dependencies once: `pip install -q -r requirements.txt`.

## 2. Reproduce first

Write a test in the app's test file (create `test_app.py` next to the code if there is none)
that does what the failing request does and asserts the correct behaviour. Run
`python -m pytest -q`: the new test must FAIL with the same error as the evidence (exception
type and message). A fix without a failing test first is a guess.

- Call the code the way production does (e.g. Flask's `app.test_client()`), and replace calls to
  other services with fakes (e.g. `unittest.mock.patch`) that return what the evidence shows
  they return.
- If you cannot reproduce it, stop and report what you tried; do not guess a fix.

## 3. Fix it, minimally

- Change only what makes the failing test pass. Keep the code style, no refactoring, no new
  dependencies.
- If the bug was introduced by the suspect commit, the fix is usually to restore what that
  commit broke; say so.
- Optional, for request-level proof: start the app in the background (`python app.py &`), call
  the endpoint with `curl`, then stop it.

## 4. Build and prove it runs (only if you have the `build_image` tool)

Unit tests do not show that the app starts, reads its config or serves the failing request.
1. `build_image(<app>)` -> `BUILT <image>:<tag>` (or the build log on FAILED: fix and retry).
2. In your working copy set the chart's `image.tag` to `<tag>` (the chart's values file; keep
   `image.repository`). The PR then ships exactly the image you tested.
3. Install it into the vcluster: `helm upgrade --install <app> repo/<chart dir> -n <namespace>
   --create-namespace --wait --timeout 180s` (KUBECONFIG already points at the vcluster).
4. Call the endpoint from the evidence inside the vcluster, e.g.
   `kubectl -n <namespace> run probe --rm -i --restart=Never --image=curlimages/curl -- -s -o /dev/null -w "%{http_code}" http://<service>:<port>/<path>`
   (the service and port are in the chart). Expect a 2xx.
5. `kubectl -n <namespace> logs deploy/<app> --tail=50`: no tracebacks or errors from your call.
6. `helm uninstall <app> -n <namespace>`, pass or fail. Report the status code and what the
   logs showed in the PR body (`## vcluster test`).

## 5. Check, then propose

1. Run all the app's tests: every test passes, including your new one.
2. `check_change(<app>)`: it runs the tests itself and returns READY with the diff, or what
   failed. Fix and check again (at most 3 rounds, then report why there is no fix).
   - `DUPLICATE`: stop; return the existing fix as your result.
3. `propose_change_pr(<app>, title, body)` with the template below. A human approves it.

Title: `fix(<app>): <what the fix does>`

```
## Alert
<alertname> in namespace <ns>, since <startsAt>

## Root cause
<one or two sentences: which code, what it did wrong>

## Evidence
- <source: tool + query> - <finding, e.g. the stack trace line>
- <suspect commit sha + message, if any>

## Reproduction
<the new test's name and what it asserts; it failed before the fix with: <error>>

## Change
<files and the one-line idea of the fix>

## Tests
<pytest summary line after the fix>

## vcluster test
<image tag, helm install result, the endpoint's status code, errors in the logs or "none">
```

The tool adds an "After merge" section: a code change only reaches the cluster once a human
builds the image and sets its tag in the chart.
