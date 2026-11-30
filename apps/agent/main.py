import logging
from datetime import datetime, timezone

from fastapi import FastAPI
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent")

app = FastAPI(title="incident-agent")


# --- What Alertmanager sends (only the fields we use; extra fields are ignored) ---
class Alert(BaseModel):
    status: str  # "firing" or "resolved"
    labels: dict[str, str]  # alertname, service, severity, ...
    annotations: dict[str, str] = {}  # summary, description
    startsAt: datetime
    fingerprint: str  # Alertmanager's unique ID for this alert


class AlertmanagerWebhook(BaseModel):
    status: str
    receiver: str
    alerts: list[Alert]


# --- Temporary in-memory store (replaced by Postgres in Step 5) ---
INCIDENTS: dict[str, dict] = {}


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/alerts")
def receive_alerts(payload: AlertmanagerWebhook):
    for alert in payload.alerts:
        fp = alert.fingerprint
        name = alert.labels.get("alertname", "unknown")
        existing = INCIDENTS.get(fp)

        if alert.status == "firing":
            if existing and existing["status"] == "open":
                log.info(
                    "duplicate firing alert %s (%s), incident already open", name, fp
                )
                continue
            INCIDENTS[fp] = {
                "fingerprint": fp,
                "alertname": name,
                "service": alert.labels.get("service", "unknown"),
                "severity": alert.labels.get("severity", "unknown"),
                "summary": alert.annotations.get("summary", ""),
                "description": alert.annotations.get("description", ""),
                "started_at": alert.startsAt.isoformat(),
                "status": "open",
                "resolved_at": None,
            }
            log.warning(
                "INCIDENT OPENED: %s on %s: %s",
                name,
                INCIDENTS[fp]["service"],
                INCIDENTS[fp]["description"],
            )

        elif alert.status == "resolved" and existing and existing["status"] == "open":
            existing["status"] = "resolved"
            existing["resolved_at"] = datetime.now(timezone.utc).isoformat()
            log.warning("INCIDENT RESOLVED: %s on %s", name, existing["service"])

    return {"received": len(payload.alerts)}


@app.get("/incidents")
def list_incidents():
    return list(INCIDENTS.values())
