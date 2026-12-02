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

    deploys.sort(key=lambda d: d["deployed_at"], reverse=True)
    return {"window_hours": hours, "deploys": deploys}


if __name__ == "__main__":
    # Try it: python -m tools.deploys [hours]   (uses your kubeconfig and the public GitHub API)
    window = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    print(json.dumps(fetch_deploys(hours=window), indent=2))
