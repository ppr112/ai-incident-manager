# AI Incident Manager

An AI assistant that investigates Kubernetes production incidents. When an alert fires, it
gathers metrics, logs, traces and deploy history, names the likely root cause with evidence,
and proposes a fix that **a human must approve** before anything runs.

**Status:** Phases 1–4 complete: the design's headline demo works end to end. A bad config commit
breaks payment; an alert opens an incident; the agent investigates with five read-only tools and
Claude, then posts the root cause, impact and a recommended fix to Slack with Approve / Reject. One
click on Approve, and a separate executor with its own permissions reverts the exact commit through
Git, Argo CD deploys it, and the incident resolves. Every step, including who approved, is in an
append-only audit log. Everything runs locally on kind. Next: measuring accuracy on injected
failures (Phase 5).

---

## Why

At 2 AM the on-call engineer repeats the same checklist before they can fix anything: find
the affected service, read logs, metrics and traces, check recent deploys, find the cause,
judge the impact. Most of that is gathering and correlating data. This project automates
that part, so the engineer starts from a written diagnosis instead of a blank dashboard.

The AI recommends; it never acts. Fixes come from a fixed allowlist (rollback, restart,
scale, open a ticket), run only after approval in Slack, go through Git, and are audited.

---

## What runs today

```
 GitHub repo (main) ◄── git push
        │ polled every ~3 min, or on Refresh
        ▼
     Argo CD ── renders deploy/charts/shop ── syncs + self-heals ──┐
                                                                   ▼
 shop namespace                         observability namespace
┌───────────────────────────┐   OTLP   ┌────────────────────────┐   traces ──► Tempo ─────┐
│ loadgen (5 req/s)         │ ───────► │ OpenTelemetry Collector│   metrics ─► Prometheus ─┼─► Grafana
│   └─► checkout ──► inventory         │ (DaemonSet, per node)  │   logs ────► Loki ──────┘   "Shop Health"
│           └─────► payment ──► postgres  reads pod log files,  │                             dashboard
│ 2 replicas each, probes,  │ ─stdout─►│ adds k8s metadata      │   Prometheus ─► Alertmanager
│ resource limits           │          └────────────────────────┘
└───────────────────────────┘
                                         Prometheus rule CheckoutHighErrorRate (5xx > 5% for 2m)
                                                │ fires
                                                ▼
                                         Alertmanager ── webhook ──► agent namespace
                                                                    ┌──────────────────────────────┐
                                                                    │ incident-agent (FastAPI)     │
                                                                    │  opens incident, then runs   │
                                                                    │  the investigation graph ↓   │
                                                                    │   └─► incident-db            │
                                                                    │       incidents              │
                                                                    │       investigations         │
                                                                    │       audit_log (append-only)│
                                                                    └──────────────┬───────────────┘
                     Slack #incidents ◄──── diagnosis + [Approve] [Reject] ────────┘ (Socket Mode)
                            │ Approve
                            ▼
                     incident-executor (own identity, GitHub token) ── git revert <commit> ──► GitHub
                            └── refresh Argo CD ──► shop fixed ──► alert resolves ──► "✅ Resolved" in the thread
```

**The investigation graph (LangGraph)**

```mermaid
graph TD;
    start([start]) --> gather_metrics & gather_logs & gather_traces & gather_deploys & gather_k8s
    gather_metrics & gather_logs & gather_traces & gather_deploys & gather_k8s --> assemble_evidence
    assemble_evidence --> hypothesize_root_cause["hypothesize_root_cause (Claude)"]
    assemble_evidence --> assess_impact["assess_impact (Python)"]
    hypothesize_root_cause & assess_impact --> recommend_remediation["recommend_remediation (Claude + code checks)"]
    recommend_remediation --> done([end])
```

| Component | What it is |
|---|---|
| **kind cluster** | 1 control plane + 2 workers, defined in `infra/kind/kind-config.yaml` |
| **checkout** | Entry point. Calls inventory, then payment, with a 3 s timeout. 409 for out of stock, 404 for unknown SKU, 500 when a dependency fails |
| **inventory** | Stock lookup with simulated 10–50 ms latency |
| **payment** | Charges with simulated 50–150 ms latency. Opens a TCP connection to its database (`DB_HOST`) on every charge and returns 503 when it can't, the basis of the headline demo fault |
| **postgres** | Payment's database. Created before the apps by an Argo CD sync wave. Passwordless and without persistent storage (local demo only) |
| **loadgen** | Sends 5 checkouts per second from inside the cluster with a realistic mix: 70% `sku-1`, 20% `sku-2` (200), 10% out of stock (409), 10% unknown SKU (404). Logs a status-code summary every 10 s |
| **Helm chart `shop`** | One template per kind of object, looped over the services listed in `values.yaml`. Image tags, replicas and environment variables are one-line changes there |
| **Argo CD** | Watches `main` and keeps the `shop` namespace matching the chart: auto-sync, prune, self-heal. A change made with `kubectl` to a field the chart declares is reverted within about a second |
| **OpenTelemetry** | Auto-instrumentation for FastAPI and httpx, plus custom spans (`db.connect` records the host and exception) and business attributes (`app.order_id`, `app.sku`) |
| **OTel Collector** | Receives OTLP from the apps, tails container stdout, tags everything with namespace/pod/deployment, routes to the backends |
| **Prometheus + Alertmanager** | kube-prometheus-stack; receives app metrics by remote write |
| **Loki** | Single-binary log store, receives logs over OTLP |
| **Tempo** | Single-binary trace store |
| **Grafana** | One UI for all three, with Prometheus, Loki and Tempo data sources provisioned from values files |
| **Alert rule** | `CheckoutHighErrorRate`: checkout's 5xx share above 5% for 2 minutes, as a `PrometheusRule` in Git. Labels `severity=critical`, `service=checkout`; the description carries the live error rate |
| **Alertmanager routing** | Only `CheckoutHighErrorRate` goes to the agent's webhook (with `send_resolved`); everything else, such as Watchdog and kind's false clock alarms, goes nowhere. Grouped by alert and service, 30 s group wait, 5 min group interval |
| **incident-agent** | FastAPI service in its own namespace, chart and Argo CD app, so reverting a shop change can never touch it. Receives Alertmanager webhooks, opens and resolves incidents, writes an audit row for every change in the same transaction, and starts an investigation in the background for each new incident. Endpoints: `/alerts`, `/incidents`, `/incidents/{id}/audit`, `/incidents/{id}/investigation`, `POST /incidents/{id}/investigate` (re-run) |
| **Read-only tools** | `fetch_metrics` (RED per service, now and worst in the window), `fetch_logs` (top error patterns, normalized and counted), `fetch_traces` (deepest failing span in sampled 5xx checkout traces), `fetch_deploys` (Argo CD sync history plus the GitHub diff between consecutive deploys, chart files only), `describe_k8s` (unhealthy pods, recent restarts, warning events). Each returns a small summary, not raw data |
| **Diagnosis** | Claude (`claude-opus-5-5`, high effort) returns structured JSON: root cause, faulty service, confidence, citations, what was ruled out. Every citation must appear verbatim in the evidence; unverifiable ones are dropped, and with fewer than two left the diagnosis becomes low confidence and asks for a human |
| **Impact** | Plain Python: is it ongoing, checkout error rate now and at worst, failed checkouts per minute, estimated total, failing endpoints |
| **Recommendation** | Claude picks one of `rollback_deployment`, `restart_pods`, `scale_replicas`, `open_ticket`, `none`. Code then checks the service exists, the commit is in the deploy history and replicas stay within 2–10, and sets risk and approval from a fixed policy table. No LLM call at all when nothing is ongoing or the diagnosis is low confidence |
| **Agent identity** | ServiceAccount `incident-agent` with read-only Roles: pods, events and deployments in `shop`, Applications in `argocd`. It cannot delete anything or read Secrets. The API key comes from a Kubernetes Secret created by hand, never from Git |
| **Slack** | App "Incident Agent" with one permission (`chat:write`) and Socket Mode, so button clicks reach the cluster without a public URL. Each incident gets one message: root cause, impact, evidence, recommended action, and Approve / Reject when the policy requires approval (Approve asks "Run this action?" first). Execution results and "Resolved" are replies in the same thread |
| **Approval** | First click wins (enforced by the database), approvals expire after 30 minutes, an optional approver list, and the approver's Slack identity goes into the audit log |
| **incident-executor** | The only component that changes anything, with its own ServiceAccount: it may only `get`/`patch` Argo CD Applications, and it alone holds a fine-grained GitHub token for this repo. It re-checks every approval in the database, runs only `rollback_deployment` (other actions are refused for now), refuses commits that touch anything outside `deploy/charts/shop/`, pushes a `git revert` signed off with the approver and incident, asks Argo CD to sync, and records the result. A kill switch (`executor.enabled: false`) stops all execution while diagnosis continues |
| **incident-db** | Postgres on a persistent volume. `incidents` has a partial unique index (one open incident per alert fingerprint), so the database enforces deduplication. `audit_log` rejects every `UPDATE` and `DELETE` through a trigger |
| **Shop Health dashboard** | Six panels read top to bottom: checkout error rate (green/yellow/red at 1% and 5%), requests per second, 5xx rate by service with a 5% line, p95 latency with a 500 ms line, pod restarts, and 5xx log lines. Stored as JSON in Git and loaded by Grafana's dashboard sidecar from a labeled ConfigMap |

Configuration lives outside the images: service URLs, the database host and OpenTelemetry
settings come from environment variables set by the chart, so the same image runs on a laptop,
in kind, or on EKS.

---

## Repository layout

```
ai-incident-manager/
├── apps/                     # checkout, payment, inventory (FastAPI + OpenTelemetry), loadgen, agent
│   ├── <service>/            #   main.py, requirements.txt, Dockerfile
│   ├── agent/
│   │   ├── main.py           #   webhook, incidents, background investigations
│   │   ├── investigation.py  #   the LangGraph graph (python -m investigation runs it locally)
│   │   ├── hypothesis.py     #   Claude root cause + citation check
│   │   ├── impact.py         #   user impact, plain Python
│   │   ├── recommend.py      #   allowlisted action, validated in code
│   │   ├── slack_notify.py   #   diagnosis message, thread replies
│   │   ├── slack_actions.py  #   Approve / Reject over Socket Mode
│   │   ├── tools/            #   metrics, logs, traces, deploys, k8s (all read-only)
│   │   └── sample_alert.json #   an Alertmanager webhook payload for testing
│   └── executor/             #   the only writer: re-checks approval, git revert, Argo CD refresh
├── deploy/
│   ├── charts/shop/          # Helm chart: Deployments, Services, OTel ConfigMap, Postgres, loadgen
│   │   └── values.yaml       #   the knobs: tags, replicas, env (e.g. payment DB_HOST)
│   ├── charts/agent/         # Helm chart: incident-agent, incident-executor, incident-db, RBAC
│   └── argocd/               # Argo CD Applications: shop-app.yaml, agent-app.yaml
├── infra/
│   ├── kind/                 # kind cluster definition
│   └── argocd/values.yaml    # Argo CD install settings (local)
├── observability/
│   ├── values/               # Helm values: kube-prometheus-stack (incl. Alertmanager routing), loki, tempo, otel-collector
│   ├── alerts/               # PrometheusRule: CheckoutHighErrorRate
│   ├── dashboards/           # Shop Health dashboard JSON + the ConfigMap that provisions it
│   └── queries.md            # RED queries (rate, errors, p95) and LogQL
└── otel-local.env            # tracing settings for running services outside the cluster
```

---

## Quickstart (local)

Prerequisites: Docker Desktop (about 8 GB of memory), `kind`, `kubectl`, `helm`.

**1. Cluster**
```bash
kind create cluster --config infra/kind/kind-config.yaml
```

**2. Images**
```bash
for svc in checkout payment inventory loadgen; do docker build -t incident-lab/$svc:0.1.0 apps/$svc; done
for svc in checkout payment inventory loadgen; do kind load docker-image incident-lab/$svc:0.1.0 --name incident-lab; done
docker build -t incident-lab/agent:0.6.0 apps/agent && kind load docker-image incident-lab/agent:0.6.0 --name incident-lab
docker build -t incident-lab/executor:0.1.0 apps/executor && kind load docker-image incident-lab/executor:0.1.0 --name incident-lab
```

**3. Observability stack**
```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts
helm repo add argo https://argoproj.github.io/argo-helm
helm repo update

helm upgrade --install monitoring prometheus-community/kube-prometheus-stack -n observability --create-namespace -f observability/values/kube-prometheus-stack.yaml --wait --timeout 10m
helm upgrade --install loki grafana/loki -n observability -f observability/values/loki.yaml --wait --timeout 10m
helm upgrade --install tempo grafana/tempo -n observability -f observability/values/tempo.yaml --wait --timeout 10m
helm upgrade --install otel-collector open-telemetry/opentelemetry-collector -n observability -f observability/values/otel-collector.yaml --wait --timeout 5m
kubectl apply -f observability/dashboards/shop-health-configmap.yaml
kubectl apply -f observability/alerts/shop-alerts.yaml
```

**4. Secrets, created by hand (never in a file or in Git)**

You need: an Anthropic API key; a Slack app made from the manifest below, installed to your
workspace, with an app-level token (scope `connections:write`) and the bot invited to your channel;
and a fine-grained GitHub token for this repo only, with *Contents: Read and write*.
```yaml
# Slack app manifest (api.slack.com/apps → Create New App → Paste a manifest)
display_information: {name: Incident Agent}
features: {bot_user: {display_name: incident-agent, always_online: true}}
oauth_config: {scopes: {bot: [chat:write]}}
settings: {interactivity: {is_enabled: true}, socket_mode_enabled: true}
```
```bash
read -s ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY      # paste each value; nothing is shown
read -s SLACK_BOT_TOKEN && export SLACK_BOT_TOKEN          # xoxb-…
read -s SLACK_APP_TOKEN && export SLACK_APP_TOKEN          # xapp-…
read -s GITHUB_EXECUTOR_TOKEN && export GITHUB_EXECUTOR_TOKEN
kubectl create namespace agent
kubectl create secret generic anthropic-api-key -n agent --from-literal=api-key="$ANTHROPIC_API_KEY"
kubectl create secret generic slack-tokens -n agent --from-literal=bot-token="$SLACK_BOT_TOKEN" --from-literal=app-token="$SLACK_APP_TOKEN"
kubectl create secret generic github-executor -n agent --from-literal=token="$GITHUB_EXECUTOR_TOKEN"
```
Set your channel ID in `deploy/charts/agent/values.yaml` (`slack.channelId`), and in a fork the
repository URL there (`executor.repoUrl`) as well.

**5. Argo CD, which then deploys the shop and the agent from Git**
```bash
helm upgrade --install argocd argo/argo-cd -n argocd --create-namespace -f infra/argocd/values.yaml --wait --timeout 10m
kubectl apply -f deploy/argocd/shop-app.yaml -f deploy/argocd/agent-app.yaml
kubectl get pods -n agent                        # incident-db first, then incident-agent and incident-executor
kubectl get pods -n shop                         # postgres first, then the apps and loadgen
kubectl logs -n shop deploy/loadgen --tail=3     # e.g. loadgen: {200: 40, 409: 5, 404: 5}
```
The Application points at this repo on GitHub. In a fork, change `repoURL` in
`deploy/argocd/shop-app.yaml` first.

**6. Look**
```bash
kubectl port-forward -n observability svc/monitoring-grafana 3000:80
kubectl port-forward -n argocd svc/argocd-server 8081:80
kubectl get secret -n argocd argocd-initial-admin-secret -o jsonpath="{.data.password}" | base64 -d; echo
```
- Grafana: http://localhost:3000 (local login `admin` / `admin`) → **Dashboards → Shop Health**
- Argo CD: http://localhost:8081 (`admin` / the password printed above) → the **shop** app tree

To dig deeper, use Grafana Explore:
- **Tempo:** TraceQL `{ resource.service.name = "checkout" && name = "POST /checkout" }`
- **Loki:** `{k8s_namespace_name="shop"} != "/healthz"`
- **Prometheus:** the RED queries in [`observability/queries.md`](observability/queries.md)

**Run an investigation from your laptop** (needs port-forwards for Prometheus 9090, Loki 3100 and
Tempo 3200, and `ANTHROPIC_API_KEY` in the terminal):
```bash
pip install -r apps/agent/requirements.txt
cd apps/agent && python -m investigation 15; cd ../..
```

**Change something:** edit `deploy/charts/shop/values.yaml`, run `helm lint deploy/charts/shop`,
commit, push, then click **Refresh** on the shop app in Argo CD (otherwise it picks up the
commit within about 3 minutes).

**Tear down**
```bash
kind delete cluster --name incident-lab
```

---

## Incident drill 1: a `kubectl` change, before GitOps

The design doc's headline scenario, run by hand with the load generator running.

**Break it** (a bad config change, applied straight to the cluster):
```bash
kubectl set env deploy/payment -n shop DB_HOST=wrong-db-host
```

**What the Shop Health dashboard showed** within about a minute:

| Panel | What it showed | What it means |
|---|---|---|
| Checkout error rate | **82.7%, red** | Not 100%: only the ~80% of orders that are in stock reach payment. 409s and 404s are decided earlier and stay non-5xx |
| 5xx rate by service | payment **100%**, checkout **~80%**, inventory **0%** | Payment is completely broken (config, not load); checkout fails because of it; inventory is ruled out |
| p95 latency | **Went down**, from ~240 ms toward ~150 ms | Payment now fails in a few ms (DNS lookup fails) instead of doing its 50–150 ms of work. Faster plus failing points to an unreachable dependency |
| Requests per second | Unchanged | Traffic still arrives; payment rejects all of it |
| Pod restarts | **0** | Kubernetes saw nothing wrong: `/healthz` does not check the database, so probes passed while every charge failed |
| 5xx log lines | payment `POST /charge 503`, checkout `POST /checkout 500` | The evidence lines, labeled `INFO` by uvicorn, so severity has to come from status codes, not log level |

A trace of a failing request names the cause directly:
```
checkout  POST /checkout     500   ← what the user sees
└─ payment POST /charge      503
   └─ db.connect            ERROR  server.address = wrong-db-host   ← root cause
```
The root cause is the deepest failing span whose children are healthy.

**Fixed with** `kubectl rollout undo deploy/payment -n shop`. The service recovered within
seconds; the dashboard turned green after about two minutes, because measurement lags: metrics
are exported every 15 s, error rates average over 1 minute, and the dashboard refreshes every 10 s.

**What it exposed:** neither the bad change nor the rollback left any record in Git.

---

## Incident drill 2: a bad commit, with GitOps

**Self-heal first.** With Argo CD managing the shop, the same `kubectl set env ... DB_HOST=wrong-db-host`
was reverted automatically in about a second: Kubernetes events show the bad ReplicaSet scaled
up to 1 and back to 0 in the same second, and no request reached a broken pod.

**Then the realistic case: the bad change is in Git.**
```yaml
# deploy/charts/shop/values.yaml, commit f721c4a "Point payment at new database host"
    env:
      DB_HOST: payment-db   # no such Service exists
```
`helm lint` passed (the YAML is valid), Argo CD deployed it faithfully, and checkout errors rose
to about 75–80%. **Argo CD showed Synced and Healthy the whole time**: the cluster matched Git and
the pods passed their probes. "Deployed correctly" is not "working for users".

**Diagnosis:** the error spike started right after the sync of a commit whose message mentions
the database host; `git show f721c4a` showed the one-line change.

**Fix:**
```bash
git revert f721c4a --no-edit && git push    # then Refresh in Argo CD
```
Argo CD synced the revert in seconds and Shop Health was green about 1–2 minutes later. Without
the Refresh click, Argo CD would have found the commit on its own within about 3 minutes (it polls
GitHub every 2 minutes plus up to 1 minute of jitter); production setups use a GitHub webhook instead.

The history now records the mistake and the fix, with authors and times. This is exactly the
action the agent's executor will take after a human approves it in Slack.

---

## From outage to incident record, with nobody watching (Phase 2)

The same bad commit, now with alerting and the agent in place:

```
bad commit → Argo CD → payment breaks → CheckoutHighErrorRate pending → firing (after 2 min)
           → Alertmanager (30 s group wait) → POST /alerts → incident row + audit row
git revert → recovery → alert resolved → Alertmanager (next 5 min group update) → incident resolved + audit row
```

The record of that run, straight from `incident-db`:

| Column | Value (UTC) | Meaning |
|---|---|---|
| `started_at` | 05:32:13 | When the alert fired (errors had started about 2 minutes earlier) |
| `opened_at` | 05:32:54 | When the agent recorded it: 41 s later (group wait + delivery) |
| `resolved_at` | 05:43:41 | When the agent heard it was over, including the 5 min group interval |
| `description` | 76.34% of checkout requests are failing with 5xx errors. | Filled in by Prometheus at firing time |

```
audit_log: incident_opened (alertmanager) → incident_resolved (alertmanager)
```

Time from breakage to an incident record: about 4–4.5 minutes, almost all of it deliberate
(metrics averaging, the 2-minute `for`, the 30-second group wait), so a short blip never
opens an incident.

**Proving the guarantees**
- **Persistence:** the agent was restarted and returned the same incidents from `/incidents`.
- **Deduplication:** a repeated firing alert opened nothing new; the partial unique index refused it.
  (It still used up an ID, so incident numbers have gaps. Postgres sequences never roll back.)
- **Append-only:** `UPDATE audit_log` and `DELETE FROM audit_log` both fail with
  `audit_log is append-only`, even as the `postgres` superuser. The trigger stops mistakes and
  buggy code; a superuser could still drop the trigger, so production setups add a limited
  database role and write-once log storage.

---

## The agent investigates by itself (Phase 3)

The same bad commit once more (`ac5f41a`, `DB_HOST: postgres` → `payment-db`). Nobody ran
anything after pushing it:

```
10:31:53  INCIDENT OPENED #9: CheckoutHighErrorRate on checkout: 81.7% of checkout requests are failing
10:31:53  investigating incident #9 (window 15 min)
10:32:16  DIAGNOSIS #9: … (confidence low) -> recommend none            ← citation check too strict (fixed in 0.3.1)
10:43:51  investigating incident #9 (window 22 min)                     ← re-run with POST /incidents/9/investigate
10:44:12  DIAGNOSIS #9: Deploy ac5f41a … changed payment's DB_HOST from 'postgres' to 'payment-db' …
          (confidence high) -> recommend rollback_deployment
10:51:53  INCIDENT RESOLVED #9                                          ← after a human reverted ac5f41a
```

What the agent stored for incident #9:

| Part | Content |
|---|---|
| Root cause | Deploy `ac5f41a` changed payment's `DB_HOST` to `payment-db`, which does not resolve; the database Service is `postgres`. Payment returns 503 on every `/charge`, so checkout returns 500 |
| Citations (all verified in the evidence) | the commit message and diff line, the trace exception `[Errno -2] Name or service not known`, payment's error log line, the 503 and 500 access lines, the Postgres image |
| Ruled out | inventory (0% errors), Postgres being down (1/1 ready; this is name resolution), rollout side effects, checkout as the origin (its 500s mirror payment's 503s, 667 each), the other commit in the same deploy (agent config only) |
| Impact | ongoing, 77% of checkouts failing, about 232 failed checkouts per minute, about 3,250 so far |
| Recommendation | `rollback_deployment`, service `payment`, revert `ac5f41a`, risk medium, approval required; validation found the service and the commit |
| Cost | about 8 US cents (two Claude calls, roughly 8,000 input and 1,700 output tokens) |

The audit trail shows who did what:

```
incident_opened (alertmanager) → investigation_started (agent) → diagnosis_recorded (agent, low)
→ investigation_started (agent) → diagnosis_recorded (agent, high, rollback) → incident_resolved (alertmanager)
```

**Safety, in layers**
- The agent's Kubernetes identity is read-only: `kubectl auth can-i delete pods -n shop` → `no`,
  `get secrets` → `no`.
- The model only returns JSON that matches a schema; nothing it writes is executed.
- Citations are checked against the evidence; unverifiable claims are dropped.
- Actions come from a fixed allowlist; risk and approval come from a policy table in code.
- Log lines, commit messages and alert text are treated as data, never as instructions.

---

## One click fixes production (Phase 4)

The headline demo from the design doc, run for real. The only human action was the Approve click.

Incident #12's audit trail:

```
08:56:28  alertmanager             incident_opened         the alert fired
08:56:28  agent                    investigation_started
08:56:55  agent                    diagnosis_recorded      root cause: bcbb117 set DB_HOST to payment-db (27 s)
08:56:55  agent                    slack_posted            message with [Approve] [Reject]
08:57:44  slack:inthepursuit.0112  approval_granted        one click
08:57:45  executor                 execution_started
08:57:49  executor                 rollback_executed       new commit d8befb2 pushed, Argo CD sync requested
09:01:28  alertmanager             incident_resolved
09:01:29  agent                    slack_resolved_posted   "✅ Resolved" in the same thread
```

The commit the executor pushed, with nobody typing it:

```
d8befb2  incident-executor | Revert "Point payment at new database host"

This reverts commit bcbb117.
Approved by slack:inthepursuit.0112 in Slack for incident #12 (investigation 7).
Executed by incident-executor.
```

| Step | Time |
|---|---|
| Alert to diagnosis in Slack | 27 s |
| Click to fix pushed | 5 s |
| Fix to "Resolved" | about 4 min (rollout, metrics averaging, Alertmanager's batching) |

The diagnosis also handled the hard parts: the bad deploy contained two unrelated commits, which it
ruled out, and it noted that the same change had caused an earlier outage.

**Two identities, checked with `kubectl auth can-i`**

| | Agent | Executor |
|---|---|---|
| Read shop pods, events, deployments | yes | no |
| Patch Argo CD Applications | **no** | yes (only to request a sync) |
| Delete pods / read Secrets | no | no |
| GitHub write token | no | yes (one repo, contents only, 30 days) |

**What the executor refuses:** an unapproved or expired approval, a second execution of the same
approval, any action other than a rollback (for now), a commit that touches files outside the shop's
chart (tested: a shop values commit was allowed, an agent code commit refused), and everything when
the kill switch is off. The GitHub token is scrubbed from every error message and audit entry.

**In production I would** have the executor open a pull request instead of pushing to `main`, give
the agent and executor separate database roles, and verify recovery actively instead of waiting for
the alert to resolve.

---

## Things learned along the way

**Kubernetes and config**
- **Duplicate YAML keys deploy silently.** A misplaced line set `PAYMENT_URL=checkout` with no
  error from `kubectl`. Only the editor's Problems panel caught it.
- **ConfigMap changes need a restart.** Environment variables are read once at container start.
- **A shallow health check hides real outages.** `/healthz` stays green while every charge fails,
  so self-healing cannot fix a config error.
- **History only moves forward.** `rollout undo` creates a new revision with old settings, just as
  `git revert` creates a new commit.

**Observability**
- **Health checks drown real signal.** Probes made up about 90% of logs, metrics and traces;
  `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS=healthz` removes them from telemetry.
- **Percentiles are only as precise as the buckets.** Payment's real p95 is about 145 ms, but the
  default histogram buckets (100–250 ms) make Prometheus estimate about 237 ms.
- **"No data" is not "zero".** `or vector(0)` (single value) and `or … * 0` (per service) fix it.
- **Metrics reveal business logic.** Payment gets about 80% of checkout's traffic, because
  out-of-stock and unknown orders stop at inventory. A change in that ratio is itself evidence.
- **`port-forward` to a Service sticks to one pod.** Real load balancing happens between services.

**GitOps**
- **Self-heal only protects what Git declares.** A brand-new env var added with `kubectl` was
  ignored until `DB_HOST` was declared in the chart with a real value.
- **An empty value cannot overwrite a real one.** Kubernetes drops `value: ""`, so declaring
  `DB_HOST: ""` changed nothing; a one-off **Replace** sync was needed to clear it.
- **A broken commit blocks every later sync.** A comment split across two lines made `values.yaml`
  invalid, and Argo CD refused to deploy anything, including the fix. Run `helm lint` before
  pushing; CI will enforce it later.
- **Argo CD "Synced + Healthy" says nothing about users.** Error rates have to come from metrics.
- **Polling is slow.** Without a webhook, a push takes up to about 3 minutes to be noticed; click
  Refresh (or call the API) after pushing.
- **Sync waves can deadlock.** A Deployment in wave −1 waited forever for a volume claim in wave 0
  that Argo CD would only create after wave −1 was healthy. Dependencies go in earlier waves.

**Alerting and the agent**
- **`for:` trades speed for calm.** Two minutes of continuous errors are required, checked every
  30 s, so firing takes 2–2.5 minutes after pending. A single good evaluation resets the timer.
- **A rule page shows the template; the alert shows the values.** `{{ $value | humanizePercentage }}`
  is filled in on the alert instance, which is what Alertmanager forwards.
- **Not every firing alert is an incident.** Watchdog always fires (a heartbeat) and kind's nodes
  fire false clock alarms. Routing decides what reaches the agent.
- **"Resolved" arrives late by design.** Alertmanager batches updates per group, so the agent hears
  about recovery up to 5 minutes after the dashboard turns green.
- **YAML under the wrong parent is silent.** An Alertmanager config block pasted inside
  `alertmanagerSpec` made it lose its resource requests with no error. Folding in the editor and
  checking the live object (`kubectl get … -o jsonpath`) catch it.

**Investigation and the LLM**
- **Trim before the LLM.** The whole state of the shop fits in about 600–2,500 tokens of evidence;
  raw logs and traces would be orders of magnitude more.
- **Normalizing logs is half the work.** Status codes were first erased by the number filter, then
  timestamped lines made every line unique; both hid the real pattern.
- **In traces, 4xx on a client span is an error.** Checkout's calls that got 404 for unknown products
  looked like failures until the search was limited to 5xx responses.
- **A deploy is a range of commits.** One sync carried a config change hidden behind a later code
  commit; comparing consecutive deployed revisions exposed it.
- **`git revert HEAD` can revert your own fix.** Run twice, the second revert reapplied the bad
  change. Always revert a specific commit ID.
- **Give the model accurate inputs.** A test harness that used "now" as the incident start made the
  model reason about an alert time that never existed.
- **A safety check can be too strict.** One citation in JSON form (`"now": 1.0`) failed the check and
  threw away a correct diagnosis; matching key/value forms and dropping only bad citations fixed it.
- **Numbers from code, judgement from the model.** Impact is arithmetic; the model only chooses the
  action, and code checks the choice against what exists.

**Approval and execution**
- **Monitoring is only as reliable as what it runs on.** When the laptop's network changed, cluster
  DNS failed: the apps could not reach the collector, so no metrics arrived and the alert stayed
  silent for 30 minutes while payment was down. Alerting on "no data" and monitoring from outside
  the system guard against this.
- **Gaps make alerts flap.** A short metrics gap resolved an alert that was still real, so one outage
  became two incidents. `keep_firing_for` and reopening recent incidents are the fixes (Phase 5).
- **Socket Mode avoids a public URL.** The agent connects out to Slack, so clicks reach a cluster on
  a laptop; it reconnected on its own after the DNS outage.
- **Let the database decide who was first.** `UPDATE … WHERE decision IS NULL RETURNING id` makes
  double clicks and double executions impossible without any locking code.
- **Scaling with `kubectl` would be undone.** Replicas are declared in Git, so self-heal reverts a
  manual scale; that action has to become a commit too.
- **Test the parts that can hurt before deploying them.** The executor's Argo CD refresh failed on
  the first try (the client sends merge patches, not JSON patches); a local run against the cluster
  caught it before any real incident depended on it.
- **Once a bot pushes to `main`, pull before you commit.** Otherwise your next push is rejected.

---

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1. Platform | kind, services, OpenTelemetry, Prometheus/Loki/Tempo/Grafana, load generator and dashboard, Helm chart and Argo CD | **Done** |
| 2. Alert to agent | Alert rules, Alertmanager webhook, agent skeleton, Postgres incident and audit tables | **Done** |
| 3. Investigation | LangGraph agent with read-only tools for metrics, logs, traces, deploys and Kubernetes state | **Done** |
| 4. Slack and approval | Diagnosis in Slack, Approve/Reject, executor that rolls back through GitOps | **Done** |
| 5. Evaluation | 10 injected failure scenarios, scoring, offline evals in CI | Next |
| 6. AWS | Terraform for VPC, EKS, ECR, IRSA; CI/CD with Trivy and cosign | Planned |
| 7. Publish | Architecture diagram, ADRs, results write-up, demo video | Planned |

Evaluation results (service, root-cause and action accuracy, time to diagnosis, cost per
incident) will be published here, including the misses and why they happened.

---

*Local development only: the Grafana password, passwordless Postgres databases, Secrets created by
hand, an executor that pushes straight to `main`, and plain-text in-cluster traffic are for a
throwaway kind cluster, not a real environment.*
