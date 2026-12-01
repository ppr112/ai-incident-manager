"""Read-only traces tool: where failing checkout requests actually break, from Tempo."""

import json
import os
import sys
import time
from collections import Counter

import httpx

TEMPO_URL = os.getenv("TEMPO_URL", "http://localhost:3200")

# Internal ASGI spans ("http send" / "http receive") are noise, not causes
NOISE_SUFFIXES = (" http send", " http receive")


def _attrs(items) -> dict:
    """OTLP attributes are [{key, value: {stringValue: ...}}]; turn them into a plain dict."""
    return {a["key"]: next(iter(a["value"].values()), None) for a in items or []}


def _spans(trace_json):
    """Yield (service_name, span) for every span in a trace, whatever the response shape."""
    batches = trace_json.get("batches") or trace_json.get("trace", {}).get(
        "resourceSpans", []
    )
    for batch in batches:
        service = _attrs(batch.get("resource", {}).get("attributes")).get(
            "service.name", "unknown"
        )
        for scope in (
            batch.get("scopeSpans") or batch.get("instrumentationLibrarySpans") or []
        ):
            for span in scope.get("spans", []):
                yield service, span


def _failing_checkout_trace_ids(client, minutes: int, sample: int) -> list[str]:
    end = int(time.time())
    query = '{ resource.service.name = "checkout" && span.http.status_code >= 500 }'  # TraceQL
    resp = client.get(
        f"{TEMPO_URL}/api/search",
        params={"q": query, "start": end - minutes * 60, "end": end, "limit": sample},
    )
    resp.raise_for_status()
    return [t["traceID"] for t in resp.json().get("traces", [])]


def fetch_traces(minutes: int = 15, sample: int = 5) -> dict:
    """Deepest failing spans across a sample of failing checkout traces."""
    culprits: Counter = Counter()
    details: dict = {}
    with httpx.Client(timeout=15) as client:
        trace_ids = _failing_checkout_trace_ids(client, minutes, sample)
        for trace_id in trace_ids:
            resp = client.get(f"{TEMPO_URL}/api/traces/{trace_id}")
            resp.raise_for_status()

            spans = {}
            for service, s in _spans(resp.json()):
                if s["name"].endswith(NOISE_SUFFIXES):
                    continue
                spans[s["spanId"]] = {
                    "service": service,
                    "name": s["name"],
                    "parent": s.get("parentSpanId"),
                    "error": s.get("status", {}).get("code") in ("STATUS_CODE_ERROR", 2)
                    and int(_attrs(s.get("attributes")).get("http.status_code") or 500)
                    >= 500,
                    "attrs": _attrs(s.get("attributes")),
                    "events": s.get("events", []),
                }

            failing = {sid: sp for sid, sp in spans.items() if sp["error"]}
            parents_of_failing = {sp["parent"] for sp in failing.values()}
            deepest = [
                sp for sid, sp in failing.items() if sid not in parents_of_failing
            ]

            for sp in deepest:
                key = f"{sp['service']}: {sp['name']}"
                culprits[key] += 1
                exc = next(
                    (e for e in sp["events"] if e.get("name") == "exception"), None
                )
                details.setdefault(
                    key,
                    {
                        "attributes": {
                            k: v
                            for k, v in sp["attrs"].items()
                            if k.startswith(("server.", "http.", "db."))
                        },
                        "exception": _attrs(exc.get("attributes")).get(
                            "exception.message"
                        )
                        if exc
                        else None,
                        "example_trace_id": trace_id,
                    },
                )

    return {
        "window_minutes": minutes,
        "failing_traces_sampled": len(trace_ids),
        "deepest_failing_spans": [
            {"span": k, "count": n, **details[k]} for k, n in culprits.most_common()
        ],
    }


if __name__ == "__main__":
    # Try it: python -m tools.traces [minutes]   (needs a Tempo port-forward on 3200)
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    print(json.dumps(fetch_traces(minutes=window), indent=2))
