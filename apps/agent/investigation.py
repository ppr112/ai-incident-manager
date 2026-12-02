"""Investigation graph, part 1: gather evidence from all five tools in parallel (no LLM yet)."""

import json
import operator
import sys
import time
from datetime import datetime, timezone
from typing import Annotated

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel
from hypothesis import hypothesize
from impact import assess_impact
from recommend import recommend

from tools.deploys import fetch_deploys
from tools.k8s import describe_k8s
from tools.logs import fetch_logs
from tools.metrics import fetch_metrics
from tools.traces import fetch_traces


# --- The state that travels through the graph ---
class IncidentState(BaseModel):
    incident: dict  # alertname, service, started_at, ...
    window_minutes: int = 15  # how far back the tools look
    metrics: dict | None = None
    logs: dict | None = None
    traces: dict | None = None
    deploys: dict | None = None
    k8s: dict | None = None
    # Five nodes add to this list at the same time; operator.add merges their entries
    tool_runs: Annotated[list[dict], operator.add] = []
    evidence: dict | None = None
    hypothesis: dict | None = None
    impact: dict | None = None
    recommendation: dict | None = None


def _safe(name, fn, **kwargs):
    """Run one tool; never let one broken tool stop the whole investigation."""
    started = time.monotonic()
    try:
        result, ok = fn(**kwargs), True
    except Exception as e:  # noqa: BLE001 - we want to record any failure
        result, ok = {"error": f"{type(e).__name__}: {e}"}, False
    return result, {
        "tool": name,
        "ok": ok,
        "seconds": round(time.monotonic() - started, 2),
    }


# --- Five gather nodes (plain Python, read-only) ---
def gather_metrics(s: IncidentState):
    result, run = _safe("fetch_metrics", fetch_metrics, window_minutes=s.window_minutes)
    return {"metrics": result, "tool_runs": [run]}


def gather_logs(s: IncidentState):
    result, run = _safe("fetch_logs", fetch_logs, minutes=s.window_minutes)
    return {"logs": result, "tool_runs": [run]}


def gather_traces(s: IncidentState):
    result, run = _safe("fetch_traces", fetch_traces, minutes=s.window_minutes)
    return {"traces": result, "tool_runs": [run]}


def gather_deploys(s: IncidentState):
    result, run = _safe("fetch_deploys", fetch_deploys, hours=2)
    return {"deploys": result, "tool_runs": [run]}


def gather_k8s(s: IncidentState):
    result, run = _safe("describe_k8s", describe_k8s, minutes=s.window_minutes)
    return {"k8s": result, "tool_runs": [run]}


def _rank_suspects(metrics: dict, traces: dict) -> list[dict]:
    """Score services: where traces say failures start counts most, then current error rate."""
    scores: dict[str, float] = {}
    for span in traces.get("deepest_failing_spans", []):
        service = span["span"].split(":")[0]
        scores[service] = scores.get(service, 0) + 10 * span["count"]
    for service, m in metrics.items():
        if not isinstance(m, dict) or "error_rate" not in m:
            continue
        rate = m["error_rate"]["now"] or 0
        if rate > 0.05:
            scores[service] = scores.get(service, 0) + rate * 100
    return [
        {"service": svc, "score": round(score, 1)}
        for svc, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    ]


def assemble_evidence(s: IncidentState):
    """Join point: runs once all five gather nodes have finished."""
    evidence = {
        "incident": s.incident,
        "window_minutes": s.window_minutes,
        "suspect_services": _rank_suspects(s.metrics or {}, s.traces or {}),
        "metrics": s.metrics,
        "logs": s.logs,
        "traces": s.traces,
        "deploys": s.deploys,
        "kubernetes": s.k8s,
        "tool_runs": s.tool_runs,
    }
    size = len(json.dumps(evidence, default=str))
    evidence["size"] = {"characters": size, "approx_tokens": size // 4}
    return {"evidence": evidence}


def hypothesize_root_cause(s: IncidentState):
    """The first of the three LLM nodes in the design."""
    try:
        result = hypothesize(s.evidence)
    except Exception as e:  # noqa: BLE001 - record any failure, don't crash the investigation
        result = {
            "error": f"{type(e).__name__}: {e}",
            "needs_human_investigation": True,
        }
    return {"hypothesis": result}


def assess_impact_node(s: IncidentState):
    return {"impact": assess_impact(s.evidence)}


def recommend_remediation(s: IncidentState):
    """The third LLM node: one action from the allowlist, validated in code."""
    try:
        result = recommend(s.hypothesis or {}, s.impact or {}, s.evidence or {})
    except Exception as e:  # noqa: BLE001
        result = {
            "action": "open_ticket",
            "reason": f"recommendation failed: {type(e).__name__}: {e}",
            "requires_approval": False,
        }
    return {"recommendation": result}


# --- Wire the graph ---
builder = StateGraph(IncidentState)
gather_nodes = {
    "gather_metrics": gather_metrics,
    "gather_logs": gather_logs,
    "gather_traces": gather_traces,
    "gather_deploys": gather_deploys,
    "gather_k8s": gather_k8s,
}
for name, fn in gather_nodes.items():
    builder.add_node(name, fn)
    builder.add_edge(START, name)  # fan out: all start together
builder.add_node("assemble_evidence", assemble_evidence)
builder.add_edge(list(gather_nodes), "assemble_evidence")  # fan in: wait for all five

builder.add_node("hypothesize_root_cause", hypothesize_root_cause)
builder.add_node("assess_impact", assess_impact_node)
builder.add_edge("assemble_evidence", "hypothesize_root_cause")  # these two run
builder.add_edge("assemble_evidence", "assess_impact")  # side by side

builder.add_node("recommend_remediation", recommend_remediation)
builder.add_edge(
    ["hypothesize_root_cause", "assess_impact"], "recommend_remediation"
)  # waits for both
builder.add_edge("recommend_remediation", END)
graph = builder.compile()


if __name__ == "__main__":
    # Try it: python -m investigation [window_minutes]
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    incident = {
        "alertname": "CheckoutHighErrorRate",
        "service": "checkout",
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    final = graph.invoke({"incident": incident, "window_minutes": window})
    print(
        json.dumps(
            {
                "hypothesis": final["hypothesis"],
                "impact": final["impact"],
                "recommendation": final["recommendation"],
            },
            indent=2,
            default=str,
        )
    )
