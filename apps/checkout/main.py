from opentelemetry import trace
import os
import uuid

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="checkout")

# Where the other services live (env vars, so Kubernetes can change them)
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8002")
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://localhost:8001")
TIMEOUT = float(os.getenv("DOWNSTREAM_TIMEOUT", "3"))  # seconds


class CheckoutRequest(BaseModel):
    sku: str
    amount: float


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/checkout")
def checkout(req: CheckoutRequest):
    order_id = f"o-{uuid.uuid4().hex[:8]}"
    span = trace.get_current_span()
    span.set_attribute("app.order_id", order_id)
    span.set_attribute("app.sku", req.sku)
    span.set_attribute("app.amount", req.amount)

    with httpx.Client(timeout=TIMEOUT) as client:
        # 1. Ask inventory: is it in stock?
        try:
            stock = client.get(f"{INVENTORY_URL}/stock/{req.sku}")
        except httpx.HTTPError as e:
            raise HTTPException(status_code=500, detail=f"inventory call failed: {e}")
        if stock.status_code == 404:
            raise HTTPException(status_code=404, detail="unknown sku")
        if stock.status_code != 200:
            raise HTTPException(
                status_code=500, detail=f"inventory returned {stock.status_code}"
            )
        if stock.json()["available"] <= 0:
            raise HTTPException(status_code=409, detail="out of stock")

        # 2. Ask payment to charge the customer
        try:
            payment = client.post(
                f"{PAYMENT_URL}/charge",
                json={"order_id": order_id, "amount": req.amount},
            )
        except httpx.HTTPError as e:
            raise HTTPException(status_code=500, detail=f"payment call failed: {e}")
        if payment.status_code != 200:
            raise HTTPException(
                status_code=500,
                detail=f"payment returned {payment.status_code}: {payment.text}",
            )

    return {
        "order_id": order_id,
        "status": "confirmed",
        "transaction_id": payment.json()["transaction_id"],
    }
