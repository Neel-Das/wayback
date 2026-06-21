# Deadhead

A delivery-matching agent for drivers heading home empty. The twist: it
*remembers* each driver across sessions and adapts its recommendation to their
history. Memory lives in **HydraDB**.

> Demo-only proof of concept for an 8-hour memory hackathon (Open Memory Track).
> See [plan.md](plan.md) for the full build plan and demo script.

## Status

- [x] **Block 1 — Setup**: HydraDB SDK + key wired, `deadhead` tenant live,
      infra confirmed ready, one write→read round-trip proven
      ([`scratch_roundtrip.py`](scratch_roundtrip.py)).
- [ ] Block 2 — Backend core (two endpoints + Claude call)
- [ ] Block 3 — Seed Maria's history
- [ ] Block 4 — UI
- [ ] Block 5 — Live adaptation moment
- [ ] Block 6 — Trace logging
- [ ] Block 7 — Polish + rehearse

## Setup

Requires **Python ≥ 3.10** (the `hydradb-sdk` package needs it; system Python 3.9
will not work).

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # then paste your real HYDRA_DB_API_KEY
.venv/bin/python scratch_roundtrip.py
```

A successful run ends with: `=== ROUND-TRIP COMPLETE: wrote 1 memory, recalled it back ✓ ===`

## HydraDB integration (the real API)

`plan.md` describes the memory layer with placeholder method names. The actual
`hydra_db` SDK maps as follows:

| Concept | Real SDK call |
|---|---|
| Memory layer | `from hydra_db import HydraDB` (base URL `https://api.hydradb.com`) |
| Create tenant | `client.tenants.create(tenant_id="deadhead")` |
| Confirm infra ready | `client.tenants.status(...).data.infra.ready_for_ingestion` |
| Per-driver isolation | `sub_tenant_id="maria"` / `"alex"` on ingest + query |
| Write a decision | `client.context.ingest(tenant_id=..., sub_tenant_id=..., type="memory", memories='[{"text": "..."}]')` |
| Recall history | `client.query(tenant_id=..., sub_tenant_id=..., type="memory", query="...")` |

- A memory item is `{"text": "..."}` (a JSON list of these in `memories`).
- Writes return immediately as `status="queued"`; recall picks them up within
  seconds.

## Local environment note: DNS workaround

On the dev machine, CPython's `getaddrinfo` fails to resolve any host (the
`resolv.conf` advertises an IPv6 link-local nameserver from a phone hotspot that
CPython can't use), even though `curl`/`pip` work. Every SDK call would otherwise
die with `httpx.ConnectError: [Errno 8] nodename nor servname provided`.

[`net_fix.py`](net_fix.py) resolves `api.hydradb.com` via the system resolver
(`curl`) once and pins that hostname→IP at the socket layer. TLS SNI and the HTTP
Host header keep the real hostname, so certificate validation is unaffected. The
API sits behind a rotating load balancer, so the IP is resolved dynamically at
startup rather than hardcoded. Import it before constructing the client:

```python
import net_fix; net_fix.install()
```

This is a dev-machine quirk, not part of the product — on a normal network it is
a harmless no-op-ish shim.
