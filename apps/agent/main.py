import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import psycopg
from fastapi import BackgroundTasks, FastAPI
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

import slack_actions
import slack_notify
from investigation import graph  # NEW: the LangGraph investigation

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://postgres@localhost:5432/incidents"
)
EXECUTOR_URL = os.getenv("EXECUTOR_URL", "http://incident-executor")

# NEW: idempotent migration - safe to run on every start
MIGRATION = """
CREATE TABLE IF NOT EXISTS investigations (
  id             BIGSERIAL PRIMARY KEY,
  incident_id    BIGINT NOT NULL REFERENCES incidents(id),
  status         TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
  started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at    TIMESTAMPTZ,
  hypothesis     JSONB,
  impact         JSONB,
  recommendation JSONB,
  evidence       JSONB
);
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS slack_channel TEXT;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS slack_ts TEXT;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS decision TEXT;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS decided_by TEXT;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS decided_at TIMESTAMPTZ;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS execution_status TEXT;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS execution_started_at TIMESTAMPTZ;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS execution_finished_at TIMESTAMPTZ;
ALTER TABLE investigations ADD COLUMN IF NOT EXISTS execution_result JSONB;
"""


def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


@asynccontextmanager
async def lifespan(_app):  # NEW: runs once at startup
    with connect() as conn:
        conn.execute(MIGRATION)
    log.info("database migration applied")
    slack_actions.start(connect, audit, execute_approved)  # Approve / Reject clicks
    yield


app = FastAPI(title="incident-agent", lifespan=lifespan)


class Alert(BaseModel):
    status: str
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    startsAt: datetime
    fingerprint: str


class AlertmanagerWebhook(BaseModel):
    status: str
    receiver: str
    alerts: list[Alert]


def _json(value):
    """Store any Python value as JSONB (datetimes become strings)."""
    return Jsonb(value, dumps=lambda v: json.dumps(v, default=str))


def audit(cur, incident_id, actor, action, details):
    cur.execute(
        "INSERT INTO audit_log (incident_id, actor, action, details) VALUES (%s, %s, %s, %s)",
        (incident_id, actor, action, json.dumps(details, default=str)),
    )


def investigate(incident_id: int):  # NEW: runs in the background
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM incidents WHERE id = %s", (incident_id,))
        inc = cur.fetchone()
        cur.execute(
            "INSERT INTO investigations (incident_id, status) VALUES (%s, 'running') RETURNING id",
            (incident_id,),
        )
        investigation_id = cur.fetchone()["id"]
        audit(
            cur,
            incident_id,
            "agent",
            "investigation_started",
            {"investigation_id": investigation_id},
        )

    # Look back from a little before the incident started (15-120 minutes)
    since_start = (datetime.now(timezone.utc) - inc["started_at"]).total_seconds() / 60
    window = int(min(120, max(15, since_start + 10)))
    incident = {
        k: inc[k]
        for k in ("id", "alertname", "service", "severity", "summary", "description")
    }
    incident["started_at"] = inc["started_at"].isoformat()

    log.info("investigating incident #%s (window %s min)", incident_id, window)
    try:
        final, status = (
            graph.invoke({"incident": incident, "window_minutes": window}),
            "completed",
        )
    except Exception as e:  # noqa: BLE001 - a failed investigation is recorded, not lost
        final, status = {"error": f"{type(e).__name__}: {e}"}, "failed"

    hypothesis = final.get("hypothesis") or {}
    recommendation = final.get("recommendation") or {}
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE investigations SET status = %s, finished_at = now(),
                 hypothesis = %s, impact = %s, recommendation = %s, evidence = %s
               WHERE id = %s""",
            (
                status,
                _json(hypothesis),
                _json(final.get("impact")),
                _json(recommendation),
                _json(final.get("evidence") or final),
                investigation_id,
            ),
        )
        audit(
            cur,
            incident_id,
            "agent",
            "diagnosis_recorded",
            {
                "investigation_id": investigation_id,
                "status": status,
                "root_cause": hypothesis.get("root_cause"),
                "confidence": hypothesis.get("confidence"),
                "recommended_action": recommendation.get("action"),
                "revert_commit": recommendation.get("revert_commit"),
            },
        )
    log.warning(
        "DIAGNOSIS #%s: %s (confidence %s) -> recommend %s",
        incident_id,
        hypothesis.get("root_cause"),
        hypothesis.get("confidence"),
        recommendation.get("action"),
    )

    # Post to Slack second: the diagnosis is already saved, so a Slack outage loses nothing
    if slack_notify.enabled():
        try:
            ts = slack_notify.post_diagnosis(
                incident, investigation_id, hypothesis, final.get("impact") or {}, recommendation
            )
            with connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE investigations SET slack_channel = %s, slack_ts = %s WHERE id = %s",
                    (slack_notify.CHANNEL, ts, investigation_id),
                )
                audit(cur, incident_id, "agent", "slack_posted",
                      {"investigation_id": investigation_id, "channel": slack_notify.CHANNEL, "ts": ts})
        except Exception as e:  # noqa: BLE001
            log.error("posting to Slack failed for incident #%s: %s", incident_id, e)


def execute_approved(investigation_id: int, channel: str, thread_ts: str):
    """After an Approve click: ask the executor to act, then report the outcome in the thread.

    The agent never changes anything itself; the executor re-checks the approval and does the work."""
    try:
        with httpx.Client(timeout=180) as http:
            response = http.post(f"{EXECUTOR_URL}/execute", json={"investigation_id": investigation_id})
            result = response.json()
    except Exception as e:  # noqa: BLE001
        result = {"status": "failed", "error": f"could not reach the executor: {type(e).__name__}"}

    if result.get("status") == "succeeded":
        text = (
            f"⚙️ *Executed*: reverted `{result.get('reverted')}` with new commit "
            f"`{result.get('new_commit')}` on main. Argo CD sync {result.get('argocd_refresh')}. "
            "Recovery is confirmed here when the alert resolves."
        )
    elif result.get("status") == "refused":
        text = f"🛑 *Not executed*: {result.get('reason')}."
    else:
        text = (f"⚠️ *Execution failed*: {result.get('error', 'unknown error')}. "
                "Check the audit log before retrying.")
    log.warning("EXECUTION for investigation %s: %s", investigation_id, result.get("status"))
    try:
        slack_notify.post_thread_reply(channel, thread_ts, text)
    except Exception as e:  # noqa: BLE001
        log.error("posting execution result to Slack failed: %s", e)


def notify_resolved(incident_id: int):
    """Reply "resolved" in the thread of every Slack message posted for this incident."""
    if not slack_notify.enabled():
        return
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM incidents WHERE id = %s", (incident_id,))
        inc = cur.fetchone()
        cur.execute(
            """SELECT slack_channel, slack_ts, max(id) AS latest FROM investigations
               WHERE incident_id = %s AND slack_ts IS NOT NULL
               GROUP BY slack_channel, slack_ts ORDER BY latest DESC""",
            (incident_id,),
        )
        threads = cur.fetchall()
    if not inc or not threads:
        return  # nothing was posted for this incident (e.g. Slack was down), so nothing to reply to

    minutes = round((inc["resolved_at"] - inc["started_at"]).total_seconds() / 60)
    text = (
        f"✅ *Resolved* at {inc['resolved_at']:%H:%M} UTC: {inc['alertname']} on "
        f"{inc['service']} is back below its threshold (incident #{incident_id} was open for "
        f"about {minutes} min)."
    )
    for i, thread in enumerate(threads):
        try:
            # Show it in the channel once (under the latest diagnosis); older threads get a quiet reply
            reply_ts = slack_notify.post_thread_reply(
                thread["slack_channel"], thread["slack_ts"], text, broadcast=(i == 0)
            )
            with connect() as conn, conn.cursor() as cur:
                audit(cur, incident_id, "agent", "slack_resolved_posted",
                      {"channel": thread["slack_channel"], "thread_ts": thread["slack_ts"], "ts": reply_ts})
        except Exception as e:  # noqa: BLE001 - a missed Slack reply must not break the webhook
            log.error("posting resolved notice to Slack failed for incident #%s: %s", incident_id, e)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/alerts")
def receive_alerts(payload: AlertmanagerWebhook, background: BackgroundTasks):
    opened = []  # NEW: incidents to investigate
    resolved = []  # incidents to announce as resolved in Slack
    with connect() as conn, conn.cursor() as cur:
        for alert in payload.alerts:
            name = alert.labels.get("alertname", "unknown")
            service = alert.labels.get("service", "unknown")

            if alert.status == "firing":
                cur.execute(
                    """
                    INSERT INTO incidents
                      (fingerprint, alertname, service, severity, summary, description, status, started_at)
                    VALUES (%s, %s, %s, %s, %s, %s, 'open', %s)
                    ON CONFLICT (fingerprint) WHERE status = 'open' DO NOTHING
                    RETURNING id
                    """,
                    (
                        alert.fingerprint,
                        name,
                        service,
                        alert.labels.get("severity", "unknown"),
                        alert.annotations.get("summary", ""),
                        alert.annotations.get("description", ""),
                        alert.startsAt,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    log.info(
                        "duplicate firing alert %s (%s), incident already open",
                        name,
                        alert.fingerprint,
                    )
                    continue
                audit(
                    cur,
                    row["id"],
                    "alertmanager",
                    "incident_opened",
                    {
                        "alertname": name,
                        "service": service,
                        "description": alert.annotations.get("description", ""),
                    },
                )
                log.warning(
                    "INCIDENT OPENED #%s: %s on %s: %s",
                    row["id"],
                    name,
                    service,
                    alert.annotations.get("description", ""),
                )
                opened.append(row["id"])

            elif alert.status == "resolved":
                cur.execute(
                    """UPDATE incidents SET status = 'resolved', resolved_at = now()
                       WHERE fingerprint = %s AND status = 'open' RETURNING id""",
                    (alert.fingerprint,),
                )
                row = cur.fetchone()
                if row:
                    audit(
                        cur,
                        row["id"],
                        "alertmanager",
                        "incident_resolved",
                        {"alertname": name},
                    )
                    log.warning(
                        "INCIDENT RESOLVED #%s: %s on %s", row["id"], name, service
                    )
                    resolved.append(row["id"])

    # NEW: start investigations only after the incident rows are committed (the "with" block ended)
    for incident_id in opened:
        background.add_task(investigate, incident_id)
    for incident_id in resolved:
        background.add_task(notify_resolved, incident_id)
    return {"received": len(payload.alerts), "investigating": opened, "resolved": resolved}


@app.get("/incidents")
def list_incidents():
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM incidents ORDER BY id DESC LIMIT 50")
        return cur.fetchall()


@app.get("/incidents/{incident_id}/audit")
def incident_audit(incident_id: int):
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM audit_log WHERE incident_id = %s ORDER BY id", (incident_id,)
        )
        return cur.fetchall()


@app.get("/incidents/{incident_id}/investigation")  # NEW
def incident_investigation(incident_id: int):
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, status, started_at, finished_at, hypothesis, impact, recommendation
                       FROM investigations WHERE incident_id = %s ORDER BY id DESC LIMIT 1""",
            (incident_id,),
        )
        return cur.fetchone() or {"status": "none"}


@app.get("/incidents/{incident_id}/investigations")
def incident_investigations(incident_id: int):
    """Every investigation of an incident, oldest first (the evaluation scores the first one)."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, status, started_at, finished_at, hypothesis, impact, recommendation,
                      decision, execution_status
                 FROM investigations WHERE incident_id = %s ORDER BY id""",
            (incident_id,),
        )
        return cur.fetchall()


@app.post("/incidents/{incident_id}/investigate")
def reinvestigate(incident_id: int, background: BackgroundTasks):
    """Run a fresh investigation for an existing incident (e.g. after improving the agent)."""
    background.add_task(investigate, incident_id)
    return {"investigating": incident_id}
