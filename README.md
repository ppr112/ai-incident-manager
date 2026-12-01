# AI Incident Manager

An AI assistant that investigates Kubernetes production incidents. When an alert fires, it
gathers metrics, logs, traces and deploy history, names the likely root cause with evidence,
and proposes a fix that **a human must approve** before anything runs.

**Status:** Phases 1 and 2 complete. The platform (cluster, instrumented services, observability,
GitOps) is in place, and outages are now detected without anyone watching: a Prometheus alert
reaches the incident agent through Alertmanager, and the agent records the incident and every
action on it in Postgres, with an append-only audit log. Everything runs locally on kind.
Next: the agent investigates the incident with an LLM (Phase 3).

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
                                                                    ┌──────────────────────────┐
                                                                    │ incident-agent (FastAPI) │
                                                                    │   └─► incident-db        │
                                                                    │       incidents          │
                                                                    │       audit_log (append- │
                                                                    │       only)              │
                                                                    └──────────────────────────┘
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
| **incident-agent** | FastAPI service in its own namespace, chart and Argo CD app, so reverting a shop change can never touch it. Receives Alertmanager webhooks, opens and resolves incidents, writes an audit row for every change in the same transaction. Endpoints: `/alerts`, `/incidents`, `/incidents/{id}/audit` |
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
│   └── agent/sample_alert.json  # an Alertmanager webhook payload for testing
├── deploy/
│   ├── charts/shop/          # Helm chart: Deployments, Services, OTel ConfigMap, Postgres, loadgen
│   │   └── values.yaml       #   the knobs: tags, replicas, env (e.g. payment DB_HOST)
│   ├── charts/agent/         # Helm chart: incident-agent, incident-db, schema ConfigMap, PVC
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
docker build -t incident-lab/agent:0.2.0 apps/agent && kind load docker-image incident-lab/agent:0.2.0 --name incident-lab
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

**4. Argo CD, which then deploys the shop and the agent from Git**
```bash
helm upgrade --install argocd argo/argo-cd -n argocd --create-namespace -f infra/argocd/values.yaml --wait --timeout 10m
kubectl apply -f deploy/argocd/shop-app.yaml -f deploy/argocd/agent-app.yaml
kubectl get pods -n agent                        # incident-db first, then incident-agent
kubectl get pods -n shop                         # postgres first, then the apps and loadgen
kubectl logs -n shop deploy/loadgen --tail=3     # e.g. loadgen: {200: 40, 409: 5, 404: 5}
```
The Application points at this repo on GitHub. In a fork, change `repoURL` in
`deploy/argocd/shop-app.yaml` first.

**5. Look**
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

---

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1. Platform | kind, services, OpenTelemetry, Prometheus/Loki/Tempo/Grafana, load generator and dashboard, Helm chart and Argo CD | **Done** |
| 2. Alert to agent | Alert rules, Alertmanager webhook, agent skeleton, Postgres incident and audit tables | **Done** |
| 3. Investigation | LangGraph agent with read-only tools for metrics, logs, traces, deploys and Kubernetes state | Next |
| 4. Slack and approval | Diagnosis in Slack, Approve/Reject, executor that rolls back through GitOps | Planned |
| 5. Evaluation | 10 injected failure scenarios, scoring, offline evals in CI | Planned |
| 6. AWS | Terraform for VPC, EKS, ECR, IRSA; CI/CD with Trivy and cosign | Planned |
| 7. Publish | Architecture diagram, ADRs, results write-up, demo video | Planned |

Evaluation results (service, root-cause and action accuracy, time to diagnosis, cost per
incident) will be published here, including the misses and why they happened.

---

*Local development only: the Grafana password, passwordless Postgres databases and plain-text
in-cluster traffic are for a throwaway kind cluster, not a real environment.*
