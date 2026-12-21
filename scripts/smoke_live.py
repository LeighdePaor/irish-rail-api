"""Polite live smoke check against a locally running Irish Rail API server.

Makes a small, bounded sequence of 7 requests (with cache-hit verification) against
http://127.0.0.1:8765 (or BASE_URL env var) and prints a concise JSON summary.
"""

from __future__ import annotations

import json
import os
import sys
import httpx

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8765").rstrip("/")


def main() -> int:
    with httpx.Client(base_url=BASE_URL, timeout=20.0) as client:
        results = []

        def check(label: str, path: str):
            resp = client.get(path)
            data = resp.json()
            results.append((label, path, resp.status_code, data))
            assert resp.status_code == 200, f"{label} failed: {resp.status_code} {resp.text}"
            return data

        health = check("1. Health", "/health")
        stations = check("2. Stations search (Heuston)", "/stations?q=Heuston")
        dep1 = check("3. CNLLY departures (miss)", "/stations/CNLLY/departures?mins=90")
        dep2 = check("4. CNLLY departures (cache hit)", "/stations/CNLLY/departures?mins=90")
        assert dep2["meta"]["cache"] == "hit", f"Expected cache hit, got {dep2['meta']['cache']}"

        trains = check("5. Current trains", "/trains")
        train_id = None
        for t in trains["data"]:
            if t["status"] == "R":
                train_id = t["train_code"]
                break
        if train_id is None and trains["data"]:
            train_id = trains["data"][0]["train_code"]

        movements = None
        if train_id:
            movements = check(f"6. Train movements ({train_id})", f"/trains/{train_id}")

        next_tr = check("7. Next train from CNLLY", "/next-train?from=CNLLY&limit=3")
        health_after = check("8. Health (after smoke)", "/health")

        summary = {
            "base_url": BASE_URL,
            "health_initial": {"status": health["status"], "version": health["version"]},
            "heuston_search": {
                "count": stations["meta"]["count"],
                "matches": [{"code": s["code"], "name": s["name"]} for s in stations["data"]],
            },
            "cnlly_departures_first": {
                "cache": dep1["meta"]["cache"],
                "count": dep1["meta"]["count"],
                "fetched_at_dublin": dep1["meta"]["fetched_at_dublin"],
                "sample": dep1["data"][:2],
            },
            "cnlly_departures_second": {
                "cache": dep2["meta"]["cache"],
                "count": dep2["meta"]["count"],
            },
            "current_trains": {
                "count": trains["meta"]["count"],
                "sample": trains["data"][:2],
            },
            "train_movements": (
                {
                    "train_code": movements["train_code"],
                    "origin": movements["origin"],
                    "destination": movements["destination"],
                    "stop_count": movements["meta"]["count"],
                    "first_stop": movements["data"][0],
                    "last_stop": movements["data"][-1],
                }
                if movements
                else None
            ),
            "next_train_cnlly": {
                "origin_station": next_tr["origin_station"]["name"],
                "cache": next_tr["meta"]["cache"],
                "next_train": next_tr["next_train"],
            },
            "health_after": {
                "status": health_after["status"],
                "cache": health_after["cache"],
                "upstream": health_after["upstream"],
            },
        }
        print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
