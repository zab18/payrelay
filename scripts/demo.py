"""Fire a batch of payments at a running stack and watch them settle.

docker compose up -d --build
python scripts/demo.py            # needs: pip install httpx
"""

import collections
import time
import uuid

import httpx

API = "http://localhost:8000"


def main(n: int = 20) -> None:
    client = httpx.Client(base_url=API, timeout=10)
    ids = []
    for i in range(n):
        key = uuid.uuid4().hex
        body = {"msisdn": f"0171{i:07d}", "amount": f"{100 + i}.00"}
        resp = client.post("/v1/payments", json=body, headers={"Idempotency-Key": key})
        ids.append(resp.json()["id"])
        if i == 0:  # show that a retried request is not paid twice
            again = client.post("/v1/payments", json=body, headers={"Idempotency-Key": key})
            print(f"retry with same key -> HTTP {again.status_code}, same payment: {again.json()['id'] == ids[0]}")

    print(f"created {n} payments; waiting for provider callbacks...")
    for _ in range(60):
        statuses = [client.get(f"/v1/payments/{p}/status").json()["status"] for p in ids]
        counts = collections.Counter(statuses)
        print("  ", dict(counts))
        if counts["PENDING"] + counts["SUBMITTED"] == 0:
            break
        time.sleep(2)


if __name__ == "__main__":
    main()
