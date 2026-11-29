# AI Incident Manager

An AI assistant that investigates Kubernetes production incidents, finds the likely
root cause from metrics, logs, traces and deploy history, and proposes a fix that a
human must approve before it runs.

**Status:** Phase 1 (platform) in progress.

## Built so far
- Local Kubernetes cluster with kind (1 control plane, 2 workers)
- Three FastAPI microservices: checkout → inventory, payment
- Distributed tracing with OpenTelemetry, including custom spans
- Container images and Kubernetes manifests with probes and resource limits

## Coming next
Prometheus, Loki, Tempo and Grafana · ArgoCD (GitOps) · LangGraph agent with Slack
approval · evaluation against 10 injected failure scenarios · AWS EKS with Terraform
