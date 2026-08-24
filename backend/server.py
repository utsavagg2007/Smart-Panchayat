"""Swachh Gaon backend.

FastAPI app providing: JWT auth, Panchayat/ward/vehicle/log CRUD, per-ward
next-day waste forecasting (RandomForest), greedy vehicle allocation with
nearest-neighbour route ordering, and AI voice calling of drivers through
Vapi AI (morning route briefing + evening log collection), driven manually
from the dashboard or by the built-in IST scheduler.
"""

import asyncio
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import anyio
import httpx
import numpy as np
import pandas as pd
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import GridSearchCV, TimeSeriesSplit
from starlette.middleware.cors import CORSMiddleware

from vapi_client import VapiError, create_call as vapi_create_call

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("SwachhGaonBackend")

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    """Env var value, treating an empty/whitespace-only value as unset.

    Every variable is listed (uncommented) in .env, so a blank value must mean
    "use the default" rather than an empty string leaking into the config.
    """
    return (os.environ.get(name) or "").strip() or default


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s=%r is not a whole number — falling back to %d", name, raw, default)
        return default


mongo_url = _env("MONGO_URL")
if not mongo_url:
    raise RuntimeError(
        "MONGO_URL is not set. Copy backend/.env.example to backend/.env and fill it in."
    )
# Fail fast (5s) when MongoDB is unreachable instead of the 30s default.
client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=5000)
db = client[_env("DB_NAME", "swachh_gaon")]

JWT_SECRET = _env("JWT_SECRET", "dev-secret-change")
JWT_ALG = "HS256"
TOKEN_TTL_MIN = _env_int("JWT_TTL_MIN", 10080)  # 7 days

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_MORNING_TIME = "06:00"
DEFAULT_EVENING_TIME = "19:00"

# Vapi behaviour knobs (all optional).
VAPI_RETRY_ATTEMPTS = _env_int("VAPI_RETRY_ATTEMPTS", 1)
VAPI_RETRY_DELAY_MIN = _env_int("VAPI_RETRY_DELAY_MIN", 10)
MAX_CONCURRENT_CALLS = 5
# Vapi endedReason values meaning the driver never actually took the call —
# worth one more attempt. Anything else (they talked, they hung up on us) is not.
RETRYABLE_ENDED_REASONS = {
    "customer-did-not-answer",
    "customer-busy",
    "voicemail",
    "customer-did-not-give-microphone-permission",
    "phone-call-provider-closed-websocket",
    "twilio-failed-to-connect-call",
    "vonage-failed-to-connect-call",
}

security = HTTPBearer(auto_error=False)


# --- Small helpers ---

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> str:
    return str(uuid.uuid4())


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _date_ist(d: Optional[date] = None) -> date:
    return d or datetime.now(IST).date()


_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _validate_hhmm(value: str) -> bool:
    return bool(_HHMM_RE.match(value or ""))


async def geocode_address(address: str) -> Optional[Dict[str, float]]:
    """Geocode via OpenStreetMap Nominatim (no API key)."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            r = await http.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": address, "format": "json", "limit": 1},
                headers={"User-Agent": "SwachhGaonRuralWasteOptimizer/2.0"},
            )
            r.raise_for_status()
            data = r.json()
        if not data:
            return None
        return {"lat": float(data[0]["lat"]), "lon": float(data[0]["lon"])}
    except Exception:
        return None


# --- Auth helpers ---
try:
    from jose import jwt
except Exception:  # pragma: no cover - fallback when python-jose is absent
    import jwt  # type: ignore

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(pw: str) -> str:
    return pwd_context.hash(pw)


def verify_password(pw: str, pw_hash: str) -> bool:
    try:
        return pwd_context.verify(pw, pw_hash)
    except Exception:
        return False


def create_access_token(panchayat_id: str) -> str:
    exp = _now_utc() + timedelta(minutes=TOKEN_TTL_MIN)
    return jwt.encode({"sub": panchayat_id, "exp": exp}, JWT_SECRET, algorithm=JWT_ALG)


def _jwt_decode(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])


async def get_current_panchayat(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = _jwt_decode(credentials.credentials)
        pid = payload.get("sub")
        if not pid:
            raise ValueError("Missing sub")
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    p = await db.panchayats.find_one(
        {"_id": pid}, {"_id": 1, "email": 1, "name": 1, "address": 1, "lat": 1, "lon": 1}
    )
    if not p:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return p


# --- Models ---
class AuthSignupIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    name: str = Field(min_length=2)
    address: str = Field(min_length=5)
    password: str = Field(min_length=6)


class AuthLoginIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    password: str


class AuthOut(BaseModel):
    token: str


class PanchayatOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    email: EmailStr
    name: str
    address: str
    lat: Optional[float] = None
    lon: Optional[float] = None


class PanchayatUpdateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Optional[str] = None
    address: Optional[str] = None


class WardIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=2)
    address: str = Field(min_length=5)


class WardOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    panchayat_id: str
    name: str
    address: str
    lat: Optional[float] = None
    lon: Optional[float] = None


class VehicleIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    driver_name: str = Field(min_length=2)
    driver_phone: str = Field(min_length=7)
    vehicle_number: str = Field(min_length=3)
    capacity: float = Field(gt=0)


class VehicleOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    panchayat_id: str
    driver_name: str
    driver_phone: str
    vehicle_number: str
    capacity: float


class LogIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ward_id: str
    vehicle_id: str
    waste_collected: float = Field(gt=0)
    log_date: Optional[str] = None  # YYYY-MM-DD


class LogOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    panchayat_id: str
    ward_id: Optional[str] = None
    vehicle_id: Optional[str] = None
    vehicle_number: Optional[str] = None
    waste_collected: float
    log_date: str
    source: str
    created_at: str


class CallScheduleOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    morning_call_time_ist: str = DEFAULT_MORNING_TIME
    evening_call_time_ist: str = DEFAULT_EVENING_TIME


class CallScheduleIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    morning_call_time_ist: str
    evening_call_time_ist: str


class OptimizationRunOut(BaseModel):
    plan_date: str
    routes_created: int


class RoutePlanOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    panchayat_id: str
    plan_date: str
    vehicle_id: str
    vehicle_number: str
    driver_name: Optional[str] = None
    driver_phone: str
    round_trips: int
    wards: List[Dict[str, Any]]
    predicted_total: float
    route_order: List[str]
    created_at: str


class EveningReportIn(BaseModel):
    """Structured evening report: total waste + wards visited for one vehicle."""

    model_config = ConfigDict(extra="ignore")

    vehicle_number: str
    driver_phone: Optional[str] = None
    date: str  # YYYY-MM-DD
    total_waste_collected: float = Field(gt=0)
    wards_visited: List[str]  # ward_id or ward_name
    final: bool = True


class VapiSetupIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    morning_assistant_id: str = Field(min_length=4)
    evening_assistant_id: str = Field(min_length=4)
    # The Vapi phone number to call FROM (a UUID from the dashboard, not an
    # E.164 number). Optional here — falls back to VAPI_PHONE_NUMBER_ID.
    phone_number_id: Optional[str] = None


class VapiSetupOut(BaseModel):
    morning_assistant_id: str
    evening_assistant_id: str
    phone_number_id: Optional[str] = None


class CallRunOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ok: bool
    calls_started: int
    results: List[Dict[str, Any]]


class CallRecordOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id")
    call_id: Optional[str] = None
    call_type: str
    plan_date: str
    vehicle_number: Optional[str] = None
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    status: str
    attempts: int = 0
    report_processed: bool = False
    error: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None


# --- ML / optimization ---

def haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    phi1, phi2 = np.radians(lat1), np.radians(lat2)
    dphi = np.radians(lat2 - lat1)
    dlambda = np.radians(lon2 - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(dlambda / 2) ** 2
    return float(2 * R * np.arctan2(np.sqrt(a), np.sqrt(1 - a)))


FEATURE_COLS = ["dow", "lag_1", "lag_7", "roll_7"]


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    # df columns: ward_id, log_date (datetime), waste
    df = df.sort_values(["ward_id", "log_date"]).copy()
    df["dow"] = df["log_date"].dt.dayofweek
    df["lag_1"] = df.groupby("ward_id")["waste"].shift(1)
    df["lag_7"] = df.groupby("ward_id")["waste"].shift(7)
    df["roll_7"] = df.groupby("ward_id")["waste"].shift(1).rolling(7).mean().reset_index(level=0, drop=True)
    return df


def _train_predict_sync(logs: List[dict], target_date: date) -> Dict[str, float]:
    """CPU-bound per-ward training + prediction. Runs in a worker thread."""
    df = pd.DataFrame(logs).rename(columns={"waste_collected": "waste"})
    df["log_date"] = pd.to_datetime(df["log_date"], errors="coerce")
    df["waste"] = pd.to_numeric(df["waste"], errors="coerce")
    df = df.dropna(subset=["log_date", "waste", "ward_id"])
    if df.empty:
        return {}

    df_feat = build_features(df)
    preds: Dict[str, float] = {}

    for ward_id, g in df_feat.groupby("ward_id"):
        g = g.dropna(subset=FEATURE_COLS)
        history = df[df["ward_id"] == ward_id].sort_values("log_date")

        if len(g) < 10:
            # Not enough usable rows: fall back to the recent average.
            base = float(history["waste"].tail(14).mean())
            preds[str(ward_id)] = max(0.0, base if not np.isnan(base) else 0.0)
            continue

        X = g[FEATURE_COLS].astype(float)
        y = g["waste"].astype(float)

        model = RandomForestRegressor(random_state=42)
        grid = {
            "n_estimators": [100, 200],
            "max_depth": [None, 6, 10],
            "min_samples_split": [2, 5],
        }
        try:
            search = GridSearchCV(
                model, grid, cv=TimeSeriesSplit(n_splits=3), n_jobs=-1,
                scoring="neg_mean_absolute_error",
            )
            search.fit(X, y)
            best = search.best_estimator_
        except Exception:
            best = model
            best.fit(X, y)

        last = history.tail(14)
        if last.empty:
            preds[str(ward_id)] = 0.0
            continue

        row = pd.DataFrame(
            [[
                pd.Timestamp(target_date).dayofweek,
                float(last["waste"].iloc[-1]),
                float(last["waste"].iloc[-7]) if len(last) >= 7 else float(last["waste"].mean()),
                float(last["waste"].tail(7).mean()),
            ]],
            columns=FEATURE_COLS,
        )
        preds[str(ward_id)] = max(0.0, float(best.predict(row)[0]))

    return preds


async def train_and_predict_next_day(panchayat_id: str, target_date: date) -> Dict[str, float]:
    logs = await db.logs.find(
        {"panchayat_id": panchayat_id, "waste_collected": {"$exists": True}, "log_date": {"$exists": True}},
        {"_id": 0, "ward_id": 1, "waste_collected": 1, "log_date": 1},
    ).to_list(100000)
    if not logs:
        return {}
    # GridSearchCV is CPU heavy; keep the event loop responsive.
    return await anyio.to_thread.run_sync(_train_predict_sync, logs, target_date)


def nearest_neighbor_route(start_lat: float, start_lon: float, wards: List[dict]) -> List[str]:
    remaining = wards.copy()
    route: List[str] = []
    cur_lat, cur_lon = start_lat, start_lon
    while remaining:
        remaining.sort(key=lambda w: haversine_km(cur_lat, cur_lon, w.get("lat") or 0.0, w.get("lon") or 0.0))
        nxt = remaining.pop(0)
        route.append(nxt["ward_id"])
        cur_lat, cur_lon = nxt.get("lat") or cur_lat, nxt.get("lon") or cur_lon
    return route


def allocate_vehicles(
    panchayat_center: dict,
    wards: List[dict],
    vehicles: List[dict],
    ward_predictions: Dict[str, float],
) -> List[dict]:
    """Allocate wards across ALL available vehicles.

    Priority:
    1) Use all drivers/vehicles (assign at least one ward per vehicle when possible)
    2) Then minimize additional round trips and unused capacity.

    If a prediction is missing (no logs yet) a small default demand is used so
    routing still works.
    """
    center_lat = float(panchayat_center.get("lat") or 0.0)
    center_lon = float(panchayat_center.get("lon") or 0.0)

    prepared_wards = []
    for w in wards:
        pred = ward_predictions.get(w["_id"])
        demand = max(0.0, float(pred) if pred is not None else 1.0)
        prepared_wards.append(
            {
                **w,
                "predicted_waste": demand,
                "dist": haversine_km(center_lat, center_lon, w.get("lat") or 0.0, w.get("lon") or 0.0),
            }
        )

    wards_sorted = sorted(prepared_wards, key=lambda w: w["dist"])

    vehicle_states = [{**v, "assigned": [], "assigned_total": 0.0} for v in vehicles]
    if not vehicle_states:
        return []

    def _ward_entry(w: dict) -> dict:
        return {
            "ward_id": w["_id"],
            "ward_name": w["name"],
            "lat": w.get("lat"),
            "lon": w.get("lon"),
            "predicted_waste": float(w["predicted_waste"]),
        }

    # 1) Seed: give each vehicle at least one ward (if enough wards)
    remaining = wards_sorted.copy()
    for v in vehicle_states:
        if not remaining:
            break
        w = remaining.pop(0)
        v["assigned"].append(_ward_entry(w))
        v["assigned_total"] += float(w["predicted_waste"])

    def _round_trips(load: float, cap: float) -> int:
        if load <= 0:
            return 0
        return int(np.ceil(load / cap))

    # 2) Distribute remaining wards by minimizing extra trips and unused capacity
    for w in remaining:
        demand = float(w["predicted_waste"])
        best_idx = None
        best_cost = None

        for idx, v in enumerate(vehicle_states):
            cap = float(v.get("capacity") or 1.0)
            cur_load = float(v.get("assigned_total") or 0.0)
            new_load = cur_load + demand
            new_trips = _round_trips(new_load, cap)
            inc_trips = new_trips - _round_trips(cur_load, cap)
            unused = (new_trips * cap) - new_load if new_trips > 0 else cap

            # Lower is better: no extra trips, then lower unused capacity, then
            # fewer total trips, then balanced loads.
            cost = (inc_trips, unused, new_trips, new_load / cap)
            if best_cost is None or cost < best_cost:
                best_cost = cost
                best_idx = idx

        chosen = vehicle_states[best_idx] if best_idx is not None else vehicle_states[0]
        chosen["assigned"].append(_ward_entry(w))
        chosen["assigned_total"] += demand

    # 3) Build a plan for every vehicle (even if it has 0 wards)
    plans = []
    for v in vehicle_states:
        cap = float(v.get("capacity") or 1.0)
        total = float(v.get("assigned_total") or 0.0)
        assigned = v.get("assigned", [])
        plans.append(
            {
                "vehicle_id": v["_id"],
                "vehicle_number": v.get("vehicle_number"),
                "driver_name": v.get("driver_name"),
                "driver_phone": v.get("driver_phone"),
                "round_trips": int(_round_trips(total, cap)),
                "wards": assigned,
                "predicted_total": total,
                "route_order": nearest_neighbor_route(center_lat, center_lon, assigned) if assigned else [],
            }
        )
    return plans


async def generate_route_plans(p: dict, target: date) -> int:
    """Predict ward demand for `target`, allocate vehicles, and store plans.

    Replaces any existing plans for that date. Raises 400 when the Panchayat
    has no wards or vehicles yet.
    """
    wards = await db.wards.find({"panchayat_id": p["_id"]}).to_list(10000)
    vehicles = await db.vehicles.find({"panchayat_id": p["_id"]}).to_list(10000)
    if not wards or not vehicles:
        raise HTTPException(status_code=400, detail="Please add wards and vehicles first")

    ward_preds = await train_and_predict_next_day(p["_id"], target)
    plans = allocate_vehicles(p, wards, vehicles, ward_preds)

    plan_date = target.isoformat()
    now_iso = _iso(_now_utc())
    docs = [
        {"_id": _uuid(), "panchayat_id": p["_id"], "plan_date": plan_date, **pl, "created_at": now_iso}
        for pl in plans
    ]
    await db.routes.delete_many({"panchayat_id": p["_id"], "plan_date": plan_date})
    if docs:
        await db.routes.insert_many(docs)
    return len(docs)


async def _ensure_routes_for_date(p: dict, plan_date: str) -> None:
    existing = await db.routes.find_one({"panchayat_id": p["_id"], "plan_date": plan_date}, {"_id": 1})
    if not existing:
        logger.info("No routes for %s on %s — generating now", p.get("name"), plan_date)
        await generate_route_plans(p, datetime.fromisoformat(plan_date).date())


# --- App / Router ---

async def _ensure_indexes() -> None:
    try:
        await db.panchayats.create_index("email", unique=True)
        await db.wards.create_index("panchayat_id")
        await db.vehicles.create_index("panchayat_id")
        await db.logs.create_index([("panchayat_id", 1), ("created_at", -1)])
        await db.logs.create_index([("panchayat_id", 1), ("log_date", -1)])
        await db.routes.create_index([("panchayat_id", 1), ("plan_date", 1)])
        await db.routes.create_index([("plan_date", 1), ("vehicle_number", 1)])
        await db.vapi_calls.create_index("call_id")
        await db.vapi_calls.create_index([("panchayat_id", 1), ("created_at", -1)])
        await db.vapi_events.create_index("call_id")
    except Exception as exc:
        logger.warning("Index creation skipped (MongoDB unreachable?): %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await _ensure_indexes()
    _schedule_jobs()
    _scheduler.start()
    yield
    _scheduler.shutdown(wait=False)
    client.close()


app = FastAPI(title="Swachh Gaon API", lifespan=lifespan)
api_router = APIRouter(prefix="/api")


@api_router.get("/", tags=["health"])
async def root():
    return {"message": "Rural Waste Optimization API"}


# --- Auth endpoints ---
@api_router.post("/auth/signup", response_model=AuthOut, tags=["auth"])
async def signup(payload: AuthSignupIn):
    existing = await db.panchayats.find_one({"email": payload.email.lower()})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    coords = await geocode_address(payload.address)
    doc = {
        "_id": _uuid(),
        "email": payload.email.lower(),
        "name": payload.name.strip(),
        "address": payload.address.strip(),
        "lat": coords["lat"] if coords else None,
        "lon": coords["lon"] if coords else None,
        "password_hash": hash_password(payload.password),
        "created_at": _iso(_now_utc()),
    }
    await db.panchayats.insert_one(doc)
    return AuthOut(token=create_access_token(doc["_id"]))


@api_router.post("/auth/login", response_model=AuthOut, tags=["auth"])
async def login(payload: AuthLoginIn):
    p = await db.panchayats.find_one({"email": payload.email.lower()})
    if not p or not verify_password(payload.password, p.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="Invalid credentials")
    return AuthOut(token=create_access_token(p["_id"]))


@api_router.get("/auth/me", response_model=PanchayatOut, response_model_by_alias=False, tags=["auth"])
async def me(p=Depends(get_current_panchayat)):
    return p


# --- Panchayat ---
@api_router.get("/panchayat", response_model=PanchayatOut, response_model_by_alias=False, tags=["panchayat"])
async def get_panchayat(p=Depends(get_current_panchayat)):
    return p


@api_router.put("/panchayat", response_model=PanchayatOut, response_model_by_alias=False, tags=["panchayat"])
async def update_panchayat(payload: PanchayatUpdateIn, p=Depends(get_current_panchayat)):
    update: Dict[str, Any] = {}
    if payload.name is not None:
        update["name"] = payload.name.strip()
    if payload.address is not None:
        update["address"] = payload.address.strip()
        coords = await geocode_address(update["address"])
        if coords:
            update["lat"] = coords["lat"]
            update["lon"] = coords["lon"]

    if not update:
        return p

    await db.panchayats.update_one({"_id": p["_id"]}, {"$set": update})
    return await db.panchayats.find_one({"_id": p["_id"]}, {"password_hash": 0})


# --- Wards ---
_WARD_PROJECTION = {"_id": 1, "panchayat_id": 1, "name": 1, "address": 1, "lat": 1, "lon": 1}


async def _ward_doc(panchayat_id: str, payload: WardIn) -> dict:
    coords = await geocode_address(payload.address)
    return {
        "_id": _uuid(),
        "panchayat_id": panchayat_id,
        "name": payload.name.strip(),
        "address": payload.address.strip(),
        "lat": coords["lat"] if coords else None,
        "lon": coords["lon"] if coords else None,
        "created_at": _iso(_now_utc()),
    }


@api_router.get("/wards", response_model=List[WardOut], response_model_by_alias=False, tags=["wards"])
async def list_wards(p=Depends(get_current_panchayat)):
    return await db.wards.find({"panchayat_id": p["_id"]}, _WARD_PROJECTION).to_list(10000)


@api_router.post("/wards", response_model=WardOut, response_model_by_alias=False, tags=["wards"])
async def create_ward(payload: WardIn, p=Depends(get_current_panchayat)):
    doc = await _ward_doc(p["_id"], payload)
    await db.wards.insert_one(doc)
    return doc


@api_router.post("/wards/bulk", response_model=List[WardOut], response_model_by_alias=False, tags=["wards"])
async def create_wards_bulk(payload: List[WardIn], p=Depends(get_current_panchayat)):
    docs = [await _ward_doc(p["_id"], w) for w in payload]
    if docs:
        await db.wards.insert_many(docs)
    return docs


@api_router.put("/wards/{ward_id}", response_model=WardOut, response_model_by_alias=False, tags=["wards"])
async def update_ward(ward_id: str, payload: WardIn, p=Depends(get_current_panchayat)):
    coords = await geocode_address(payload.address)
    update = {
        "name": payload.name.strip(),
        "address": payload.address.strip(),
        "lat": coords["lat"] if coords else None,
        "lon": coords["lon"] if coords else None,
    }
    res = await db.wards.update_one({"_id": ward_id, "panchayat_id": p["_id"]}, {"$set": update})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Ward not found")
    return await db.wards.find_one({"_id": ward_id}, _WARD_PROJECTION)


@api_router.delete("/wards/{ward_id}", tags=["wards"])
async def delete_ward(ward_id: str, p=Depends(get_current_panchayat)):
    await db.wards.delete_one({"_id": ward_id, "panchayat_id": p["_id"]})
    await db.logs.delete_many({"panchayat_id": p["_id"], "ward_id": ward_id})
    return {"ok": True}


# --- Vehicles ---
_VEHICLE_PROJECTION = {
    "_id": 1, "panchayat_id": 1, "driver_name": 1, "driver_phone": 1, "vehicle_number": 1, "capacity": 1,
}


def _vehicle_doc(panchayat_id: str, payload: VehicleIn) -> dict:
    return {
        "_id": _uuid(),
        "panchayat_id": panchayat_id,
        "driver_name": payload.driver_name.strip(),
        "driver_phone": re.sub(r"\s+", "", payload.driver_phone),
        "vehicle_number": payload.vehicle_number.strip().upper(),
        "capacity": float(payload.capacity),
        "created_at": _iso(_now_utc()),
    }


@api_router.get("/vehicles", response_model=List[VehicleOut], response_model_by_alias=False, tags=["vehicles"])
async def list_vehicles(p=Depends(get_current_panchayat)):
    return await db.vehicles.find({"panchayat_id": p["_id"]}, _VEHICLE_PROJECTION).to_list(10000)


@api_router.post("/vehicles", response_model=VehicleOut, response_model_by_alias=False, tags=["vehicles"])
async def create_vehicle(payload: VehicleIn, p=Depends(get_current_panchayat)):
    doc = _vehicle_doc(p["_id"], payload)
    await db.vehicles.insert_one(doc)
    return doc


@api_router.post("/vehicles/bulk", response_model=List[VehicleOut], response_model_by_alias=False, tags=["vehicles"])
async def create_vehicles_bulk(payload: List[VehicleIn], p=Depends(get_current_panchayat)):
    docs = [_vehicle_doc(p["_id"], v) for v in payload]
    if docs:
        await db.vehicles.insert_many(docs)
    return docs


@api_router.put("/vehicles/{vehicle_id}", response_model=VehicleOut, response_model_by_alias=False, tags=["vehicles"])
async def update_vehicle(vehicle_id: str, payload: VehicleIn, p=Depends(get_current_panchayat)):
    update = {
        "driver_name": payload.driver_name.strip(),
        "driver_phone": re.sub(r"\s+", "", payload.driver_phone),
        "vehicle_number": payload.vehicle_number.strip().upper(),
        "capacity": float(payload.capacity),
    }
    res = await db.vehicles.update_one({"_id": vehicle_id, "panchayat_id": p["_id"]}, {"$set": update})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    return await db.vehicles.find_one({"_id": vehicle_id}, _VEHICLE_PROJECTION)


@api_router.delete("/vehicles/{vehicle_id}", tags=["vehicles"])
async def delete_vehicle(vehicle_id: str, p=Depends(get_current_panchayat)):
    await db.vehicles.delete_one({"_id": vehicle_id, "panchayat_id": p["_id"]})
    await db.logs.delete_many({"panchayat_id": p["_id"], "vehicle_id": vehicle_id})
    return {"ok": True}


# --- Logs ---
@api_router.get("/logs", response_model=List[LogOut], response_model_by_alias=False, tags=["logs"])
async def list_logs(limit: int = 200, p=Depends(get_current_panchayat)):
    limit = min(max(limit, 1), 1000)
    return (
        await db.logs.find(
            {"panchayat_id": p["_id"], "waste_collected": {"$exists": True}, "log_date": {"$exists": True}},
            {
                "_id": 1, "panchayat_id": 1, "ward_id": 1, "vehicle_id": 1, "vehicle_number": 1,
                "waste_collected": 1, "log_date": 1, "source": 1, "created_at": 1,
            },
        )
        .sort("created_at", -1)
        .to_list(limit)
    )


@api_router.post("/logs", response_model=LogOut, response_model_by_alias=False, tags=["logs"])
async def create_log(payload: LogIn, p=Depends(get_current_panchayat)):
    ward = await db.wards.find_one({"_id": payload.ward_id, "panchayat_id": p["_id"]}, {"_id": 1})
    vehicle = await db.vehicles.find_one(
        {"_id": payload.vehicle_id, "panchayat_id": p["_id"]}, {"_id": 1, "vehicle_number": 1}
    )
    if not ward:
        raise HTTPException(status_code=400, detail="Invalid ward")
    if not vehicle:
        raise HTTPException(status_code=400, detail="Invalid vehicle")

    doc = {
        "_id": _uuid(),
        "panchayat_id": p["_id"],
        "ward_id": payload.ward_id,
        "vehicle_id": payload.vehicle_id,
        "vehicle_number": vehicle["vehicle_number"],
        "waste_collected": float(payload.waste_collected),
        "log_date": payload.log_date or _date_ist().isoformat(),
        "source": "manual",
        "created_at": _iso(_now_utc()),
    }
    await db.logs.insert_one(doc)
    return doc


# --- Settings (call schedules) ---
@api_router.get("/settings/call-schedule", response_model=CallScheduleOut, tags=["settings"])
async def get_call_schedule(p=Depends(get_current_panchayat)):
    doc = await db.settings.find_one(
        {"panchayat_id": p["_id"]}, {"_id": 0, "morning_call_time_ist": 1, "evening_call_time_ist": 1}
    )
    return CallScheduleOut(**doc) if doc else CallScheduleOut()


@api_router.put("/settings/call-schedule", response_model=CallScheduleOut, tags=["settings"])
async def set_call_schedule(payload: CallScheduleIn, p=Depends(get_current_panchayat)):
    if not _validate_hhmm(payload.morning_call_time_ist) or not _validate_hhmm(payload.evening_call_time_ist):
        raise HTTPException(status_code=400, detail="Times must be HH:MM (24h)")
    await db.settings.update_one(
        {"panchayat_id": p["_id"]},
        {
            "$set": {
                "panchayat_id": p["_id"],
                "morning_call_time_ist": payload.morning_call_time_ist,
                "evening_call_time_ist": payload.evening_call_time_ist,
                "updated_at": _iso(_now_utc()),
            }
        },
        upsert=True,
    )
    return CallScheduleOut(**payload.model_dump())


# --- Optimization + Routes ---
@api_router.post("/optimization/run", response_model=OptimizationRunOut, tags=["optimization"])
async def run_optimization(for_date: Optional[str] = None, p=Depends(get_current_panchayat)):
    # predict for provided date (YYYY-MM-DD) else next day IST
    if for_date:
        try:
            target = datetime.fromisoformat(for_date).date()
        except Exception:
            raise HTTPException(status_code=400, detail="for_date must be YYYY-MM-DD")
    else:
        target = _date_ist() + timedelta(days=1)

    created = await generate_route_plans(p, target)
    return OptimizationRunOut(plan_date=target.isoformat(), routes_created=created)


@api_router.get("/routes", response_model=List[RoutePlanOut], response_model_by_alias=False, tags=["routes"])
async def list_routes(date: Optional[str] = None, p=Depends(get_current_panchayat)):
    plan_date = date or (_date_ist() + timedelta(days=1)).isoformat()
    return await db.routes.find({"panchayat_id": p["_id"], "plan_date": plan_date}).to_list(10000)


# ---------------------------------------------------------------------------
# Vapi AI voice calling
# ---------------------------------------------------------------------------

# Sent per evening call as assistantOverrides.analysisPlan, so Vapi returns the
# driver's report as structured JSON at message.analysis.structuredData. This
# is why the assistant needs no extraction wiring in the Vapi dashboard.
# NOTE: Vapi does not substitute {{variables}} inside analysis prompts, so this
# prompt must stand on its own and describe only what to read off the transcript.
EVENING_ANALYSIS_PLAN: Dict[str, Any] = {
    "structuredDataPrompt": (
        "You are reading a Hindi phone call between a village waste-collection "
        "assistant and a garbage truck driver. Extract exactly two things:\n"
        "1. total_waste_collected — the total waste the driver says he collected "
        "today, in kilograms, as a plain number (e.g. 420.5). If he gives an "
        "approximate figure like 'करीब चार सौ किलो', use that number (400).\n"
        "2. wards_visited — the list of ward names he says he visited today. "
        "Use the ward names exactly as spoken.\n"
        "If the driver never gave a figure or a ward list, leave that field out."
    ),
    "structuredDataSchema": {
        "type": "object",
        "properties": {
            "total_waste_collected": {
                "type": "number",
                "description": "Total kilograms of waste collected today, as a number",
            },
            "wards_visited": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Names of the wards the driver visited today",
            },
        },
    },
}


async def _get_vapi_setup(panchayat_id: str) -> Optional[dict]:
    return await db.vapi_settings.find_one({"panchayat_id": panchayat_id}, {"_id": 0})


def _public_base_url(request: Optional[Request] = None) -> str:
    base = _env("PUBLIC_BACKEND_URL").rstrip("/")
    if base:
        return base
    if request is not None:
        return f"{request.url.scheme}://{request.url.netloc}"
    raise RuntimeError("PUBLIC_BACKEND_URL is not configured")


def _webhook_url(request: Optional[Request] = None) -> str:
    """Publicly reachable post-call webhook URL, registered on every call.

    Sent as assistantOverrides.server.url so Vapi POSTs the end-of-call report
    here without any dashboard-side webhook configuration. The secret rides
    along separately (see _webhook_secret) and comes back as X-Vapi-Secret.
    """
    url = f"{_public_base_url(request)}/api/vapi/webhook/call-event"
    # Also accepted as a query token, so a webhook URL pasted by hand into the
    # Vapi dashboard (where no secret is attached) still authenticates.
    token = _env("VAPI_WEBHOOK_SECRET")
    if token:
        url = f"{url}?token={token}"
    return url


def _webhook_secret() -> Optional[str]:
    return _env("VAPI_WEBHOOK_SECRET") or None


async def _driver_names_by_vehicle(panchayat_id: str) -> Dict[str, str]:
    vehicles = await db.vehicles.find(
        {"panchayat_id": panchayat_id}, {"vehicle_number": 1, "driver_name": 1}
    ).to_list(10000)
    return {v.get("vehicle_number"): v.get("driver_name") or "" for v in vehicles}


async def _build_morning_payloads(panchayat_id: str, plan_date: str) -> List[dict]:
    routes = await db.routes.find({"panchayat_id": panchayat_id, "plan_date": plan_date}).to_list(10000)
    if not routes:
        return []
    names = await _driver_names_by_vehicle(panchayat_id)
    payloads = []
    for r in routes:
        ward_by_id = {w["ward_id"]: w for w in r.get("wards", [])}
        ordered_names = [ward_by_id.get(wid, {}).get("ward_name", wid) for wid in r.get("route_order", [])]
        payloads.append(
            {
                "to_phone": r.get("driver_phone"),
                "driver_name": r.get("driver_name") or names.get(r.get("vehicle_number"), ""),
                "vehicle_number": r.get("vehicle_number"),
                "round_trips": r.get("round_trips"),
                "plan_date": plan_date,
                "route": " → ".join([n for n in ordered_names if n]),
            }
        )
    return payloads


async def _build_evening_payloads(panchayat_id: str, plan_date: str) -> List[dict]:
    routes = await db.routes.find({"panchayat_id": panchayat_id, "plan_date": plan_date}).to_list(10000)
    if not routes:
        return []
    names = await _driver_names_by_vehicle(panchayat_id)
    payloads = []
    for r in routes:
        payloads.append(
            {
                "to_phone": r.get("driver_phone"),
                "driver_name": r.get("driver_name") or names.get(r.get("vehicle_number"), ""),
                "vehicle_number": r.get("vehicle_number"),
                "plan_date": plan_date,
                "wards_expected": [
                    {"ward_id": w.get("ward_id"), "ward_name": w.get("ward_name")} for w in r.get("wards", [])
                ],
            }
        )
    return payloads


@api_router.get("/vapi/morning/payload", tags=["vapi"])
async def vapi_morning_payload(date: Optional[str] = None, p=Depends(get_current_panchayat)):
    # Morning calls are for *today* (routes were generated after yesterday's logs)
    plan_date = date or _date_ist().isoformat()
    drivers = await _build_morning_payloads(p["_id"], plan_date)
    if not drivers:
        raise HTTPException(status_code=404, detail="No routes found for date")
    return {"plan_date": plan_date, "drivers": drivers}


@api_router.get("/vapi/evening/payload", tags=["vapi"])
async def vapi_evening_payload(date: Optional[str] = None, p=Depends(get_current_panchayat)):
    # Evening calls collect logs for *today*
    plan_date = date or _date_ist().isoformat()
    drivers = await _build_evening_payloads(p["_id"], plan_date)
    if not drivers:
        raise HTTPException(status_code=404, detail="No routes found for date")
    return {"plan_date": plan_date, "drivers": drivers}


@api_router.get("/vapi/setup", response_model=VapiSetupOut, response_model_by_alias=False, tags=["vapi"])
async def vapi_get_setup(p=Depends(get_current_panchayat)):
    doc = await _get_vapi_setup(p["_id"])
    if not doc:
        raise HTTPException(status_code=404, detail="Vapi not configured")
    return VapiSetupOut(**doc)


@api_router.put("/vapi/setup", response_model=VapiSetupOut, response_model_by_alias=False, tags=["vapi"])
async def vapi_set_setup(payload: VapiSetupIn, p=Depends(get_current_panchayat)):
    phone_number_id = (payload.phone_number_id or "").strip() or None
    if phone_number_id and _E164_RE.match(phone_number_id):
        raise HTTPException(
            status_code=400,
            detail=(
                "phone_number_id must be the Vapi phone number ID (a UUID from the Vapi "
                "dashboard → Phone Numbers), not the phone number itself."
            ),
        )

    doc = {
        "panchayat_id": p["_id"],
        "morning_assistant_id": payload.morning_assistant_id.strip(),
        "evening_assistant_id": payload.evening_assistant_id.strip(),
        "phone_number_id": phone_number_id,
        "updated_at": _iso(_now_utc()),
    }
    await db.vapi_settings.update_one({"panchayat_id": p["_id"]}, {"$set": doc}, upsert=True)
    return VapiSetupOut(**doc)


def _call_variables(p: dict, d: dict, call_type: str) -> Dict[str, Any]:
    """Variables injected into the assistant prompt as {{key}} and echoed back
    by the webhook at message.call.assistantOverrides.variableValues."""
    common = {
        "call_type": call_type,
        "panchayat_id": str(p.get("_id", "")),
        "panchayat_name": str(p.get("name", "")),
        "vehicle_number": str(d.get("vehicle_number", "")),
        "driver_name": str(d.get("driver_name", "")),
        "driver_phone": str(d.get("to_phone", "")),
    }
    if call_type == "morning_route":
        common.update(
            {
                "plan_date": str(d.get("plan_date", "")),
                "round_trips": str(d.get("round_trips", "")),
                "route_text": str(d.get("route", "")),
            }
        )
    else:
        wards_list = d.get("wards_expected", [])
        wards_string = (
            ", ".join([w.get("ward_name") or "" for w in wards_list])
            if isinstance(wards_list, list)
            else str(wards_list)
        )
        common.update({"date": str(d.get("plan_date", "")), "wards_expected": wards_string})
    return common


async def _record_call(
    panchayat_id: str,
    call_type: str,
    plan_date: str,
    d: dict,
    *,
    status_: str,
    call_id: Optional[str] = None,
    error: Optional[str] = None,
    attempt: int = 0,
) -> None:
    now = _iso(_now_utc())
    await db.vapi_calls.insert_one(
        {
            "_id": _uuid(),
            "panchayat_id": panchayat_id,
            "call_id": call_id,
            "call_type": call_type,
            "plan_date": plan_date,
            "vehicle_number": d.get("vehicle_number"),
            "driver_name": d.get("driver_name"),
            "driver_phone": d.get("to_phone"),
            "status": status_,
            "attempts": int(attempt),
            "report_processed": False,
            "error": error,
            "created_at": now,
            "updated_at": now,
        }
    )


async def _dispatch_calls(
    p: dict,
    setup: dict,
    call_type: str,
    webhook_url: str,
    *,
    attempt: int = 0,
    only_vehicle: Optional[str] = None,
) -> Tuple[int, List[dict]]:
    """Create Vapi calls for every driver on today's route plan.

    `call_type` is "morning" or "evening". Calls are dispatched concurrently
    (bounded) and every attempt is recorded in `vapi_calls`.
    """
    plan_date = _date_ist().isoformat()
    if call_type == "morning":
        assistant_id = (setup.get("morning_assistant_id") or "").strip()
        drivers = await _build_morning_payloads(p["_id"], plan_date)
        variables_type = "morning_route"
        analysis_plan = None
    else:
        assistant_id = (setup.get("evening_assistant_id") or "").strip()
        drivers = await _build_evening_payloads(p["_id"], plan_date)
        variables_type = "evening_logs"
        # Ask Vapi to hand the driver's report back as structured JSON.
        analysis_plan = EVENING_ANALYSIS_PLAN

    if not assistant_id:
        raise HTTPException(
            status_code=400,
            detail=f"Vapi {call_type} assistant ID missing. Configure it in Dashboard → Vapi AI Setup.",
        )

    phone_number_id = (setup.get("phone_number_id") or "").strip() or _env("VAPI_PHONE_NUMBER_ID")
    if not phone_number_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "Vapi phone number ID missing. Add it in Dashboard → Vapi AI Setup (Vapi "
                "dashboard → Phone Numbers → copy the ID) or set VAPI_PHONE_NUMBER_ID in backend env."
            ),
        )

    if only_vehicle:
        drivers = [d for d in drivers if d.get("vehicle_number") == only_vehicle]

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_CALLS)
    secret = _webhook_secret()

    async def _call_one(d: dict) -> dict:
        to_phone = d.get("to_phone")
        if not to_phone:
            logger.warning(
                "Skipping %s call for vehicle %s — missing driver phone", call_type, d.get("vehicle_number")
            )
            return {"ok": False, "reason": "Missing driver phone", "driver": d}

        variables = _call_variables(p, d, variables_type)
        async with semaphore:
            try:
                resp = await vapi_create_call(
                    assistant_id=assistant_id,
                    phone_number_id=phone_number_id,
                    customer_number=to_phone,
                    customer_name=d.get("driver_name") or "Driver",
                    variables=variables,
                    webhook_url=webhook_url,
                    webhook_secret=secret,
                    analysis_plan=analysis_plan,
                )
            except VapiError as exc:
                logger.error("Vapi %s call failed for %s: %s", call_type, to_phone, exc)
                await _record_call(
                    p["_id"], call_type, plan_date, d, status_="dispatch_failed", error=str(exc), attempt=attempt
                )
                return {"ok": False, "reason": str(exc), "driver": d}

        call_id = resp.get("call_id")
        logger.info("Vapi %s call started for %s (call_id=%s)", call_type, to_phone, call_id)
        await _record_call(
            p["_id"], call_type, plan_date, d,
            status_=resp.get("status") or "queued", call_id=call_id, attempt=attempt,
        )
        return {"ok": True, "call_id": call_id, "vapi": resp.get("raw"), "driver": d}

    results = list(await asyncio.gather(*[_call_one(d) for d in drivers]))
    calls_started = sum(1 for r in results if r.get("ok"))
    logger.info(
        "%s run complete for %s: %d/%d calls started",
        call_type.capitalize(), p.get("name"), calls_started, len(results),
    )
    return calls_started, results


async def _run_calls(request: Request, p: dict, call_type: str) -> CallRunOut:
    setup = await _get_vapi_setup(p["_id"])
    if not setup:
        raise HTTPException(status_code=400, detail="Vapi setup missing. Configure assistant IDs first.")

    await _ensure_routes_for_date(p, _date_ist().isoformat())
    calls_started, results = await _dispatch_calls(p, setup, call_type, _webhook_url(request))
    return CallRunOut(ok=True, calls_started=calls_started, results=results)


@api_router.post(
    "/vapi/calls/morning/run", response_model=CallRunOut, response_model_by_alias=False, tags=["vapi"]
)
async def vapi_run_morning_calls(request: Request, p=Depends(get_current_panchayat)):
    logger.info("Morning run triggered for Panchayat: %s (%s)", p.get("name"), p["_id"])
    return await _run_calls(request, p, "morning")


@api_router.post(
    "/vapi/calls/evening/run", response_model=CallRunOut, response_model_by_alias=False, tags=["vapi"]
)
async def vapi_run_evening_calls(request: Request, p=Depends(get_current_panchayat)):
    logger.info("Evening run triggered for Panchayat: %s (%s)", p.get("name"), p["_id"])
    return await _run_calls(request, p, "evening")


@api_router.get("/vapi/calls", response_model=List[CallRecordOut], response_model_by_alias=False, tags=["vapi"])
async def vapi_list_calls(limit: int = 20, p=Depends(get_current_panchayat)):
    limit = min(max(limit, 1), 200)
    return (
        await db.vapi_calls.find({"panchayat_id": p["_id"]})
        .sort("created_at", -1)
        .to_list(limit)
    )


# --- Webhook parsing helpers ---

_TOTAL_KEYS = ("total_waste_collected", "total_waste", "waste_collected", "total_waste_kg", "waste_total")
_WARDS_KEYS = ("wards_visited", "visited_wards", "wards", "ward_list", "wards_covered")


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _as_dict(value: Any) -> Dict[str, Any]:
    """Accept both {key: value} dicts and [{key, value}] lists."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        out: Dict[str, Any] = {}
        for item in value:
            if isinstance(item, dict) and "key" in item:
                out[str(item["key"])] = item.get("value")
        return out
    return {}


def _first_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        m = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
        if m:
            try:
                return float(m.group(0))
            except ValueError:
                return None
    return None


def _as_ward_list(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, dict):
        return [str(v).strip() for v in value.values() if str(v).strip()]
    if isinstance(value, str):
        parts = re.split(r"[,;/\n]|\bऔर\b|\band\b", value)
        return [x.strip(" .।") for x in parts if x.strip(" .।")]
    return []


def _harvest_evening_data(message: dict) -> Tuple[Optional[float], List[str]]:
    """Pull total waste + visited wards out of a Vapi end-of-call report.

    `analysis.structuredData` is the real source — it's what our per-call
    analysisPlan asks Vapi to extract. The other scopes are tolerated so a
    hand-configured assistant (or the manual evening-report endpoint) still
    works without matching our exact shape.
    """
    candidates: Dict[str, Any] = {}

    def _take(key: Any, value: Any) -> None:
        nk = _norm_key(key)
        if nk and nk not in candidates and value is not None:
            candidates[nk] = value

    analysis = message.get("analysis") if isinstance(message.get("analysis"), dict) else {}
    for scope in (analysis.get("structuredData"), analysis.get("structured_data")):
        if isinstance(scope, dict):
            for k, v in scope.items():
                _take(k, v)

    interesting = set(_TOTAL_KEYS) | set(_WARDS_KEYS)
    for scope in (message.get("call"), message, message.get("metadata")):
        if isinstance(scope, dict):
            for k, v in scope.items():
                if _norm_key(k) in interesting:
                    _take(k, v)

    total = None
    for key in _TOTAL_KEYS:
        if key in candidates:
            total = _first_number(candidates[key])
            if total is not None:
                break

    wards: List[str] = []
    for key in _WARDS_KEYS:
        if key in candidates:
            wards = _as_ward_list(candidates[key])
            if wards:
                break

    return total, wards


def _schedule_call_retry(record: dict) -> None:
    attempts = int(record.get("attempts") or 0)
    run_at = datetime.now(IST) + timedelta(minutes=VAPI_RETRY_DELAY_MIN)
    _scheduler.add_job(
        _retry_call,
        trigger="date",
        run_date=run_at,
        args=[record["_id"]],
        id=f"retry-{record['_id']}-{attempts + 1}",
        replace_existing=True,
        misfire_grace_time=600,
    )
    logger.info(
        "Call %s (%s, vehicle %s) unanswered — retry %d/%d scheduled at %s",
        record.get("call_id"), record.get("call_type"), record.get("vehicle_number"),
        attempts + 1, VAPI_RETRY_ATTEMPTS, run_at.strftime("%H:%M"),
    )


async def _retry_call(record_id: str) -> None:
    record = await db.vapi_calls.find_one({"_id": record_id})
    if not record:
        return
    if record.get("plan_date") != _date_ist().isoformat():
        return  # stale plan — don't call drivers about an old route
    p = await db.panchayats.find_one(
        {"_id": record["panchayat_id"]}, {"_id": 1, "name": 1, "lat": 1, "lon": 1}
    )
    setup = await _get_vapi_setup(record["panchayat_id"]) if p else None
    if not p or not setup:
        return
    try:
        webhook_url = _webhook_url(None)
    except RuntimeError:
        logger.warning("Retry skipped: PUBLIC_BACKEND_URL not configured")
        return
    try:
        await _dispatch_calls(
            p,
            setup,
            record.get("call_type") or "morning",
            webhook_url,
            attempt=int(record.get("attempts") or 0) + 1,
            only_vehicle=record.get("vehicle_number"),
        )
    except Exception:
        logger.exception("Retry dispatch failed for call record %s", record_id)


def _verify_vapi_webhook(request: Request, token: Optional[str]) -> None:
    """Accept the shared secret from either the X-Vapi-Secret header (sent
    because we set assistantOverrides.server.secret) or a ?token= query param
    (for a URL configured by hand in the Vapi dashboard)."""
    expected = _env("VAPI_WEBHOOK_SECRET")
    if not expected:
        return  # verification disabled
    header = (request.headers.get("x-vapi-secret") or "").strip()
    if header != expected and token != expected:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


@api_router.post("/vapi/webhook/call-event", tags=["vapi"])
async def vapi_call_event_webhook(request: Request, token: Optional[str] = None):
    """Server webhook receiver (Vapi → backend).

    Registered per call via assistantOverrides.server.url. Vapi wraps every
    event in a `message` object; we only act on `end-of-call-report`. Always
    stores the raw payload in `vapi_events`, updates the matching call record,
    schedules a retry when the driver never took the call, and — for evening
    calls — turns the extracted total + wards into ward-level logs.
    """
    _verify_vapi_webhook(request, token)

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {"payload": payload}

    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    event_type = str(message.get("type") or "").strip()
    call = message.get("call") if isinstance(message.get("call"), dict) else {}
    call_id = call.get("id") or message.get("callId") or payload.get("call_id")
    ended_reason = str(message.get("endedReason") or call.get("endedReason") or "").strip().lower()
    overrides = call.get("assistantOverrides") if isinstance(call.get("assistantOverrides"), dict) else {}
    prompt_vars = _as_dict(overrides.get("variableValues"))

    logger.info("Vapi webhook: type=%s call_id=%s endedReason=%s", event_type or "?", call_id, ended_reason or "-")
    await db.vapi_events.insert_one(
        {
            "_id": _uuid(),
            "received_at": _iso(_now_utc()),
            "call_id": call_id,
            "type": event_type,
            "ended_reason": ended_reason,
            "payload": payload,
        }
    )

    # Vapi sends status-update, transcript, speech-update etc. on the same URL.
    # Only the end-of-call report carries the analysis we need.
    if event_type and event_type != "end-of-call-report":
        return {"ok": True, "ignored": event_type}

    record = await db.vapi_calls.find_one({"call_id": call_id}) if call_id else None
    if record:
        artifact = message.get("artifact") if isinstance(message.get("artifact"), dict) else {}
        await db.vapi_calls.update_one(
            {"_id": record["_id"]},
            {
                "$set": {
                    "status": "completed" if ended_reason and ended_reason not in RETRYABLE_ENDED_REASONS
                    else (ended_reason or record.get("status")),
                    "ended_reason": ended_reason or None,
                    "duration": message.get("durationSeconds") or message.get("duration"),
                    "recording_url": (message.get("recordingUrl") or artifact.get("recordingUrl")),
                    "updated_at": _iso(_now_utc()),
                }
            },
        )
        if ended_reason in RETRYABLE_ENDED_REASONS and int(record.get("attempts") or 0) < VAPI_RETRY_ATTEMPTS:
            _schedule_call_retry(record)

    call_type = str(prompt_vars.get("call_type") or (record or {}).get("call_type") or "").strip()
    if call_type not in ("evening_logs", "evening"):
        return {"ok": True}

    # The driver never actually spoke — nothing to extract.
    if ended_reason in RETRYABLE_ENDED_REASONS:
        return {"ok": True, "note": f"no report: {ended_reason}"}

    if record and record.get("report_processed"):
        return {"ok": True, "note": "already processed"}

    total, wards_visited = _harvest_evening_data(message)
    customer = call.get("customer") if isinstance(call.get("customer"), dict) else {}
    vehicle_number = prompt_vars.get("vehicle_number") or (record or {}).get("vehicle_number")
    date_str = prompt_vars.get("date") or (record or {}).get("plan_date") or _date_ist().isoformat()
    driver_phone = (
        prompt_vars.get("driver_phone") or customer.get("number") or (record or {}).get("driver_phone")
    )

    if not (vehicle_number and total and wards_visited):
        missing = [
            name
            for name, val in (
                ("vehicle_number", vehicle_number),
                ("total_waste_collected", total),
                ("wards_visited", wards_visited),
            )
            if not val
        ]
        logger.warning(
            "Evening extraction incomplete for call %s. Missing: %s. The driver may not have given "
            "the numbers, or the assistant's analysisPlan returned nothing.", call_id, missing,
        )
        return {"ok": True, "note": f"missing fields: {missing}"}

    try:
        report = EveningReportIn(
            vehicle_number=str(vehicle_number),
            driver_phone=str(driver_phone) if driver_phone else None,
            date=str(date_str),
            total_waste_collected=float(total),
            wards_visited=[str(x) for x in wards_visited],
            final=True,
        )
        result = await _process_evening_report(report)
    except HTTPException as exc:
        # Never bounce provider webhooks on our own data errors; log and ack.
        logger.error("Evening report for call %s rejected: %s", call_id, exc.detail)
        return {"ok": True, "note": str(exc.detail)}
    except Exception:
        logger.exception("Evening report processing failed for call %s", call_id)
        return {"ok": True, "note": "processing failed"}

    if record:
        await db.vapi_calls.update_one(
            {"_id": record["_id"]}, {"$set": {"report_processed": True, "updated_at": _iso(_now_utc())}}
        )
    return {"ok": True, **result}


@api_router.post("/vapi/webhook/evening-report", tags=["vapi"])
async def vapi_evening_report(payload: EveningReportIn):
    # Intentionally unauthenticated so external automations can post reports.
    # Protect it in production (e.g. VAPI_WEBHOOK_SECRET on the call-event
    # endpoint, or a reverse-proxy rule here).
    return await _process_evening_report(payload)


async def _process_evening_report(payload: EveningReportIn) -> dict:
    """Split a vehicle's reported daily total into ward-level logs.

    Method A (proportional allocation): the total is distributed across the
    visited wards using the predicted demand stored in the route plan as
    weights, then next-day optimization is re-run so tomorrow's routes use
    the fresh data.
    """
    logger.info(
        "Evening report: vehicle=%s date=%s total=%.1f",
        payload.vehicle_number, payload.date, payload.total_waste_collected,
    )

    route = await db.routes.find_one({"plan_date": payload.date, "vehicle_number": payload.vehicle_number})
    if not route:
        logger.error(
            "Route not found for vehicle %s on %s — was optimization run for this date?",
            payload.vehicle_number, payload.date,
        )
        raise HTTPException(status_code=404, detail="Route not found for vehicle/date")

    pid = route["panchayat_id"]

    # Map wards_visited (ids or names) to ward ids
    wards_all = await db.wards.find({"panchayat_id": pid}).to_list(10000)
    by_id = {w["_id"]: w for w in wards_all}
    by_name = {w["name"].strip().lower(): w for w in wards_all}

    visited_ids: List[str] = []
    for token in payload.wards_visited:
        t = str(token).strip()
        if t in by_id:
            visited_ids.append(t)
            continue
        w = by_name.get(t.lower())
        if not w and len(t) >= 3:
            # Voice transcription is fuzzy — accept containment either way.
            for name, cand in by_name.items():
                if t.lower() in name or name in t.lower():
                    w = cand
                    break
        if w:
            visited_ids.append(w["_id"])

    visited_ids = list(dict.fromkeys(visited_ids))
    if not visited_ids:
        logger.error("No valid wards matched for Panchayat %s. Inputs: %s", pid, payload.wards_visited)
        raise HTTPException(status_code=400, detail="No valid wards_visited")

    # Proportional allocation weighted by the route plan's predicted demand
    route_wards = {w.get("ward_id"): float(w.get("predicted_waste") or 0.0) for w in route.get("wards", [])}
    weights = [max(0.0, route_wards.get(wid, 0.0)) for wid in visited_ids]
    total_weight = float(sum(weights))
    if total_weight <= 0:
        weights = [1.0] * len(visited_ids)
        total_weight = float(len(visited_ids))

    vehicle = await db.vehicles.find_one({"panchayat_id": pid, "vehicle_number": payload.vehicle_number})
    vehicle_id = vehicle["_id"] if vehicle else route.get("vehicle_id")

    now_iso = _iso(_now_utc())
    docs = [
        {
            "_id": _uuid(),
            "panchayat_id": pid,
            "ward_id": wid,
            "vehicle_id": vehicle_id,
            "vehicle_number": payload.vehicle_number,
            "waste_collected": float(payload.total_waste_collected) * (float(wgt) / total_weight),
            "log_date": payload.date,
            "source": "vapi",
            "created_at": now_iso,
        }
        for wid, wgt in zip(visited_ids, weights)
    ]
    await db.logs.insert_many(docs)
    logger.info("Inserted %d ward logs for %s on %s", len(docs), payload.vehicle_number, payload.date)

    # Fresh data in — regenerate tomorrow's plan
    if payload.final:
        p_doc = await db.panchayats.find_one({"_id": pid}, {"_id": 1, "name": 1, "lat": 1, "lon": 1})
        if p_doc:
            tomorrow = datetime.fromisoformat(payload.date).date() + timedelta(days=1)
            try:
                created = await generate_route_plans(p_doc, tomorrow)
                logger.info("Regenerated %d route plans for %s", created, tomorrow.isoformat())
            except HTTPException:
                pass  # no wards/vehicles — nothing to plan

    return {"ok": True, "inserted_logs": len(docs)}


# --- Scheduler ---
_scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")
# (panchayat_id, call_type) -> "YYYY-MM-DD HH:MM" last fired, so a minute
# tick never double-dials the same batch.
_fired: Dict[Tuple[str, str], str] = {}


async def _run_scheduled_calls(p: dict, call_type: str) -> None:
    try:
        setup = await _get_vapi_setup(p["_id"])
        if not setup:
            return  # Vapi not configured for this Panchayat
        await _ensure_routes_for_date(p, _date_ist().isoformat())
        calls_started, _ = await _dispatch_calls(p, setup, call_type, _webhook_url(None))
        logger.info("Scheduled %s calls for %s: %d started", call_type, p.get("name"), calls_started)
    except Exception:
        logger.exception("Scheduled %s calls failed for Panchayat %s", call_type, p.get("_id"))


async def _tick() -> None:
    # Scheduled calls need a reachable webhook; skip silently until configured.
    if not _env("PUBLIC_BACKEND_URL"):
        return

    now_ist = datetime.now(IST)
    hhmm = now_ist.strftime("%H:%M")
    stamp = f"{now_ist.date().isoformat()} {hhmm}"

    settings_docs = await db.settings.find(
        {}, {"_id": 0, "panchayat_id": 1, "morning_call_time_ist": 1, "evening_call_time_ist": 1}
    ).to_list(100000)
    by_pid = {d.get("panchayat_id"): d for d in settings_docs}

    panchayats = await db.panchayats.find({}, {"_id": 1, "name": 1, "lat": 1, "lon": 1}).to_list(100000)
    for p in panchayats:
        s = by_pid.get(p["_id"], {})
        morning = s.get("morning_call_time_ist") or DEFAULT_MORNING_TIME
        evening = s.get("evening_call_time_ist") or DEFAULT_EVENING_TIME

        if hhmm == morning and _fired.get((p["_id"], "morning")) != stamp:
            _fired[(p["_id"], "morning")] = stamp
            await _run_scheduled_calls(p, "morning")

        if hhmm == evening and _fired.get((p["_id"], "evening")) != stamp:
            _fired[(p["_id"], "evening")] = stamp
            await _run_scheduled_calls(p, "evening")


def _schedule_jobs() -> None:
    # A minute tick with exact HH:MM matching — simple and robust in a
    # container (no OS cron needed).
    _scheduler.add_job(
        _tick, trigger="interval", minutes=1, id="tick", replace_existing=True,
        coalesce=True, max_instances=1,
    )


# include router + middleware
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=_env("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)
