# AI Incident Manager

An AI assistant that investigates Kubernetes production incidents. When an alert fires, it
gathers metrics, logs, traces and deploy history, names the likely root cause with evidence,
and proposes a fix that **a human must approve** before anything runs.

**Status:** Phase 1 (platform) in progress. Steps 1–6 of 8 are done: the cluster, three
instrumented services, and a full observability stack. Everything runs locally on kind.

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
│ checkout ──► inventory    │ ───────► │ OpenTelemetry Collector│   metrics ─► Prometheus ─┼─► Grafana
│     └─────► payment       │          │ (DaemonSet, per node)  │   logs ────► Loki ──────┘
│ 2 replicas each, probes,  │ ─stdout─►│ reads pod log files,   │
│ resource limits           │          │ adds k8s metadata      │   Prometheus ─► Alertmanager
└───────────────────────────┘          └────────────────────────┘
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

Configuration lives outside the images: service URLs and OpenTelemetry settings come from
environment variables and a ConfigMap, so the same image runs on a laptop, in kind, or on EKS.

---

## Repository layout

```
ai-incident-manager/
├── apps/                     # checkout, payment, inventory (FastAPI + OpenTelemetry)
│   └── <service>/            #   main.py, requirements.txt, Dockerfile
├── deploy/k8s/               # Namespace, OTel ConfigMap, Deployments and Services
├── infra/kind/               # kind cluster definition
├── observability/
│   ├── values/               # Helm values: kube-prometheus-stack, loki, tempo, otel-collector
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
for svc in checkout payment inventory; do docker build -t incident-lab/$svc:0.1.0 apps/$svc; done
for svc in checkout payment inventory; do kind load docker-image incident-lab/$svc:0.1.0 --name incident-lab; done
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
```

**4. Services**
```bash
kubectl apply -f deploy/k8s/
kubectl get pods -n shop
```

**5. Send traffic and look**
```bash
kubectl port-forward -n shop svc/checkout 8080:80
curl -X POST localhost:8080/checkout -H "Content-Type: application/json" -d '{"sku": "sku-1", "amount": 49.99}'

kubectl port-forward -n observability svc/monitoring-grafana 3000:80
```
Open http://localhost:3000 (local login `admin` / `admin`), then Explore:
- **Tempo:** TraceQL `{ resource.service.name = "checkout" && name = "POST /checkout" }`
- **Loki:** `{k8s_namespace_name="shop"} != "/healthz"`
- **Prometheus:** the RED queries in [`observability/queries.md`](observability/queries.md)

**Tear down**
```bash
kind delete cluster --name incident-lab
```

---

## Reproduce the headline fault by hand

Point payment at a database host that does not exist and watch the failure cascade:

```
checkout  POST /checkout     500   ← what the user sees
└─ payment POST /charge      503
   └─ db.connect            ERROR  server.address = wrong-db-host   ← root cause
```

In a trace, the root cause is the deepest failing span whose children are healthy. The
custom `db.connect` span turns "payment failed" into "payment could not reach `wrong-db-host`",
which is the evidence the agent will cite in its diagnosis.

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

---

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1. Platform | kind, services, OpenTelemetry, Prometheus/Loki/Tempo/Grafana, **load generator and dashboard**, **ArgoCD and Helm** | In progress (6 of 8 steps) |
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
