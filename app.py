"""
Deadhead — backend core (Block 2).

One FastAPI file that will also serve the tiny UI later. Two endpoints:
  GET  /recommend?driver=maria  -> recall history from HydraDB, ask Claude, return one job + why
  POST /decision                -> write an accept/skip decision back to HydraDB

Run: .venv/bin/uvicorn app:app --reload --port 8000
"""

import os
from pathlib import Path

# --- env loading (HYDRA_DB_API_KEY, ANTHROPIC_API_KEY from .env) ---
def _load_env() -> None:
    env = Path(__file__).parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()

# --- drivers ---
DRIVERS = {
    "maria": {"name": "Maria", "home": "Fremont", "current": "SoMa"},
    "alex": {"name": "Alex", "home": "Fremont", "current": "SoMa"},
}

# --- ~7 hardcoded delivery jobs (pre-baked numbers; no real GPS/routing) ---
# Mixed so some are obviously Maria's lane (short detour, near home, daytime)
# and some are obviously not (heavy and/or late and/or far).
JOBS = [
    {"id": "bakery",    "pickup": "Rise & Crumb Bakery", "detour_min": 6,  "payout": 14, "weight_lbs": 8,  "dropoff_mi": 1.2, "hour": 14},
    {"id": "florist",   "pickup": "Petal Pushers",        "detour_min": 8,  "payout": 12, "weight_lbs": 5,  "dropoff_mi": 2.0, "hour": 11},
    {"id": "courier",   "pickup": "Civic Docs Courier",   "detour_min": 5,  "payout": 9,  "weight_lbs": 2,  "dropoff_mi": 1.8, "hour": 13},
    {"id": "grocery",   "pickup": "GreenCart Grocery",    "detour_min": 20, "payout": 28, "weight_lbs": 41, "dropoff_mi": 5.0, "hour": 19},
    {"id": "furniture", "pickup": "Loft & Oak Furniture", "detour_min": 35, "payout": 40, "weight_lbs": 62, "dropoff_mi": 9.0, "hour": 16},
    {"id": "electronics","pickup": "VoltHub Electronics", "detour_min": 12, "payout": 22, "weight_lbs": 18, "dropoff_mi": 6.0, "hour": 23},
    {"id": "appliance", "pickup": "HomeCore Appliances",  "detour_min": 28, "payout": 45, "weight_lbs": 55, "dropoff_mi": 11.0,"hour": 21},
]
JOBS_BY_ID = {j["id"]: j for j in JOBS}

# --- FastAPI app ---
try:
    from fastapi import FastAPI
except ImportError:  # allow importing this module for non-web tests
    FastAPI = None

app = FastAPI(title="Deadhead") if FastAPI else None


if app:
    @app.get("/health")
    def health():
        return {"ok": True, "drivers": list(DRIVERS), "jobs": len(JOBS)}
