    # Service health queries (RED method)

Metric: `http_server_duration_milliseconds` (OpenTelemetry, from each service).
Labels used: `service_name`, `http_target`, `http_status_code`.
Health checks (`/healthz`) are excluded so they don't hide real traffic.

## Rate: requests per second, per service
```promql
sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz"}[1m]))
```

## Errors: share of requests returning 5xx (0 to 1), per service
Alert threshold in the design doc: above 0.05 (5%) for 2 minutes on checkout.
```promql
sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz", http_status_code=~"5.."}[1m]))
/
sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz"}[1m]))
```

## Duration: p95 latency in milliseconds, per service
```promql
histogram_quantile(0.95, sum by (le, service_name) (rate(http_server_duration_milliseconds_bucket{http_target!="/healthz"}[5m])))
```

## Logs (Loki): shop traffic without health checks
```logql
{k8s_namespace_name="shop"} != "/healthz"
```