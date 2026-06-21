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

import math

# Default home label/center (Dublin, CA). Real home comes from the user at sign-in.
HOME_AREA = "Dublin, CA 94568"
DUBLIN_CENTER = (37.7022, -121.9358)


def slugify(name: str) -> str:
    """Turn a display name into a stable HydraDB sub-tenant id (one per person)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "guest"


def haversine_mi(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in miles between two (lat, lng) points."""
    r = 3958.8
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(h)), 1)


# --- ~7 delivery runs with REAL Dublin (94568) pickups + drop-off areas ---
# Coordinates are real; detour and distance-from-home are computed per driver from
# their home address + current pin (no pre-baked distances, no live GPS).
JOBS = [
    {"id": "wholefoods", "pickup": "Whole Foods Market, Persimmon Place",  "pickup_ll": (37.7055, -121.8745), "dropoff": "Dublin Ranch",    "dropoff_ll": (37.7120, -121.8590), "payout": 13, "weight_lbs": 8,  "hour": 13},
    {"id": "crumbl",     "pickup": "Crumbl Cookies, Fallon Gateway",       "pickup_ll": (37.7065, -121.8640), "dropoff": "Jordan Ranch",    "dropoff_ll": (37.7185, -121.8520), "payout": 11, "weight_lbs": 4,  "hour": 12},
    {"id": "nordstrom",  "pickup": "Nordstrom Rack, Persimmon Place",      "pickup_ll": (37.7055, -121.8748), "dropoff": "Downtown Dublin", "dropoff_ll": (37.7045, -121.9360), "payout": 14, "weight_lbs": 9,  "hour": 14},
    {"id": "bestbuy",    "pickup": "Best Buy, Hacienda Crossings",         "pickup_ll": (37.7048, -121.8865), "dropoff": "Pleasanton",      "dropoff_ll": (37.6624, -121.8747), "payout": 24, "weight_lbs": 22, "hour": 18},
    {"id": "target",     "pickup": "Target, Fallon Gateway",              "pickup_ll": (37.7062, -121.8645), "dropoff": "San Ramon",       "dropoff_ll": (37.7799, -121.9780), "payout": 30, "weight_lbs": 35, "hour": 19},
    {"id": "dicks",      "pickup": "Dick's Sporting Goods, Fallon Gateway","pickup_ll": (37.7060, -121.8650), "dropoff": "Livermore",       "dropoff_ll": (37.6819, -121.7680), "payout": 42, "weight_lbs": 52, "hour": 20},
    {"id": "ulferts",    "pickup": "Ulferts Center (furniture), Dublin",   "pickup_ll": (37.7045, -121.9080), "dropoff": "Schaefer Ranch",  "dropoff_ll": (37.7035, -121.9690), "payout": 46, "weight_lbs": 58, "hour": 21},
]
JOBS_BY_ID = {j["id"]: j for j in JOBS}

AVG_MPH = 25  # local surface-street estimate for turning detour miles into minutes


def route_metrics(job: dict, home: tuple[float, float], cur: tuple[float, float]) -> dict:
    """Compute detour + distance-from-home for one run, given home and current pin.

    Detour = extra miles of (current -> pickup -> dropoff -> home) over driving
    straight home (current -> home). This is exactly the deadhead cost.
    """
    legs = (
        haversine_mi(cur, job["pickup_ll"])
        + haversine_mi(job["pickup_ll"], job["dropoff_ll"])
        + haversine_mi(job["dropoff_ll"], home)
    )
    detour_mi = round(max(0.0, legs - haversine_mi(cur, home)), 1)
    return {
        "detour_min": round(detour_mi / AVG_MPH * 60),
        "detour_mi": detour_mi,
        "dropoff_mi": haversine_mi(job["dropoff_ll"], home),
        "to_pickup_mi": haversine_mi(cur, job["pickup_ll"]),
    }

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


def write_decision(user_slug: str, name: str, job: dict, action: str,
                   detour_min: float, dropoff_mi: float) -> dict:
    """Write one accept/skip run back to HydraDB as a first-person memory."""
    verb = "accepted" if action == "accept" else "skipped"
    text = (
        f"I ({name}) {verb} a delivery run picking up from {job['pickup']} "
        f"dropping in {job['dropoff']}: {job['weight_lbs']} lbs, hour {job['hour']}, "
        f"{round(detour_min)} min detour, {dropoff_mi} mi from home, ${job['payout']} payout."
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


def _fallback_job(enriched: list[dict]) -> dict:
    """Used only if Claude output can't be parsed: lowest-detour run."""
    return min(enriched, key=lambda j: (j["detour_min"], j["weight_lbs"]))


def _phase_line(name: str, after: str, last_pickup: str) -> str:
    """One lead line telling Claude what just happened so the next pick adapts."""
    if after == "accept" and last_pickup:
        return (f"{name} JUST ACCEPTED the '{last_pickup}' run and wants another one. "
                f"Briefly acknowledge that grab in the first clause, then suggest the next "
                f"best remaining run.\n\n")
    if after == "skip" and last_pickup:
        return (f"{name} JUST SKIPPED the '{last_pickup}' run. Do NOT re-pitch anything like "
                f"it — suggest a genuinely DIFFERENT remaining run that fits them better, and "
                f"acknowledge the skip in the first clause.\n\n")
    return ""


def _ask_claude(name: str, home_label: str, history: list[dict], enriched: list[dict],
                after: str = "", last_pickup: str = "") -> dict:
    """Send recalled history + open runs to Claude (via OpenRouter); return {job_id, reason}."""
    import httpx
    import net_fix
    net_fix.install()  # pin openrouter.ai for the dev-machine resolver

    hist_lines = [f"- {m['text']}" for m in history] or ["(no history yet — this is their first run)"]
    job_lines = [
        f"- id={j['id']}: pick up {j['pickup']}, drop in {j['dropoff']}, "
        f"{j['detour_min']} min detour ({j['detour_mi']} extra mi), {j['weight_lbs']} lbs, "
        f"${j['payout']}, drop-off is {j['dropoff_mi']} mi from home, hour {j['hour']}"
        for j in enriched
    ]
    user = (
        _phase_line(name, after, last_pickup) +
        f"The driver's name is {name}. They are heading home to {home_label}, and "
        f"detour/distance numbers below are computed from their real home and current "
        f"location.\n\n"
        f"What you remember about this driver:\n" + "\n".join(hist_lines) + "\n\n"
        f"Open runs right now (already-handled ones are not listed):\n" + "\n".join(job_lines) + "\n\n"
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
        fb = _fallback_job(enriched)
        return {"job_id": fb["id"], "reason": f"(fallback: {e})", "parsed": False}


def _enrich(home: tuple[float, float], cur: tuple[float, float], jobs: list[dict]) -> list[dict]:
    """Build per-run dicts with computed metrics + JSON-friendly coords."""
    out = []
    for j in jobs:
        m = route_metrics(j, home, cur)
        out.append({
            "id": j["id"], "pickup": j["pickup"], "dropoff": j["dropoff"],
            "weight_lbs": j["weight_lbs"], "payout": j["payout"], "hour": j["hour"],
            "pickup_ll": list(j["pickup_ll"]), "dropoff_ll": list(j["dropoff_ll"]),
            **m,
        })
    return out


def recommend(name: str, home: tuple[float, float], cur: tuple[float, float],
              home_label: str = HOME_AREA, exclude: set[str] | None = None,
              after: str = "", last_id: str = "") -> dict:
    """Full agent loop step: recall -> reason over real geography -> one run + why.

    `exclude` are run ids already accepted/skipped this session — never re-suggested.
    """
    slug = slugify(name)
    exclude = exclude or set()
    history = recall_history(slug)
    remaining = [j for j in JOBS if j["id"] not in exclude]
    if not remaining:
        return {"user": slug, "name": name, "done": True, "history": history,
                "home_ll": list(home), "current_ll": list(cur),
                "message": "That's every nearby run for now — nice work. Switch driver or come back later."}

    enriched = _enrich(home, cur, remaining)
    by_id = {j["id"]: j for j in enriched}
    last_pickup = JOBS_BY_ID[last_id]["pickup"] if last_id in JOBS_BY_ID else ""
    pick = _ask_claude(name, home_label, history, enriched, after=after, last_pickup=last_pickup)
    return {
        "user": slug,
        "name": name,
        "done": False,
        "home_ll": list(home),
        "current_ll": list(cur),
        "job": by_id[pick["job_id"]],
        "reason": pick["reason"],
        "parsed": pick["parsed"],
        "history": history,
        "remaining": len(remaining),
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
        detour_min: float
        dropoff_mi: float

    @app.get("/", response_class=HTMLResponse)
    def index():
        return INDEX_HTML.read_text()

    @app.get("/health")
    def health():
        return {"ok": True, "home": HOME_AREA, "jobs": len(JOBS)}

    @app.get("/recommend")
    def get_recommend(user: str, hlat: float, hlng: float, clat: float, clng: float,
                      home: str = HOME_AREA, exclude: str = "", after: str = "", last: str = ""):
        if not user.strip():
            raise HTTPException(400, "name is required")
        excl = {x for x in exclude.split(",") if x}
        return recommend(user.strip(), (hlat, hlng), (clat, clng), home_label=home,
                         exclude=excl, after=after, last_id=last)

    @app.post("/decision")
    def post_decision(d: Decision):
        if not d.name.strip():
            raise HTTPException(400, "name is required")
        if d.job_id not in JOBS_BY_ID:
            raise HTTPException(404, f"unknown job {d.job_id!r}")
        if d.action not in ("accept", "skip"):
            raise HTTPException(400, "action must be 'accept' or 'skip'")
        written = write_decision(slugify(d.name), d.name.strip(), JOBS_BY_ID[d.job_id],
                                 d.action, d.detour_min, d.dropoff_mi)
        return {"ok": True, "written": written}
