"""
Deadhead — backend core (Block 2).

One FastAPI file that will also serve the tiny UI later. Two endpoints:
  GET  /recommend?driver=maria  -> recall history from HydraDB, ask Claude, return one job + why
  POST /decision                -> write an accept/skip decision back to HydraDB

Run: .venv/bin/uvicorn app:app --reload --port 8000
"""

import json
import os
from datetime import datetime, timezone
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

# --- HydraDB memory layer (the only persistence) ---
TENANT = "deadhead"
TRACE_FILE = Path(__file__).parent / "trace.log"

_hydra = None


def _trace(op: str, driver: str, detail: str, request_id: str | None = None) -> None:
    """Append every HydraDB read/write to trace.log (Block 6 deliverable)."""
    ts = datetime.now(timezone.utc).isoformat()
    line = f"{ts}\t{op}\tdriver={driver}\t{detail}"
    if request_id:
        line += f"\trequest_id={request_id}"
    with TRACE_FILE.open("a") as f:
        f.write(line + "\n")
    print("TRACE", line)


def hydra():
    """Lazy singleton HydraDB client (applies the dev DNS shim first)."""
    global _hydra
    if _hydra is None:
        import net_fix
        net_fix.install()
        from hydra_db import HydraDB
        token = os.environ.get("HYDRA_DB_API_KEY")
        if not token:
            raise RuntimeError("HYDRA_DB_API_KEY not set (expected in .env)")
        _hydra = HydraDB(token=token)
    return _hydra


def recall_history(driver_id: str, query: str | None = None, max_results: int = 8) -> list[dict]:
    """Read this driver's past decisions back from HydraDB (autonomous recall)."""
    q = query or (
        "What kinds of delivery jobs does this driver accept or reject, "
        "by detour, weight, payout, and time of day?"
    )
    resp = hydra().query(
        tenant_id=TENANT,
        sub_tenant_id=driver_id,
        type="memory",
        query=q,
        max_results=max_results,
    )
    chunks = resp.data.chunks or []
    _trace("RECALL", driver_id, f"q={q!r} hits={len(chunks)}", resp.meta.request_id)
    return [{"text": c.chunk_content, "score": c.relevancy_score} for c in chunks]


def write_decision(driver_id: str, job: dict, action: str) -> dict:
    """Write one accept/skip decision back to HydraDB as a plain-English memory."""
    name = DRIVERS.get(driver_id, {}).get("name", driver_id)
    verb = "accepted" if action == "accept" else "skipped"
    text = (
        f"{name} {verb} a delivery job from {job['pickup']}: "
        f"{job['weight_lbs']} lbs, hour {job['hour']}, {job['detour_min']} min detour, "
        f"{job['dropoff_mi']} mi from home, ${job['payout']} payout."
    )
    resp = hydra().context.ingest(
        tenant_id=TENANT,
        sub_tenant_id=driver_id,
        type="memory",
        # infer=True -> HydraDB extracts the preference pattern from the sentence.
        memories=json.dumps([{"text": text, "infer": True}]),
    )
    mem_id = resp.data.results[0].id if resp.data.results else None
    _trace("WRITE", driver_id, f"action={action} job={job['id']} mem_id={mem_id} text={text!r}",
           resp.meta.request_id)
    return {"memory_id": mem_id, "text": text}


# --- Claude reasoning brain (via OpenRouter, OpenAI-compatible) ---
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
CLAUDE_MODEL = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-sonnet-4.6")

_SYSTEM = (
    "You are a dispatch assistant for a gig delivery driver heading home empty. "
    "From the open jobs, pick the SINGLE best one for THIS driver, using their "
    "recalled history to infer preferences (detour, weight, payout, time of day, "
    "distance from home). If there is no history, say so and pick a sensible, "
    "balanced default. Reply with STRICT JSON only, no prose, no markdown: "
    '{"job_id": "<one of the given ids>", "reason": "<one sentence that cites the '
    'driver\'s pattern when history exists>"}'
)


def _fallback_job() -> dict:
    """Used only if Claude output can't be parsed: closest/shortest-detour job."""
    return min(JOBS, key=lambda j: (j["detour_min"], j["weight_lbs"]))


def _ask_claude(driver_id: str, history: list[dict]) -> dict:
    """Send recalled history + open jobs to Claude (via OpenRouter); return {job_id, reason}."""
    import httpx
    import net_fix
    net_fix.install()  # pin openrouter.ai for the dev-machine resolver

    name = DRIVERS.get(driver_id, {}).get("name", driver_id)
    hist_lines = [f"- {m['text']}" for m in history] or ["(no history yet)"]
    job_lines = [
        f"- id={j['id']}: {j['pickup']}, {j['detour_min']} min detour, "
        f"{j['weight_lbs']} lbs, ${j['payout']}, {j['dropoff_mi']} mi from home, hour {j['hour']}"
        for j in JOBS
    ]
    user = (
        f"Driver: {name} (home {DRIVERS.get(driver_id, {}).get('home', '?')}).\n\n"
        f"Recalled history:\n" + "\n".join(hist_lines) + "\n\n"
        f"Open jobs:\n" + "\n".join(job_lines) + "\n\n"
        "Pick the best job for this driver. Strict JSON only."
    )
    resp = httpx.post(
        OPENROUTER_URL,
        headers={
            "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
            "X-OpenRouter-Title": "Deadhead",
        },
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": user},
            ],
        },
        timeout=60,
    )
    resp.raise_for_status()
    raw = resp.json()["choices"][0]["message"]["content"].strip()
    # tolerate accidental code fences
    if raw.startswith("```"):
        raw = raw.strip("`").split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        out = json.loads(raw)
        job_id = out["job_id"]
        if job_id not in JOBS_BY_ID:
            raise ValueError(f"unknown job_id {job_id!r}")
        return {"job_id": job_id, "reason": out.get("reason", ""), "parsed": True}
    except Exception as e:
        fb = _fallback_job()
        return {"job_id": fb["id"], "reason": f"(fallback: {e})", "parsed": False}


def recommend(driver_id: str) -> dict:
    """Full agent loop step: recall -> reason -> one job + why."""
    history = recall_history(driver_id)
    pick = _ask_claude(driver_id, history)
    return {
        "driver": driver_id,
        "job": JOBS_BY_ID[pick["job_id"]],
        "reason": pick["reason"],
        "parsed": pick["parsed"],
        "history": history,
    }


# --- FastAPI app ---
try:
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import HTMLResponse
    from pydantic import BaseModel
except ImportError:  # allow importing this module for non-web tests
    FastAPI = None

app = FastAPI(title="Deadhead") if FastAPI else None
INDEX_HTML = Path(__file__).parent / "index.html"


if app:
    class Decision(BaseModel):
        driver: str
        job_id: str
        action: str  # "accept" | "skip"

    @app.get("/", response_class=HTMLResponse)
    def index():
        return INDEX_HTML.read_text()

    @app.get("/health")
    def health():
        return {"ok": True, "drivers": list(DRIVERS), "jobs": len(JOBS)}

    @app.get("/recommend")
    def get_recommend(driver: str = "maria"):
        if driver not in DRIVERS:
            raise HTTPException(404, f"unknown driver {driver!r}")
        return recommend(driver)

    @app.post("/decision")
    def post_decision(d: Decision):
        if d.driver not in DRIVERS:
            raise HTTPException(404, f"unknown driver {d.driver!r}")
        if d.job_id not in JOBS_BY_ID:
            raise HTTPException(404, f"unknown job {d.job_id!r}")
        if d.action not in ("accept", "skip"):
            raise HTTPException(400, "action must be 'accept' or 'skip'")
        written = write_decision(d.driver, JOBS_BY_ID[d.job_id], d.action)
        return {"ok": True, "written": written}
