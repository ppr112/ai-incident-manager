"""Score the incident agent against the expected answers in evals/scenarios.yaml.

For every run in evals/runs.yaml it reads the agent's latest investigation through the agent's
API and checks four things: the faulty service, the root cause, the action and (for rollbacks)
the exact commit. It also measures time to diagnosis and cost. Results go to the terminal and
to evals/results.md.

Usage (with the agent port-forwarded):
    kubectl port-forward -n agent svc/incident-agent 8080:80
    .venv/bin/python evals/score.py
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).parent
AGENT_URL = os.getenv("AGENT_URL", "http://localhost:8080")

# US dollars per million tokens (Anthropic API list prices, checked 2026-12-04).
PRICES = {"claude-opus-5-5": (4.00, 20.00)}
DEFAULT_MODEL = "claude-opus-5-5"


def get(path: str):
    with urllib.request.urlopen(f"{AGENT_URL}{path}", timeout=10) as r:
        return json.load(r)


def ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def cost(*parts: dict | None) -> float:
    """Price each LLM call (the hypothesis and the recommendation) by the model that answered."""
    total = 0.0
    for p in parts:
        if not p or "input_tokens" not in p:
            continue  # e.g. the recommendation skipped the LLM
        price_in, price_out = PRICES.get(p.get("model") or DEFAULT_MODEL, PRICES[DEFAULT_MODEL])
        total += p["input_tokens"] / 1e6 * price_in + p["output_tokens"] / 1e6 * price_out
    return total


def score_run(run: dict, scenario: dict, incidents: dict) -> dict:
    exp = scenario["expected"]
    row = {"scenario": scenario["id"] + (" (re-run after fix)" if run.get("rerun") else ""),
           "incident": run.get("incident"), "rerun": bool(run.get("rerun"))}

    if not run.get("incident"):
        return {**row, "result": "not detected"}

    # Score the agent's FIRST answer, so a re-run after a fix can't improve an old score.
    # A run can ask for another one, e.g. `investigation: last` for s10 (the second look).
    investigations = get(f"/incidents/{run['incident']}/investigations")
    if not investigations:
        return {**row, "result": "no investigation"}
    inv = investigations[-1] if run.get("investigation") == "last" else investigations[0]
    row["investigation"] = inv["id"]
    if inv.get("status") != "completed":
        return {**row, "result": f"investigation {inv.get('status')}"}

    hyp = inv.get("hypothesis") or {}
    rec = inv.get("recommendation") or {}
    cause_text = (hyp.get("root_cause") or "").lower()

    row["service_ok"] = (hyp.get("faulty_service") or "").lower() in [s.lower() for s in exp["service"]]
    row["cause_ok"] = any(k.lower() in cause_text for k in exp["cause_keywords"])
    row["action_ok"] = rec.get("action") == exp["action"]
    if exp["action"] == "rollback_deployment":
        want = (run.get("bad_commit") or "")[:7]
        got = (rec.get("revert_commit") or "")[:7]
        row["commit_ok"] = bool(want) and want == got
    else:
        row["commit_ok"] = None  # not a rollback: nothing to compare

    row["passed"] = all(row[k] is not False for k in ("service_ok", "cause_ok", "action_ok", "commit_ok"))
    row["result"] = "PASS" if row["passed"] else "FAIL"

    # Time from the alert firing to the diagnosis being ready
    # Only the automatic first investigation measures speed; a re-run starts whenever a human asks.
    started = incidents.get(run["incident"], {}).get("started_at")
    if started and inv.get("finished_at") and inv["id"] == investigations[0]["id"]:
        row["minutes"] = round((ts(inv["finished_at"]) - ts(started)).total_seconds() / 60, 1)
    row["cost_usd"] = round(cost(hyp, rec), 3)
    row["got"] = f"{hyp.get('faulty_service')} / {rec.get('action')} {rec.get('revert_commit') or ''}".strip()
    row["confidence"] = hyp.get("confidence")
    return row


def mark(value) -> str:
    return {True: "yes", False: "NO", None: "-"}[value]


def main() -> None:
    scenarios = {s["id"]: s for s in yaml.safe_load((HERE / "scenarios.yaml").read_text())["scenarios"]}
    runs = yaml.safe_load((HERE / "runs.yaml").read_text()).get("runs") or []
    if not runs:
        print("No runs yet: add them to evals/runs.yaml")
        return
    incidents = {i["id"]: i for i in get("/incidents")}

    rows = []
    for run in runs:
        if run["scenario"] not in scenarios:
            raise SystemExit(f"unknown scenario in runs.yaml: {run['scenario']}")
        rows.append(score_run(run, scenarios[run["scenario"]], incidents))

    lines = [
        "| Scenario | Incident | Service | Cause | Action | Commit | Result | Minutes | Cost $ | Agent said |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['scenario']} | {r['incident'] or '-'} | {mark(r.get('service_ok'))} | {mark(r.get('cause_ok'))} "
            f"| {mark(r.get('action_ok'))} | {mark(r.get('commit_ok'))} | {r['result']} | {r.get('minutes', '-')} "
            f"| {r.get('cost_usd', '-')} | {r.get('got', '')} |"
        )

    # The headline counts each scenario once, on its first real attempt; re-runs after a fix are
    # listed in the table but kept out of the totals.
    first = [r for r in rows if not r["rerun"]]
    scored = [r for r in first if "passed" in r]
    n = len(scored)

    def pct(key: str) -> str:
        vals = [r[key] for r in scored if r.get(key) is not None]
        return f"{sum(vals)}/{len(vals)}" if vals else "-"

    summary = [
        "",
        f"- Scenarios: {len(first)} (diagnosed: {n}, not detected or failed: {len(first) - n}); "
        f"re-runs after a fix: {sum(r['rerun'] for r in rows)} (not counted below)",
        f"- Passed: {sum(r['passed'] for r in scored)}/{len(first)} scenarios",
        f"- Service correct: {pct('service_ok')}, cause correct: {pct('cause_ok')}, "
        f"action correct: {pct('action_ok')}, right commit: {pct('commit_ok')}",
    ]
    minutes = sorted(r["minutes"] for r in scored if "minutes" in r)
    if minutes:
        summary.append(f"- Time to diagnosis (alert firing to diagnosis): median {minutes[len(minutes) // 2]} min, "
                       f"worst {minutes[-1]} min")
    if n:
        summary.append(f"- Cost per incident: average ${sum(r['cost_usd'] for r in scored) / n:.3f}")

    report = "\n".join(lines + summary) + "\n"
    print(report)
    (HERE / "results.md").write_text("# Evaluation results\n\n" + report)
    print("Written to evals/results.md")


if __name__ == "__main__":
    main()
