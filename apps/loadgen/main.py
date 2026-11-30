import os
import random
import time
from collections import Counter

import httpx

TARGET_URL = os.getenv("TARGET_URL", "http://localhost:8080/checkout")
RPS = float(os.getenv("RPS", "5"))  # requests per second
REPORT_EVERY = 10  # seconds between summaries

# Weighted mix: picking at random from this list gives 70/20/10/10 shares
SKUS = ["sku-1"] * 7 + ["sku-2"] * 2 + ["sku-3"] + ["sku-999"]


def main():
    interval = 1.0 / RPS
    counts = Counter()
    last_report = time.monotonic()
    print(f"loadgen: {RPS} req/s -> {TARGET_URL}", flush=True)

    with httpx.Client(timeout=5) as client:
        while True:
            started = time.monotonic()
            sku = random.choice(SKUS)
            try:
                resp = client.post(
                    TARGET_URL,
                    json={"sku": sku, "amount": round(random.uniform(5, 200), 2)},
                )
                counts[resp.status_code] += 1
            except httpx.HTTPError:
                counts["conn_error"] += 1

            # Print one summary line every 10 s instead of one line per request
            if started - last_report >= REPORT_EVERY:
                print("loadgen:", dict(counts), flush=True)
                counts.clear()
                last_report = started

            # Sleep whatever is left of this request's time slot
            time.sleep(max(0.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
