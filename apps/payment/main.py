import os
import random
import socket
import time
import logging

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="payment")

# Configuration comes from environment variables (later: a Kubernetes ConfigMap)
DB_HOST = os.getenv("DB_HOST")  # not set = simulated mode
DB_PORT = int(os.getenv("DB_PORT", "5432"))
tracer = trace.get_tracer("payment")
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
log = logging.getLogger("payment")


class ChargeRequest(BaseModel):
    order_id: str
    amount: float


def check_db():
    if not DB_HOST:
        return
    with tracer.start_as_current_span(
        "db.connect", record_exception=False, set_status_on_exception=False
    ) as span:
        span.set_attribute("server.address", DB_HOST)
        span.set_attribute("server.port", DB_PORT)
        try:
            with socket.create_connection((DB_HOST, DB_PORT), timeout=2):
                pass
        except OSError as e:
            log.error("database unreachable at %s:%s: %s", DB_HOST, DB_PORT, e)
            span.record_exception(e)  # attaches the real error + stack trace
            span.set_status(Status(StatusCode.ERROR, str(e)))
            raise HTTPException(
                status_code=503,
                detail=f"database unreachable at {DB_HOST}:{DB_PORT}: {e}",
            )


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/charge")
def charge(req: ChargeRequest):
    check_db()
    time.sleep(random.uniform(0.05, 0.15))  # payment is slower than inventory
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="amount must be positive")
    return {
        "order_id": req.order_id,
        "status": "charged",
        "amount": req.amount,
        "transaction_id": f"txn-{random.randint(100000, 999999)}",
    }
