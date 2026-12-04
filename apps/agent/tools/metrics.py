"""Read-only metrics tool: RED numbers per service from Prometheus."""

import json
import math
import os

import httpx

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")

# Your queries from observability/queries.md (healthz excluded, per service)
QUERIES = {
    # "Now" uses a 2-minute window: samples arrive every 15 s but reach Prometheus late (app ->
    # OTel Collector -> remote write), and a 1-minute window was sometimes empty during an outage.
    "error_rate": (
        '(sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz", http_status_code=~"5.."}[2m]))'
        ' or sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz"}[2m])) * 0)'
        ' / sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz"}[2m]))'
    ),
    "requests_per_sec": 'sum by (service_name) (rate(http_server_duration_milliseconds_count{http_target!="/healthz"}[2m]))',
    "p95_latency_ms": 'histogram_quantile(0.95, sum by (le, service_name) (rate(http_server_duration_milliseconds_bucket{http_target!="/healthz"}[5m])))',
}


def _clean(value):
    """Round numbers; turn NaN (no traffic) into None so it's valid JSON."""
    if value is None or math.isnan(value):
        return None
    return round(value, 4)


def _instant(client, query):
    """Run one PromQL query 'now'; return {service_name: value}."""
    resp = client.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query})
    resp.raise_for_status()
    return {
        s["metric"].get("service_name", "unknown"): float(s["value"][1])
        for s in resp.json()["data"]["result"]
    }


def fetch_metrics(window_minutes: int = 30) -> dict:
    """For every service: each RED metric now, and its worst value in the window."""
    result: dict = {}
    with httpx.Client(timeout=10) as client:
        for name, query in QUERIES.items():
            now = _instant(client, query)
            worst = _instant(client, f"max_over_time(({query})[{window_minutes}m:1m])")
            for service in sorted(set(now) | set(worst)):
                result.setdefault(service, {})[name] = {
                    "now": _clean(now.get(service)),
                    f"max_last_{window_minutes}m": _clean(
                        max(
                            v
                            for v in (now.get(service), worst.get(service))
                            if v is not None
                        )
                        if (service in now or service in worst)
                        else None
                    ),
                }
    return result


if __name__ == "__main__":
    # Try it: python -m tools.metrics  (needs a Prometheus port-forward on 9090)
    print(json.dumps(fetch_metrics(), indent=2))
