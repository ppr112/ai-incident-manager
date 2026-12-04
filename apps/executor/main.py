"""Incident executor: the only component that changes anything.

It runs one approved, allowlisted action and records the result. It trusts nothing it is sent:
every check is redone against the database before it acts.
"""
import json
import logging
import os
import re
import subprocess
import tempfile
from datetime import timedelta

import psycopg
from fastapi import FastAPI, HTTPException
from kubernetes import client, config
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("executor")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/incidents")
ENABLED = os.getenv("EXECUTOR_ENABLED", "false").lower() == "true"  # kill switch: off unless set
REPO_URL = os.getenv("REPO_URL", "")
BRANCH = os.getenv("GIT_BRANCH", "main")
ALLOWED_PATH = os.getenv("ALLOWED_PATH", "deploy/charts/shop/")  # the only files a revert may touch
ARGOCD_NAMESPACE = os.getenv("ARGOCD_NAMESPACE", "argocd")
ARGOCD_APP = os.getenv("ARGOCD_APP", "shop")
APPROVAL_WINDOW = timedelta(minutes=30)
IMPLEMENTED = {"rollback_deployment"}  # everything else on the allowlist is refused for now

app = FastAPI(title="incident-executor")


class ExecuteRequest(BaseModel):
    investigation_id: int


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def audit(cur, incident_id, action, details):
    cur.execute(
        "INSERT INTO audit_log (incident_id, actor, action, details) VALUES (%s, 'executor', %s, %s)",
        (incident_id, action, json.dumps(details, default=str)),
    )


def _redact(text: str) -> str:
    """Never let the GitHub token appear in an error message, a log line or the audit log."""
    token = os.getenv("GITHUB_TOKEN", "")
    return text.replace(token, "***") if token else text


def _git(args, cwd=None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError(_redact(f"git {args[0]} failed: {result.stderr.strip()[-500:]}"))
    return result.stdout.strip()


def changed_files(workdir: str, commit: str) -> list[str]:
    return [f for f in _git(["show", "--name-only", "--format=", commit], cwd=workdir).splitlines() if f]


def rollback(commit: str, approver: str, incident_id: int, investigation_id: int) -> dict:
    """git revert one commit on the deploy branch and push it."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit or ""):
        raise ValueError(f"not a commit id: {commit!r}")
    token = os.environ["GITHUB_TOKEN"]
    auth_url = REPO_URL.replace("https://", f"https://x-access-token:{token}@", 1)

    with tempfile.TemporaryDirectory() as workdir:
        _git(["clone", "--quiet", "--branch", BRANCH, auth_url, workdir])

        files = changed_files(workdir, commit)
        outside = [f for f in files if not f.startswith(ALLOWED_PATH)]
        if not files or outside:
            raise ValueError(
                f"refusing to revert {commit}: it changes files outside {ALLOWED_PATH}: {outside or 'none'}"
            )

        subject = _git(["log", "-1", "--format=%s", commit], cwd=workdir)
        _git(["revert", "--no-commit", commit], cwd=workdir)
        message = (
            f'Revert "{subject}"\n\n'
            f"This reverts commit {commit}.\n"
            f"Approved by {approver} in Slack for incident #{incident_id} "
            f"(investigation {investigation_id}).\n"
            "Executed by incident-executor."
        )
        _git(["-c", "user.name=incident-executor",
              "-c", "user.email=incident-executor@users.noreply.github.com",
              "commit", "--quiet", "-m", message], cwd=workdir)
        new_commit = _git(["rev-parse", "--short", "HEAD"], cwd=workdir)
        _git(["push", "--quiet", "origin", f"HEAD:{BRANCH}"], cwd=workdir)

    return {"reverted": commit, "new_commit": new_commit, "files": files}


def refresh_argocd() -> None:
    """Ask Argo CD to look at Git now instead of within ~3 minutes (same as clicking Refresh)."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    client.CustomObjectsApi().patch_namespaced_custom_object(
        "argoproj.io", "v1alpha1", ARGOCD_NAMESPACE, "applications", ARGOCD_APP,
        {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "normal"}}},  # sent as a merge patch
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok", "enabled": ENABLED}


@app.post("/execute")
def execute(req: ExecuteRequest):
    # 1. Re-check everything against the database, then claim the job ("first one wins")
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM investigations WHERE id = %s", (req.investigation_id,))
        inv = cur.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="no such investigation")
        rec = inv["recommendation"] or {}

        refusal = None
        if not ENABLED:
            refusal = "the executor is switched off (kill switch)"
        elif inv["decision"] != "approved":
            refusal = f"not approved (decision: {inv['decision']})"
        elif inv["decided_at"] > inv["finished_at"] + APPROVAL_WINDOW:
            refusal = "approved after the 30-minute window"
        elif rec.get("action") not in IMPLEMENTED:
            refusal = f"action {rec.get('action')!r} is not implemented by the executor yet"
        if refusal:
            audit(cur, inv["incident_id"], "execution_refused",
                  {"investigation_id": inv["id"], "reason": refusal})
            log.warning("REFUSED investigation %s: %s", inv["id"], refusal)
            return {"status": "refused", "reason": refusal}

        cur.execute(
            """UPDATE investigations SET execution_status = 'running', execution_started_at = now()
               WHERE id = %s AND execution_status IS NULL RETURNING id""",
            (inv["id"],),
        )
        if cur.fetchone() is None:
            return {"status": "refused", "reason": f"already executed ({inv['execution_status']})"}
        audit(cur, inv["incident_id"], "execution_started",
              {"investigation_id": inv["id"], "action": rec.get("action"),
               "revert_commit": rec.get("revert_commit")})
    # (the claim is committed here, before the slow work starts)

    # 2. Do it
    approver = f"slack:{inv['decided_by']}"
    try:
        result = rollback(rec.get("revert_commit"), approver, inv["incident_id"], inv["id"])
        status, action = "succeeded", "rollback_executed"
    except Exception as e:  # noqa: BLE001 - every failure is recorded
        result, status, action = {"error": _redact(str(e))}, "failed", "execution_failed"

    if status == "succeeded":
        try:
            refresh_argocd()
            result["argocd_refresh"] = "requested"
        except Exception as e:  # noqa: BLE001 - the commit is pushed; Argo CD will still find it
            result["argocd_refresh"] = f"failed ({type(e).__name__}); Argo CD will pick it up within ~3 min"

    # 3. Record the outcome
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE investigations SET execution_status = %s, execution_finished_at = now(),
                 execution_result = %s WHERE id = %s""",
            (status, Jsonb(result), inv["id"]),
        )
        audit(cur, inv["incident_id"], action, {"investigation_id": inv["id"], **result})
    log.warning("EXECUTION %s for investigation %s: %s", status.upper(), inv["id"], result)
    return {"status": status, **result}
