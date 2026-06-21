"""
Deadhead — a delivery-matching agent with personal, cross-session memory.

You tell it your name; it learns which runs you grab vs skip and adapts. Each
person's memory is isolated by name in HydraDB, so the next person to use the app
builds their own. Routes are real pickups around Dublin, CA (94568).

One FastAPI file that also serves the UI. Endpoints:
  GET  /recommend?user=<name>  -> recall YOUR history, ask Claude, return one run + why (in 2nd person)
  POST /decision               -> write your accept/skip back to HydraDB under your name

Run: .venv/bin/uvicorn app:app --reload --port 8000
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

# --- env loading (HYDRA_DB_API_KEY, OPENROUTER_API_KEY from .env) ---
def _load_env() -> None:
    env = Path(__file__).parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()

# Driver's home base. No real GPS/routing — detours and distances are pre-baked.
HOME_AREA = "Dublin, CA 94568"


def slugify(name: str) -> str:
    """Turn a display name into a stable HydraDB sub-tenant id (one per person)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "guest"


# --- ~7 delivery runs with REAL Dublin (94568) pickups; pre-baked numbers ---
# Mixed so some are an easy "near home, light, daytime" lane and some are clearly
# not (heavy and/or late and/or far). dropoff_mi is distance from your home.
JOBS = [
    {"id": "wholefoods", "pickup": "Whole Foods Market, Persimmon Place", "dropoff": "Dublin Ranch",      "detour_min": 5,  "payout": 13, "weight_lbs": 8,  "dropoff_mi": 1.4, "hour": 13},
    {"id": "crumbl",     "pickup": "Crumbl Cookies, Fallon Gateway",      "dropoff": "Jordan Ranch",      "detour_min": 6,  "payout": 11, "weight_lbs": 4,  "dropoff_mi": 1.1, "hour": 12},
    {"id": "nordstrom",  "pickup": "Nordstrom Rack, Persimmon Place",     "dropoff": "Downtown Dublin",   "detour_min": 7,  "payout": 14, "weight_lbs": 9,  "dropoff_mi": 2.0, "hour": 14},
    {"id": "bestbuy",    "pickup": "Best Buy, Hacienda Crossings",        "dropoff": "Pleasanton",        "detour_min": 14, "payout": 24, "weight_lbs": 22, "dropoff_mi": 5.2, "hour": 18},
    {"id": "target",     "pickup": "Target, Fallon Gateway",             "dropoff": "San Ramon",         "detour_min": 18, "payout": 30, "weight_lbs": 35, "dropoff_mi": 6.5, "hour": 19},
    {"id": "dicks",      "pickup": "Dick's Sporting Goods, Fallon Gateway","dropoff": "Livermore",        "detour_min": 26, "payout": 42, "weight_lbs": 52, "dropoff_mi": 9.0, "hour": 20},
    {"id": "ulferts",    "pickup": "Ulferts Center (furniture), Dublin",  "dropoff": "Schaefer Ranch",    "detour_min": 32, "payout": 46, "weight_lbs": 58, "dropoff_mi": 11.0,"hour": 21},
]
JOBS_BY_ID = {j["id"]: j for j in JOBS}

# --- HydraDB memory layer (the only persistence) ---
TENANT = "deadhead"
TRACE_FILE = Path(__file__).parent / "trace.log"

_hydra = None


def _trace(op: str, user: str, detail: str, request_id: str | None = None) -> None:
    """Append every HydraDB read/write to trace.log (Block 6 deliverable)."""
    ts = datetime.now(timezone.utc).isoformat()
    line = f"{ts}\t{op}\tuser={user}\t{detail}"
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


def recall_history(user_slug: str, query: str | None = None, max_results: int = 8) -> list[dict]:
    """Read this person's past runs back from HydraDB (autonomous recall)."""
    q = query or (
        "What kinds of delivery runs do I accept or reject, "
        "by detour, weight, payout, distance, and time of day?"
    )
    resp = hydra().query(
        tenant_id=TENANT,
        sub_tenant_id=user_slug,
        type="memory",
        query=q,
        max_results=max_results,
    )
    chunks = resp.data.chunks or []
    _trace("RECALL", user_slug, f"q={q!r} hits={len(chunks)}", resp.meta.request_id)
    return [{"text": c.chunk_content, "score": c.relevancy_score} for c in chunks]


def write_decision(user_slug: str, name: str, job: dict, action: str) -> dict:
    """Write one accept/skip run back to HydraDB as a first-person memory."""
    verb = "accepted" if action == "accept" else "skipped"
    text = (
        f"I ({name}) {verb} a delivery run picking up from {job['pickup']} "
        f"dropping in {job['dropoff']}: {job['weight_lbs']} lbs, hour {job['hour']}, "
        f"{job['detour_min']} min detour, {job['dropoff_mi']} mi from home, ${job['payout']} payout."
    )
    resp = hydra().context.ingest(
        tenant_id=TENANT,
        sub_tenant_id=user_slug,
        type="memory",
        # infer=True -> HydraDB extracts the preference pattern from the sentence.
        memories=json.dumps([{"text": text, "infer": True}]),
    )
    mem_id = resp.data.results[0].id if resp.data.results else None
    _trace("WRITE", user_slug, f"action={action} job={job['id']} mem_id={mem_id} text={text!r}",
           resp.meta.request_id)
    return {"memory_id": mem_id, "text": text}


# --- Claude reasoning brain (via OpenRouter, OpenAI-compatible) ---
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
CLAUDE_MODEL = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-sonnet-4.6")

_SYSTEM = (
    "You are the driver's OWN personal dispatch assistant. You speak directly TO "
    "the driver as 'you' — never in the third person, never analyzing them from "
    "outside. From the open runs, pick the SINGLE best one for this driver and "
    "explain why in one warm, second-person sentence. Use their recalled history "
    "to infer what they like (detour, weight, payout, time of day, distance from "
    "home) and cite it ('you usually grab...'). If they have NO history yet, treat "
    "them as new: pick a sensible easy starter and say it's their first run so "
    "you'll learn from what they pick. Reply with STRICT JSON only, no prose, no "
    'markdown: {"job_id": "<one of the given ids>", "reason": "<one second-person '
    'sentence>"}'
)


def _fallback_job() -> dict:
    """Used only if Claude output can't be parsed: closest/shortest-detour run."""
    return min(JOBS, key=lambda j: (j["detour_min"], j["weight_lbs"]))


def _ask_claude(name: str, history: list[dict]) -> dict:
    """Send recalled history + open runs to Claude (via OpenRouter); return {job_id, reason}."""
    import httpx
    import net_fix
    net_fix.install()  # pin openrouter.ai for the dev-machine resolver

    hist_lines = [f"- {m['text']}" for m in history] or ["(no history yet — this is their first run)"]
    job_lines = [
        f"- id={j['id']}: pick up {j['pickup']}, drop in {j['dropoff']}, "
        f"{j['detour_min']} min detour, {j['weight_lbs']} lbs, ${j['payout']}, "
        f"{j['dropoff_mi']} mi from home, hour {j['hour']}"
        for j in JOBS
    ]
    user = (
        f"The driver's name is {name}. Home base: {HOME_AREA}.\n\n"
        f"What you remember about this driver:\n" + "\n".join(hist_lines) + "\n\n"
        f"Open runs right now:\n" + "\n".join(job_lines) + "\n\n"
        f"Pick the best run for {name} and tell them why, speaking to them as 'you'. "
        "Strict JSON only."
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


def recommend(name: str) -> dict:
    """Full agent loop step for a named person: recall -> reason -> one run + why."""
    slug = slugify(name)
    history = recall_history(slug)
    pick = _ask_claude(name, history)
    return {
        "user": slug,
        "name": name,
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
        name: str
        job_id: str
        action: str  # "accept" | "skip"

    @app.get("/", response_class=HTMLResponse)
    def index():
        return INDEX_HTML.read_text()

    @app.get("/health")
    def health():
        return {"ok": True, "home": HOME_AREA, "jobs": len(JOBS)}

    @app.get("/recommend")
    def get_recommend(user: str):
        if not user.strip():
            raise HTTPException(400, "name is required")
        return recommend(user.strip())

    @app.post("/decision")
    def post_decision(d: Decision):
        if not d.name.strip():
            raise HTTPException(400, "name is required")
        if d.job_id not in JOBS_BY_ID:
            raise HTTPException(404, f"unknown job {d.job_id!r}")
        if d.action not in ("accept", "skip"):
            raise HTTPException(400, "action must be 'accept' or 'skip'")
        written = write_decision(slugify(d.name), d.name.strip(), JOBS_BY_ID[d.job_id], d.action)
        return {"ok": True, "written": written}
