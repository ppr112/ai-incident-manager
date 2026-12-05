"""Read-only deploys tool: recent Argo CD syncs and the Git commits behind them."""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import httpx
from kubernetes import client, config

ARGOCD_NAMESPACE = os.getenv("ARGOCD_NAMESPACE", "argocd")
WATCHED_APPS = os.getenv("WATCHED_APPS", "shop").split(
    ","
)  # the apps the agent investigates
MAX_PATCH_LINES = 40  # trim big diffs before the LLM sees them


def _load_kube_config():
    """Inside the cluster use the pod's own identity; on your Mac use ~/.kube/config."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def _github_commit(http, repo_url: str, sha: str) -> dict:
    match = re.search(r"github\.com[/:]([^/]+)/([^/.]+)", repo_url)
    if not match:
        return {"error": "not a GitHub repo"}
    owner, repo = match.groups()
    resp = http.get(
        f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}",
        headers={"Accept": "application/vnd.github+json"},
    )
    if resp.status_code != 200:
        return {"error": f"GitHub API returned {resp.status_code}"}
    c = resp.json()
    return {
        "message": c["commit"]["message"].splitlines()[0],
        "author": c["commit"]["author"]["name"],
        "committed_at": c["commit"]["author"]["date"],
        "files": [
            {
                "file": f["filename"],
                "patch": "\n".join(
                    (f.get("patch") or "").splitlines()[:MAX_PATCH_LINES]
                ),
            }
            for f in c.get("files", [])
        ],
    }


def _github_compare(http, repo_url: str, base: str, head: str, path: str) -> dict:
    """All commits and the combined diff between two deployed revisions, limited to `path`."""
    match = re.search(r"github\.com[/:]([^/]+)/([^/.]+)", repo_url)
    if not match:
        return {"error": "not a GitHub repo"}
    owner, repo = match.groups()
    resp = http.get(
        f"https://api.github.com/repos/{owner}/{repo}/compare/{base}...{head}",
        headers={"Accept": "application/vnd.github+json"},
    )
    if resp.status_code != 200:
        return {"error": f"GitHub API returned {resp.status_code}"}
    data = resp.json()
    return {
        "commits": [
            {
                "sha": c["sha"][:7],
                "message": c["commit"]["message"].splitlines()[0],
                "author": c["commit"]["author"]["name"],
            }
            for c in data.get("commits", [])
        ],
        "files": [
            {
                "file": f["filename"],
                "patch": "\n".join(
                    (f.get("patch") or "").splitlines()[:MAX_PATCH_LINES]
                ),
            }
            for f in data.get("files", [])
            if f["filename"].startswith(
                path
            )  # only this app's chart, e.g. deploy/charts/shop
        ],
    }


def fetch_deploys(hours: int = 2) -> dict:
    """Every Argo CD sync of the watched apps in the last `hours`, newest first, with its commit."""
    _load_kube_config()
    api = client.CustomObjectsApi()
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    deploys = []

    with httpx.Client(timeout=15) as http:
        for app in WATCHED_APPS:
            obj = api.get_namespaced_custom_object(
                "argoproj.io", "v1alpha1", ARGOCD_NAMESPACE, "applications", app
            )
            repo_url = obj["spec"]["source"]["repoURL"]
            app_path = obj["spec"]["source"]["path"]  # e.g. "deploy/charts/shop"
            history = sorted(
                obj.get("status", {}).get("history", []),
                key=lambda e: e["deployedAt"],
                reverse=True,
            )
            for i, entry in enumerate(history):
                deployed_at = datetime.fromisoformat(
                    entry["deployedAt"].replace("Z", "+00:00")
                )
                if (
                    deployed_at < since and i >= 3
                ):  # always keep the 3 most recent deploys
                    continue
                initiated = entry.get("initiatedBy", {})
                deploys.append(
                    {
                        "app": app,
                        "deployed_at": entry["deployedAt"],
                        "revision": entry["revision"][:7],
                        "sync": "completed",
                        "initiated_by": "automated sync"
                        if initiated.get("automated")
                        else initiated.get("username", "unknown"),
                        "changes": (
                            _github_compare(
                                http,
                                repo_url,
                                history[i + 1]["revision"],
                                entry["revision"],
                                app_path,
                            )
                            if i + 1 < len(history)
                            else _github_commit(http, repo_url, entry["revision"])
                        ),
                    }
                )

            unfinished = _unfinished_sync(http, obj, history, repo_url, app_path)
            if unfinished:
                deploys.append({"app": app, **unfinished})

    deploys.sort(key=lambda d: d["deployed_at"], reverse=True)
    return {"window_hours": hours, "deploys": deploys}


def _unfinished_sync(http, obj: dict, history: list, repo_url: str, app_path: str):
    """A sync that is still running or failed is not in Argo CD's history yet, but its changes
    may already be live (eval s10: payment got the change while another resource failed)."""
    op = obj.get("status", {}).get("operationState") or {}
    if op.get("phase") not in ("Running", "Failed", "Error"):
        return None
    revision = (op.get("syncResult") or {}).get("revision") or (
        (op.get("operation") or {}).get("sync") or {}
    ).get("revision")
    if not revision or (history and history[0]["revision"] == revision):
        return None  # e.g. a retry of something already recorded
    failed = [
        f"{r.get('kind')}/{r.get('name')}: {(r.get('message') or '')[:150]}"
        for r in (op.get("syncResult") or {}).get("resources", [])
        if r.get("status") == "SyncFailed"
    ]
    return {
        "deployed_at": op.get("startedAt"),
        "revision": revision[:7],
        "sync": "in progress (not finished, may be partly applied)"
        if op.get("phase") == "Running"
        else "failed (may be partly applied)",
        "sync_message": (op.get("message") or "")[:300],
        "failed_resources": failed[:5],
        "initiated_by": "automated sync"
        if (op.get("operation") or {}).get("initiatedBy", {}).get("automated")
        else "unknown",
        "changes": _github_compare(http, repo_url, history[0]["revision"], revision, app_path)
        if history
        else _github_commit(http, repo_url, revision),
    }


if __name__ == "__main__":
    # Try it: python -m tools.deploys [hours]   (uses your kubeconfig and the public GitHub API)
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    print(json.dumps(fetch_deploys(hours=window), indent=2))
