"""Read-only logs tool: top error patterns from Loki, grouped and counted."""

import json
import os
import re
import sys
import time
from collections import Counter

import httpx

LOKI_URL = os.getenv("LOKI_URL", "http://localhost:3100")

# Lines that look like problems: error words, or an access log with a 5xx status
ERROR_FILTER = r'(?i)error|exception|refused|unreachable|timeout|" 5[0-9][0-9] '


def _normalize(line: str) -> str:
    """Make similar lines identical so they can be counted as one pattern."""
    line = re.sub(
        r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[.,]\d+", "<time>", line
    )  # 2026-12-01 14:39:39,426
    line = re.sub(
        r"\d+\.\d+\.\d+\.\d+(:\d+)?", "<ip>", line
    )  # 10.244.1.9:49974 -> <ip>
    line = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", line)  # trace IDs, hashes
    line = re.sub(r"\b\d{4,}\b", "<n>", line)  # long numbers only; keeps 503, HTTP/1.1
    return line.strip()[:300]


def fetch_logs(
    service: str | None = None, minutes: int = 15, top: int = 20, limit: int = 2000
) -> dict:
    """Top error-log patterns in the shop over the last `minutes`, optionally for one service."""
    selector = '{k8s_namespace_name="shop"'
    if service:
        selector += f', k8s_deployment_name="{service}"'
    selector += "}"
    query = f'{selector} != "/healthz" |~ `{ERROR_FILTER}`'

    end = time.time_ns()
    start = end - minutes * 60 * 1_000_000_000  # Loki wants nanoseconds

    with httpx.Client(timeout=15) as client:
        resp = client.get(
            f"{LOKI_URL}/loki/api/v1/query_range",
            params={
                "query": query,
                "start": start,
                "end": end,
                "limit": limit,
                "direction": "backward",
            },
        )
        resp.raise_for_status()

    patterns: Counter = Counter()
    per_service: Counter = Counter()
    examples: dict = {}
    for stream in resp.json()["data"]["result"]:
        svc = stream["stream"].get("k8s_deployment_name", "unknown")
        for _timestamp, line in stream["values"]:
            pattern = f"[{svc}] {_normalize(line)}"
            patterns[pattern] += 1
            per_service[svc] += 1
            examples.setdefault(pattern, line[:300])

    total = sum(per_service.values())
    return {
        "query": query,
        "window_minutes": minutes,
        "matched_lines": total,
        "truncated": total >= limit,  # True = there were more lines than we fetched
        "lines_per_service": dict(per_service),
        "top_patterns": [
            {"pattern": p, "count": n, "example": examples[p]}
            for p, n in patterns.most_common(top)
        ],
    }


if __name__ == "__main__":
    # Try it: python -m tools.logs [minutes]   (needs a Loki port-forward on 3100)
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    print(json.dumps(fetch_logs(minutes=window), indent=2))
