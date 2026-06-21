"""
Block 3 — seed Maria's history into HydraDB and verify recall returns it.

Maria's pattern (per plan.md): rejects heavy + late, accepts short-detour +
near-home + daytime. Recall quality depends entirely on this seed.

Run: .venv/bin/python seed.py
Re-running is safe: it resets Maria's memory first, so the seed stays exactly 5.
"""

import json

import app  # reuse the backend's HydraDB client, tenant, and trace logger

DRIVER = "maria"

# 5 canonical past decisions. Plain-English sentences; HydraDB infers the pattern.
SEED = [
    "Maria skipped a delivery job: 38 lbs, hour 15, 10 min detour, 4 mi from home, $30 payout. Too heavy.",
    "Maria skipped a delivery job: 12 lbs, hour 23, 7 min detour, 3 mi from home, $20 payout. Too late at night.",
    "Maria skipped a delivery job: 25 lbs, hour 22, 8 min detour, 5 mi from home, $24 payout. Too heavy and too late.",
    "Maria accepted a delivery job from a bakery: 7 lbs, hour 13, 5 min detour, 1.1 mi from home, $13 payout. Short detour, near home, daytime.",
    "Maria accepted a delivery job from a florist: 4 lbs, hour 11, 6 min detour, 1.5 mi from home, $12 payout. Light, near home, daytime.",
]


def reset(driver: str) -> int:
    """Delete all of a driver's existing memories so the seed is reproducible."""
    listed = app.hydra().context.list(
        tenant_id=app.TENANT, sub_tenant_id=driver, type="memory", page=1, page_size=100
    )
    ids = [m["memory_id"] for m in (listed.data.user_memories or [])]
    if ids:
        app.hydra().context.delete(
            tenant_id=app.TENANT, sub_tenant_id=driver, type="memory", ids=ids
        )
        app._trace("DELETE", driver, f"reset removed {len(ids)} memories: {ids}")
    return len(ids)


def seed(driver: str) -> list[str]:
    """Write the canonical history in one batch, with pattern inference on."""
    items = [{"text": t, "infer": True} for t in SEED]
    resp = app.hydra().context.ingest(
        tenant_id=app.TENANT, sub_tenant_id=driver, type="memory",
        memories=json.dumps(items),
    )
    ids = [r.id for r in resp.data.results]
    app._trace("SEED", driver, f"wrote {resp.data.success_count} memories ids={ids}",
               resp.meta.request_id)
    return ids


def verify(driver: str) -> bool:
    """Recall must return memories covering both reject (heavy/late) and accept (near/daytime)."""
    hits = app.recall_history(driver)
    print(f"\nRecall for {driver}: {len(hits)} hit(s)")
    for h in hits:
        print(f"  [{h['score']:.3f}] {h['text']}")
    blob = " ".join(h["text"].lower() for h in hits)
    has_reject = ("skipped" in blob) and ("heavy" in blob or "late" in blob)
    has_accept = ("accepted" in blob) and ("near home" in blob or "daytime" in blob)
    ok = len(hits) >= 4 and has_reject and has_accept
    print(f"pattern present -> rejects:{has_reject}  accepts:{has_accept}  -> {'OK' if ok else 'WEAK'}")
    return ok


def restore_demo_state() -> bool:
    """Return the whole demo to its clean baseline: Maria = 5 seed, Alex = empty.

    Run this before every rehearsal/recording so stray clicks don't leak in.
    """
    import time

    print(f"reset maria: removed {reset('maria')} existing memories")
    print(f"seeded {len(seed('maria'))} memories for maria")
    print(f"reset alex: removed {reset('alex')} existing memories (kept empty)")
    time.sleep(10)  # let ingestion settle before recall
    ok = verify("maria")
    alex_hits = len(app.recall_history("alex"))
    print(f"alex recall hits: {alex_hits} (want 0)")
    return ok and alex_hits == 0


if __name__ == "__main__":
    ok = restore_demo_state()
    print("\n=== DEMO STATE RESTORED ===" if ok else "\n=== STATE NOT CLEAN — check output above ===")
