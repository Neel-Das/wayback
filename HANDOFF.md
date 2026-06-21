# Handoff / Context

Everything a new contributor (or a fresh Claude session) needs to pick up Deadhead
without the original chat. The repo is the source of truth — clone it and you have
the full context below.

Repo: https://github.com/Neel-Das/wayback

## What this is

A personal delivery-matching agent with cross-session memory. You enter your name +
home address + a current-location map pin; it recommends real Dublin (94568) runs,
learns from each Accept/Skip, and adapts — talking to you in the second person.
Memory is isolated per name in **HydraDB**. See [README.md](README.md) and
[plan.md](plan.md).

## Prerequisites (the non-obvious ones)

- **Python ≥ 3.10** — the `hydradb-sdk` package requires it. macOS system Python 3.9
  will NOT work. On this machine we used Homebrew `python@3.12`.
- **The SDK is `hydradb-sdk` (imported as `hydra_db`)** — NOT the unrelated `hydradb`
  package on PyPI (a 2021 local SQL DB). `requirements.txt` pins the right one.
- **Claude runs through OpenRouter**, not the Anthropic SDK (model
  `anthropic/claude-sonnet-4.6`). The OpenAI-compatible endpoint is called via httpx.
- **Dev-machine DNS shim** ([net_fix.py](net_fix.py)): on the original machine
  CPython's `getaddrinfo` couldn't resolve any host (a phone-hotspot IPv6 nameserver),
  so every SDK call died with `ConnectError: nodename nor servname provided`. `net_fix`
  pins `api.hydradb.com` + `openrouter.ai` to their system-resolved IPs. On a normal
  network it's a harmless shim; keep it imported before any SDK/LLM call.

## Secrets — you need your own (never commit these)

Create `.env` (gitignored) from [.env.example](.env.example):

```
HYDRA_DB_API_KEY=sk_live_...      # from dashboard.hydradb.com
OPENROUTER_API_KEY=sk-or-v1-...   # from openrouter.ai
```

⚠️ These keys are billable. If the owner shares theirs, you're spending their
credits; otherwise sign up for your own. The HydraDB tenant `deadhead` already
exists on the owner's account — with a different HydraDB key you'll create your own
tenant on first run (the code calls `tenants.create`, tolerating "already exists").

## Setup & run

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # paste your real keys
.venv/bin/python scratch_roundtrip.py        # proves HydraDB write→read works
.venv/bin/uvicorn app:app --reload --port 8000
# open http://localhost:8000 — enter name + home address, drop a current pin
.venv/bin/python seed.py    # optional: seed demo driver "Maria" with history
```

## How it works (mental model)

- [app.py](app.py) is the whole backend (FastAPI). `GET /recommend` recalls your
  history from HydraDB, computes each run's detour + distance-from-home from your
  home/current coords (haversine over real Dublin coords), asks Claude for one pick +
  a second-person "why". `POST /decision` writes the Accept/Skip back.
- **Memory model:** `sub_tenant_id = slugify(name)` → one isolated memory per person.
  Writes use `infer=True` so HydraDB extracts the preference pattern. Same name later
  = same memory.
- **Session loop:** accepted/skipped runs are excluded so they don't repeat this
  session (frontend `state.decided`); permanent preferences still re-rank a fresh
  session. `done:true` when the pool is exhausted.
- [index.html](index.html) is the UI (Leaflet map + OpenStreetMap/Nominatim, no key).
- Every HydraDB read/write is appended to `trace.log` (gitignored).
- **HydraDB ingestion lag:** recall right after a write can return fewer items than
  written; everything lands within ~20–30s. Seed ahead of a demo.

## Git workflow

- Branch off, don't commit straight to the default branch.
- Commit message convention ends with:
  `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`
- Push your branch and open a PR.
