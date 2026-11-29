import random
import time

from fastapi import FastAPI, HTTPException

app = FastAPI(title="inventory")

# Fake in-memory "database" of stock levels
STOCK = {"sku-1": 25, "sku-2": 3, "sku-3": 0}


@app.get("/healthz")
def healthz():
    # Kubernetes will call this to check the service is alive
    return {"status": "ok"}


@app.get("/stock/{sku}")
def get_stock(sku: str):
    # Pretend to do real work (10–50 ms), so latency graphs aren't flat
    time.sleep(random.uniform(0.01, 0.05))
    if sku not in STOCK:
        raise HTTPException(status_code=404, detail="unknown sku")
    return {"sku": sku, "available": STOCK[sku]}
