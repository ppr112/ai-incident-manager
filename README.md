# AI Incident Manager

An AI assistant that investigates Kubernetes production incidents. When an alert fires, it
gathers metrics, logs, traces and deploy history, names the likely root cause with evidence,
and proposes a fix that **a human must approve** before anything runs.

**Status:** Phase 1 (platform) in progress. Steps 1–7 of 8 are done: the cluster, three
instrumented services, a full observability stack, steady in-cluster traffic, a "Shop Health"
dashboard kept as code, and a first incident drill (break, diagnose, roll back, verify).
Everything runs locally on kind.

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
 shop namespace                         observability namespace
┌───────────────────────────┐   OTLP   ┌────────────────────────┐   traces ──► Tempo ─────┐
│ loadgen (5 req/s)         │ ───────► │ OpenTelemetry Collector│   metrics ─► Prometheus ─┼─► Grafana
│   └─► checkout ──► inventory         │ (DaemonSet, per node)  │   logs ────► Loki ──────┘   "Shop Health"
│           └─────► payment │ ─stdout─►│ reads pod log files,   │                             dashboard
│ 2 replicas each, probes,  │          │ adds k8s metadata      │   Prometheus ─► Alertmanager
│ resource limits           │          └────────────────────────┘
└───────────────────────────┘
```

| Component | What it is |
|---|---|
| **kind cluster** | 1 control plane + 2 workers, defined in `infra/kind/kind-config.yaml` |
| **checkout** | Entry point. Calls inventory, then payment, with a 3 s timeout. 409 for out of stock, 404 for unknown SKU, 500 when a dependency fails |
| **inventory** | Stock lookup with simulated 10–50 ms latency |
| **payment** | Charges with simulated 50–150 ms latency. Checks its database host (`DB_HOST`) and returns 503 when unreachable, the basis of the headline demo fault |
| **OpenTelemetry** | Auto-instrumentation for FastAPI and httpx, plus custom spans (`db.connect` records the host and exception) and business attributes (`app.order_id`, `app.sku`) |
| **OTel Collector** | Receives OTLP from the apps, tails container stdout, tags everything with namespace/pod/deployment, routes to the backends |
| **Prometheus + Alertmanager** | kube-prometheus-stack; receives app metrics by remote write |
| **Loki** | Single-binary log store, receives logs over OTLP |
| **Tempo** | Single-binary trace store |
| **Grafana** | One UI for all three, with Prometheus, Loki and Tempo data sources provisioned from values files |
| **loadgen** | Sends 5 checkouts per second from inside the cluster with a realistic mix: 70% `sku-1`, 20% `sku-2` (200), 10% out of stock (409), 10% unknown SKU (404). Logs a status-code summary every 10 s |
| **Shop Health dashboard** | Six panels read top to bottom: checkout error rate (green/yellow/red at 1% and 5%), requests per second, 5xx rate by service with a 5% line, p95 latency with a 500 ms line, pod restarts, and 5xx log lines. Stored as JSON in Git and loaded by Grafana's dashboard sidecar from a labeled ConfigMap |

Configuration lives outside the images: service URLs and OpenTelemetry settings come from
environment variables and a ConfigMap, so the same image runs on a laptop, in kind, or on EKS.

---

## Repository layout

```
ai-incident-manager/
├── apps/                     # checkout, payment, inventory (FastAPI + OpenTelemetry), loadgen
│   └── <service>/            #   main.py, requirements.txt, Dockerfile
├── deploy/k8s/               # Namespace, OTel ConfigMap, Deployments and Services, loadgen
├── infra/kind/               # kind cluster definition
├── observability/
│   ├── values/               # Helm values: kube-prometheus-stack, loki, tempo, otel-collector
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
```

**3. Observability stack**
```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts
helm repo update

helm upgrade --install monitoring prometheus-community/kube-prometheus-stack -n observability --create-namespace -f observability/values/kube-prometheus-stack.yaml --wait --timeout 10m
helm upgrade --install loki grafana/loki -n observability -f observability/values/loki.yaml --wait --timeout 10m
helm upgrade --install tempo grafana/tempo -n observability -f observability/values/tempo.yaml --wait --timeout 10m
helm upgrade --install otel-collector open-telemetry/opentelemetry-collector -n observability -f observability/values/otel-collector.yaml --wait --timeout 5m
kubectl apply -f observability/dashboards/shop-health-configmap.yaml
```

**4. Services and load generator**
```bash
kubectl apply -f deploy/k8s/
kubectl get pods -n shop
kubectl logs -n shop deploy/loadgen --tail=3     # e.g. loadgen: {200: 40, 409: 5, 404: 5}
```

**5. Look**
```bash
kubectl port-forward -n observability svc/monitoring-grafana 3000:80
```
Open http://localhost:3000 (local login `admin` / `admin`) and go to **Dashboards → Shop Health**.
Traffic is already flowing from the load generator. To dig deeper, use Explore:
- **Tempo:** TraceQL `{ resource.service.name = "checkout" && name = "POST /checkout" }`
- **Loki:** `{k8s_namespace_name="shop"} != "/healthz"`
- **Prometheus:** the RED queries in [`observability/queries.md`](observability/queries.md)

**Tear down**
```bash
kind delete cluster --name incident-lab
```

---

## Incident drill: payment loses its database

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

**Fix it with a rollback**, the same action the agent will recommend:
```bash
kubectl rollout history deploy/payment -n shop
kubectl rollout undo deploy/payment -n shop
```
The service recovered within seconds; the dashboard turned green after **about two minutes**,
because measurement lags: metrics are exported every 15 s, error rates average over 1 minute,
and the dashboard refreshes every 10 s. The agent must wait that long before declaring recovery.

**What the drill exposed**
- Neither the bad change nor the rollback left any record in Git. Nobody could tell later who
  changed what. GitOps (next step) makes every change, including rollbacks, a commit.
- A shallow health check hides real outages. Self-healing cannot fix a config error.
- `rollout undo` creates a new revision with the old settings; history only moves forward.

---

## Things learned along the way

- **Duplicate YAML keys deploy silently.** A misplaced line set `PAYMENT_URL=checkout` with no
  error from `kubectl`. Only the editor's Problems panel caught it, which is the same class of
  bad config change the agent is meant to diagnose.
- **ConfigMap changes need a restart.** Environment variables are read once at container start;
  `kubectl rollout restart` applies them.
- **Health checks drown real signal.** Probes made up about 90% of logs, metrics and traces.
  `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS=healthz` removes them from telemetry.
- **Percentiles are only as precise as the buckets.** Payment's real p95 is about 145 ms, but
  the default histogram buckets (100–250 ms) make Prometheus estimate about 237 ms.
- **`port-forward` to a Service sticks to one pod.** Real load balancing happens between
  services; per-pod log prefixes (`kubectl logs --prefix`) show it.
- **"No data" is not "zero".** With no failures, an error-rate query returns nothing and a panel
  shows "No data" instead of 0%. `or vector(0)` (single value) and `or … * 0` (per service) fix it.
- **Metrics reveal business logic.** Payment gets about 80% of checkout's traffic, because
  out-of-stock and unknown orders stop at inventory. A change in that ratio is itself evidence.
- **Dashboards belong in Git too.** Exported JSON in a ConfigMap labeled `grafana_dashboard: "1"`
  is loaded by Grafana's sidecar, so the dashboard survives a rebuilt cluster and changes are reviewed.

---

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1. Platform | kind, services, OpenTelemetry, Prometheus/Loki/Tempo/Grafana, load generator and dashboard, **Helm chart and ArgoCD** | In progress (7 of 8 steps) |
| 2. Alert to agent | Alert rules, Alertmanager webhook, agent skeleton, Postgres incident and audit tables | Planned |
| 3. Investigation | LangGraph agent with read-only tools for metrics, logs, traces, deploys and Kubernetes state | Planned |
| 4. Slack and approval | Diagnosis in Slack, Approve/Reject, executor that rolls back through GitOps | Planned |
| 5. Evaluation | 10 injected failure scenarios, scoring, offline evals in CI | Planned |
| 6. AWS | Terraform for VPC, EKS, ECR, IRSA; CI/CD with Trivy and cosign | Planned |
| 7. Publish | Architecture diagram, ADRs, results write-up, demo video | Planned |

Evaluation results (service, root-cause and action accuracy, time to diagnosis, cost per
incident) will be published here, including the misses and why they happened.

---

*Local development only: the Grafana password and plain-text in-cluster traffic are for a
throwaway kind cluster, not a real environment.*
