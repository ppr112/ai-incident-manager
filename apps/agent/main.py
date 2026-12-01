import json
import logging
import os
from datetime import datetime

import psycopg
from fastapi import FastAPI
from psycopg.rows import dict_row
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://postgres@localhost:5432/incidents"
)

app = FastAPI(title="incident-agent")


# --- What Alertmanager sends (only the fields we use; extra fields are ignored) ---
class Alert(BaseModel):
    status: str  # "firing" or "resolved"
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    startsAt: datetime
    fingerprint: str


class AlertmanagerWebhook(BaseModel):
    status: str
    receiver: str
    alerts: list[Alert]


def connect():
    # One connection per request: simple and fine at our volume
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def audit(cur, incident_id, actor, action, details):
    cur.execute(
        "INSERT INTO audit_log (incident_id, actor, action, details) VALUES (%s, %s, %s, %s)",
        (incident_id, actor, action, json.dumps(details)),
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/alerts")
def receive_alerts(payload: AlertmanagerWebhook):
    # "with connect()" = one transaction: everything below is saved together, or not at all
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

            elif alert.status == "resolved":
                cur.execute(
                    """
                    UPDATE incidents SET status = 'resolved', resolved_at = now()
                    WHERE fingerprint = %s AND status = 'open'
                    RETURNING id
                    """,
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

    return {"received": len(payload.alerts)}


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
