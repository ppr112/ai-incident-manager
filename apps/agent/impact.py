"""Impact assessment: plain arithmetic over the evidence (no LLM - numbers come from math)."""

import re
from datetime import datetime, timezone

USER_FACING = "checkout"  # the service real customers talk to
ENDPOINT = re.compile(r'\[(\w+)\].*"(GET|POST|PUT|DELETE) (\S+) HTTP/[\d.]+" (5\d\d)')


def assess_impact(evidence: dict, threshold: float = 0.05) -> dict:
    metrics = evidence.get("metrics") or {}

    def metric(service, name, key="now"):
        """The value, or None when Prometheus had no data. Never turn "no data" into 0."""
        return ((metrics.get(service) or {}).get(name) or {}).get(key)

    def worst(service, name):
        series = (metrics.get(service) or {}).get(name) or {}
        key = next((k for k in series if k.startswith("max_")), None)
        return series.get(key) if key else None

    error_now = metric(USER_FACING, "error_rate")
    rps_now = metric(USER_FACING, "requests_per_sec")
    error_worst = worst(USER_FACING, "error_rate")
    rps = rps_now if rps_now is not None else worst(USER_FACING, "requests_per_sec")

    if error_now is not None:
        ongoing, basis = error_now > threshold, "metrics"
    else:
        # No fresh error rate. The investigation only starts while the alert is firing, so the
        # safe assumption is that users are still affected; a human sees "metrics delayed".
        ongoing, basis = True, "alert firing, metrics delayed"

    minutes = None
    started = (evidence.get("incident") or {}).get("started_at")
    if started:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        minutes = round((datetime.now(timezone.utc) - start).total_seconds() / 60, 1)

    endpoints: dict[str, int] = {}
    for p in (evidence.get("logs") or {}).get("top_patterns", []):
        match = ENDPOINT.search(p["pattern"])
        if match:
            service, method, path, status = match.groups()
            key = f"{service} {method} {path} -> {status}"
            endpoints[key] = endpoints.get(key, 0) + p["count"]

    return {
        "user_facing_service": USER_FACING,
        "ongoing": ongoing,
        "ongoing_basis": basis,
        "checkout_error_rate_now": round(error_now, 4) if error_now is not None else None,
        "checkout_error_rate_worst": round(error_worst, 4) if error_worst is not None else None,
        "failing_checkouts_per_minute": round(error_now * rps_now * 60, 1)
        if error_now is not None and rps_now is not None
        else None,
        "minutes_since_incident_start": minutes,
        "estimated_failed_checkouts": round(error_worst * rps * 60 * minutes)
        if minutes and error_worst is not None and rps is not None
        else None,
        "failing_services": sorted(
            s for s in metrics if (metric(s, "error_rate") or 0) > threshold
        ),
        "failing_endpoints": endpoints,
    }
