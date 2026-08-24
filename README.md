# 🚛 Swachh Gaon 2.0

**Predict tomorrow's waste. Optimize routes today.**

Swachh Gaon ("Clean Village") is an end-to-end rural waste-collection platform for **Gram Panchayats** (village councils). It forecasts how much waste each ward will generate the next day using machine learning, automatically plans the most efficient collection routes across the available vehicles, and calls drivers over the phone in Hindi — a morning briefing to hand out routes and an evening call to collect the day's totals — using an AI voice agent (**Vapi AI**). The collected numbers feed straight back into the model, so predictions get sharper every day.

---

## Table of Contents

- [What It Does](#what-it-does)
- [How It Works](#how-it-works)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Setup & Installation](#setup--installation)
- [Environment Variables](#environment-variables)
- [Running the App](#running-the-app)
- [Vapi AI Voice Integration](#vapi-ai-voice-integration)
- [API Reference](#api-reference)
- [Data Model](#data-model)
- [User Journey](#user-journey)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Security Notes](#security-notes)

---

## What It Does

A Panchayat operator signs up, adds their **wards** (collection zones) and **vehicles/drivers**, and records daily **waste logs**. From there the platform:

- **Predicts next-day waste per ward** with a trained ML model (falls back to historical averages when data is thin).
- **Auto-generates optimized route plans** — it spreads wards across every available vehicle, minimizes round trips and wasted capacity, and orders each route by nearest-neighbour geography.
- **Places automated phone calls to drivers** via a Vapi AI voice assistant: a **morning call** reads out each driver's route and round-trip count, and an **evening call** collects the total waste they picked up. Unanswered calls are **retried automatically**, and every call's status is visible on the dashboard.
- **Closes the loop automatically** — evening totals are split back into ward-level logs (proportional to predicted demand) and stored, improving the next forecast.
- **Runs on a schedule** — a built-in scheduler fires the morning/evening calls at the times each Panchayat configures (default 06:00 and 19:00 IST).

Geocoding of addresses (Panchayat + wards) is done for free via OpenStreetMap Nominatim — no maps API key required.

> **Cost note:** everything except the phone minutes is free. Vapi gives new accounts **$10 credit + ~60 free minutes** (plenty to build and demo), then charges ~$0.15–0.36/min all-in. A **free Vapi number cannot call +91 India** — see [Vapi AI Voice Integration](#vapi-ai-voice-integration).

---

## How It Works

The system is a three-tier application: a **React SPA**, a **FastAPI** backend, and **MongoDB** for storage, with **Vapi AI** as an external voice-calling service.

```
                          ┌──────────────────────────────┐
                          │   React SPA (frontend)        │
                          │   Dashboard · Wards · Vehicles│
                          └───────────────┬──────────────┘
                                          │  REST /api/* (JWT Bearer)
                                          ▼
   ┌───────────────────────────────────────────────────────────────────┐
   │                     FastAPI backend (server.py)                    │
   │                                                                    │
   │  Auth (JWT)   ML Forecast          Route Optimizer    Scheduler    │
   │  ──────────   ─────────────        ────────────────   ──────────   │
   │  bcrypt +     RandomForest +       greedy vehicle      APScheduler  │
   │  HS256 JWT    GridSearchCV         allocation +        (per-minute  │
   │               (per-ward, next      nearest-neighbour   IST check)   │
   │               day, in a worker     routing             + call       │
   │               thread)                                  retries)     │
   └───────┬───────────────────────────────────────────────┬───────────┘
           │  Motor (async)                                 │  HTTPS
           ▼                                                ▼
   ┌───────────────┐                            ┌────────────────────────┐
   │   MongoDB     │                            │        Vapi AI         │
   │ panchayats,   │◀── end-of-call-report ─────│  Morning + Evening     │
   │ wards, logs,  │    (structuredData:        │  Hindi voice           │
   │ routes,       │     total + wards,         │  assistants            │
   │ vapi_*        │     endedReason)           │  → call drivers        │
   └───────────────┘                            └────────────────────────┘
```

### 1. Forecasting (the ML)

For each ward, the backend pulls historical waste logs and builds time-series features: **day of week**, **lag-1** (yesterday), **lag-7** (same day last week), and a **7-day rolling mean**. It trains a `RandomForestRegressor` per ward, tuned with `GridSearchCV` over a `TimeSeriesSplit` (so validation never leaks future data), running in a worker thread so the API stays responsive. If a ward has fewer than ~10 usable records, it gracefully falls back to the average of the last 14 days. Output: a predicted kg of waste per ward for the target date. *(See `train_and_predict_next_day` in `backend/server.py`.)*

### 2. Route Optimization

Given the ward predictions plus each vehicle's capacity, `allocate_vehicles` does a greedy assignment:

1. **Seed** — every vehicle gets at least one ward (so no driver sits idle).
2. **Distribute** — remaining wards go to whichever vehicle adds the fewest extra round trips and leaves the least unused capacity, keeping loads balanced.
3. **Order** — each vehicle's wards are sequenced with a nearest-neighbour heuristic using **haversine distance** from the Panchayat center.

The result is one route plan per vehicle: assigned wards, round-trip count, predicted total, and a visiting order. Plans are stored in the `routes` collection keyed by date.

### 3. Voice Calls (Vapi AI)

When a morning run triggers (manually from the dashboard or on schedule), the backend creates a phone call per driver through Vapi's `POST /call` API, passing route details as **`assistantOverrides.variableValues`** (`{{vehicle_number}}`, `{{route_text}}`, …) that the Hindi assistant reads aloud. Calls are dispatched concurrently, and each one carries its own webhook URL (`assistantOverrides.server`) — so no dashboard wiring is needed.

In the evening, a second assistant asks the driver for the **total waste collected** and **wards visited**. The backend attaches an **`analysisPlan`** to that call, so Vapi extracts the answer into structured JSON automatically — nothing to configure in the Vapi dashboard. When the call ends, Vapi posts an `end-of-call-report` to `POST /api/vapi/webhook/call-event`; the backend distributes the total into ward-level logs (proportional allocation), records the outcome, and re-runs optimization for the next day. Drivers who didn't pick up (`customer-did-not-answer`, `customer-busy`, `voicemail`) are retried automatically (default: one retry after 10 minutes).

### 4. Scheduling

An `APScheduler` job ticks **every minute**, compares the current IST time against each Panchayat's configured `morning_call_time_ist` / `evening_call_time_ist`, and fires the matching call batch (with a double-fire guard). Scheduled calls require `PUBLIC_BACKEND_URL` to be set so Vapi can reach the webhook.

---

## Tech Stack

### Frontend
| Area | Technology |
|------|-----------|
| Framework | **React 19** (Create React App + **CRACO**) |
| Routing | react-router-dom v7 |
| Styling | **Tailwind CSS 3** + `tailwindcss-animate` |
| UI components | **shadcn/ui** (Radix UI primitives), lucide-react icons, sonner toasts |
| Forms & validation | react-hook-form + zod |
| HTTP | axios (with JWT interceptor) |
| Package manager | **Yarn** |

### Backend
| Area | Technology |
|------|-----------|
| Framework | **FastAPI 0.110** on **Uvicorn** |
| Database driver | **Motor** (async MongoDB) + PyMongo |
| Validation | **Pydantic v2** |
| Auth | JWT (HS256, via python-jose / PyJWT) + bcrypt/passlib password hashing |
| Machine learning | **scikit-learn** (`RandomForestRegressor`, `GridSearchCV`, `TimeSeriesSplit`), pandas, numpy |
| Scheduling | **APScheduler** (`AsyncIOScheduler`) |
| Voice calls | **Vapi AI** REST API via httpx (`vapi_client.py`) |
| Geocoding | OpenStreetMap **Nominatim** (no key) |

### Infrastructure
- **MongoDB** (local or Atlas)
- **ngrok** (or any public tunnel) for exposing the webhook during local development
- **Twilio** number imported into Vapi (only if calling real +91 drivers)

---

## Project Structure

```
Smart Panchayat/
├── backend/
│   ├── server.py              # FastAPI app: routes, models, ML, optimizer, scheduler
│   ├── vapi_client.py         # Async wrapper around Vapi POST /call
│   ├── vapi_prompts.md        # Ready-to-paste Hindi assistant prompts
│   ├── requirements.txt       # Python dependencies
│   ├── .env.example           # Backend config template
│   └── .env                   # Backend config (NOT committed)
├── frontend/
│   ├── src/
│   │   ├── App.js             # Routes
│   │   ├── api/client.js      # axios client + JWT interceptor
│   │   ├── context/auth.jsx   # Auth context/provider
│   │   ├── components/        # AppShell, ProtectedRoute, ui/ (shadcn components)
│   │   └── pages/             # Home, Login, Signup(+Wards/Vehicles), Dashboard, Edit*
│   ├── package.json
│   ├── craco.config.js        # CRACO overrides (@ alias, etc.)
│   ├── tailwind.config.js
│   └── .env                   # REACT_APP_BACKEND_URL (NOT committed)
├── tests/ · backend_test.py · test_reports/   # Test suite & reports
├── RUN_IN_VSCODE.md           # Local run guide
├── VAPI_INTEGRATION.md        # Detailed Vapi setup guide (incl. cost/number limits)
└── README.md                  # (this file)
```

---

## Prerequisites

Install these before you start:

- **Python 3.11+**
- **Node.js 18+** (20 recommended)
- **Yarn** (`npm install -g yarn`)
- **MongoDB** — local install or a free **MongoDB Atlas** cluster
- *(For voice calls)* a **Vapi AI** account + private API key + a phone number, and **ngrok** for local webhook access

---

## Setup & Installation

### Backend

```bash
cd backend

# Create & activate a virtual environment
python -m venv .venv
source .venv/bin/activate          # macOS/Linux
# .\.venv\Scripts\Activate.ps1     # Windows PowerShell

# Install dependencies
pip install -r requirements.txt
```

Create `backend/.env` from `backend/.env.example` (see [Environment Variables](#environment-variables)).

### Frontend

```bash
cd ../frontend
yarn                                # install dependencies
```

Create `frontend/.env`:

```env
REACT_APP_BACKEND_URL=http://localhost:8001
```

---

## Environment Variables

### `backend/.env`

Copy `backend/.env.example` to `backend/.env`. It lists **every** variable
below, active and commented — a **blank value means "use the default"**, so the
app boots as-is and you only fill in what you need (realistically:
`VAPI_API_KEY`, `VAPI_PHONE_NUMBER_ID`, and `PUBLIC_BACKEND_URL`).

| Variable | Required | Default if blank | Description |
|----------|:--------:|------------------|-------------|
| `MONGO_URL` | ✅ | — (startup error) | MongoDB connection string, e.g. `mongodb://localhost:27017` |
| `DB_NAME` | ⬜ | `swachh_gaon` | Database name |
| `CORS_ORIGINS` | ⬜ | `*` | Comma-separated allowed origins; set your real origin in production |
| `JWT_SECRET` | ⬜ | `dev-secret-change` | Secret for signing tokens — **set this in production** |
| `JWT_TTL_MIN` | ⬜ | `10080` (7 days) | Token lifetime in minutes |
| `VAPI_API_KEY` | ⬜* | — (calls fail) | Vapi **private** API key (*required for voice calls) |
| `VAPI_API_BASE` | ⬜ | `https://api.vapi.ai` | Only change if Vapi tells you to |
| `VAPI_PHONE_NUMBER_ID` | ⬜* | — (calls fail) | UUID of the Vapi/imported number to call FROM (not the `+91...` number). Can be set per-Panchayat in the dashboard instead |
| `VAPI_WEBHOOK_SECRET` | ⬜ | no verification | Shared secret; sent per call and returned as `X-Vapi-Secret` (recommended) |
| `VAPI_RETRY_ATTEMPTS` | ⬜ | `1` | Auto-retry count for unanswered calls (`0` disables) |
| `VAPI_RETRY_DELAY_MIN` | ⬜ | `10` | Minutes before a retry |
| `PUBLIC_BACKEND_URL` | ⬜* | derived from request | Public HTTPS base URL for webhooks (e.g. ngrok URL). **Required for scheduled calls + webhook delivery.** |

> ⚠️ Keep the Vapi private API key **only** in the backend — never expose it to the frontend.

### `frontend/.env`

| Variable | Required | Description |
|----------|:--------:|-------------|
| `REACT_APP_BACKEND_URL` | ✅ | Backend base URL, e.g. `http://localhost:8001` |

---

## Running the App

Open two terminals.

**Terminal 1 — backend:**

```bash
cd backend
source .venv/bin/activate
uvicorn server:app --reload --host 0.0.0.0 --port 8001
```

- API root: `http://localhost:8001/api/`
- Interactive docs (Swagger): `http://localhost:8001/docs`

**Terminal 2 — frontend:**

```bash
cd frontend
yarn start
```

- App: **http://localhost:3000/home**

Create a Panchayat account, add wards and vehicles, log some waste, then hit **Run optimization** on the dashboard to see route plans.

---

## Vapi AI Voice Integration

Voice calling is optional but is the product's headline feature. Full step-by-step instructions live in **[`VAPI_INTEGRATION.md`](./VAPI_INTEGRATION.md)**; the short version:

> ### ⚠️ About "free"
> - New Vapi accounts get **$10 credit + ~60 free minutes** — enough to build and demo the whole flow. There is **no ongoing free tier** (~$0.15–0.36/min after).
> - A **free Vapi phone number is US-only and cannot make international calls** — it **cannot dial +91 drivers**. To call real Indian drivers you must **import a Twilio number** into Vapi (paid, ~$1/mo + per-minute).

1. **Expose the backend publicly** (Vapi must reach your webhook). Locally:
   ```bash
   ngrok http 8001
   ```
   Put the HTTPS URL into `PUBLIC_BACKEND_URL` and restart the backend.
2. **Get a phone number** in Vapi — a free US number for testing, or an imported Twilio number to call +91 drivers. Copy its **ID** (a UUID).
3. **Create two Vapi assistants** (Morning + Evening) using the ready-made Hindi prompts in **`backend/vapi_prompts.md`**, with the transcriber language set to Hindi (`hi`).
4. In the app: **Dashboard → Vapi AI Setup**, paste the Morning assistant ID, Evening assistant ID, and the Phone number ID, then **Save**.
5. Test with **"Run morning calls now"** / **"Run evening calls now"** and watch the **Call Activity** card.

**Call data flow:** the backend sends route details as `assistantOverrides.variableValues`, its own webhook URL as `assistantOverrides.server`, and (for evening calls) a structured-data `analysisPlan`. Vapi extracts `total_waste_collected` + `wards_visited` from the transcript and posts the `end-of-call-report` back; the backend stores raw events in `vapi_events`, splits the total into ward-level `logs`, and triggers next-day optimization. The webhook is idempotent per call, and unanswered drivers get an automatic retry.

> Driver phone numbers must be stored in **E.164** format (`+91...`). Set `VAPI_WEBHOOK_SECRET` before production.

---

## API Reference

All routes are prefixed with `/api`. Protected routes require an `Authorization: Bearer <token>` header (obtained from signup/login).

### Auth
| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/auth/signup` | Create Panchayat account (geocodes address) → returns JWT |
| POST | `/api/auth/login` | Log in → returns JWT |
| GET | `/api/auth/me` | Current Panchayat profile |

### Panchayat
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/panchayat` | Get Panchayat details |
| PUT | `/api/panchayat` | Update name/address (re-geocodes) |

### Wards
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/wards` | List wards |
| POST | `/api/wards` | Create a ward |
| POST | `/api/wards/bulk` | Create multiple wards |
| PUT | `/api/wards/{ward_id}` | Update a ward |
| DELETE | `/api/wards/{ward_id}` | Delete a ward |

### Vehicles
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/vehicles` | List vehicles/drivers |
| POST | `/api/vehicles` | Create a vehicle |
| POST | `/api/vehicles/bulk` | Create multiple vehicles |
| PUT | `/api/vehicles/{vehicle_id}` | Update a vehicle |
| DELETE | `/api/vehicles/{vehicle_id}` | Delete a vehicle |

### Logs & Optimization
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/logs` | List waste logs (`?limit=`) |
| POST | `/api/logs` | Add a waste log |
| POST | `/api/optimization/run` | Predict + generate route plans (`?for_date=YYYY-MM-DD`, defaults to tomorrow IST) |
| GET | `/api/routes` | Get route plans (`?date=YYYY-MM-DD`) |

### Settings & Vapi
| Method | Path | Description |
|--------|------|-------------|
| GET / PUT | `/api/settings/call-schedule` | Get/set morning & evening call times (IST) |
| GET / PUT | `/api/vapi/setup` | Get/set Vapi assistant IDs + phone number ID |
| GET | `/api/vapi/morning/payload` | Preview morning call payload |
| GET | `/api/vapi/evening/payload` | Preview evening call payload |
| POST | `/api/vapi/calls/morning/run` | Trigger morning calls now |
| POST | `/api/vapi/calls/evening/run` | Trigger evening calls now |
| GET | `/api/vapi/calls` | Recent call records with live status (`?limit=`) |
| POST | `/api/vapi/webhook/call-event` | Vapi → backend server webhook (`X-Vapi-Secret` or `?token=` verified) |
| POST | `/api/vapi/webhook/evening-report` | Structured evening report (fallback/manual) |

> Explore and try all endpoints live at `http://localhost:8001/docs`.

---

## Data Model

MongoDB collections (documents use UUID string `_id`s):

| Collection | Holds |
|------------|-------|
| `panchayats` | Accounts: email, hashed password, name, address, lat/lon |
| `wards` | Collection zones: name, address, lat/lon, `panchayat_id` |
| `vehicles` | Vehicles + drivers: driver name/phone, vehicle number, capacity |
| `logs` | Waste records: ward, vehicle, kg collected, date, `source` (`manual`/`vapi`) |
| `routes` | Generated route plans: per-vehicle wards, round trips, predicted total, order |
| `settings` | Per-Panchayat call schedule (morning/evening IST times) |
| `vapi_settings` | Per-Panchayat Vapi assistant IDs + phone number ID |
| `vapi_calls` | One record per call attempt: call_id, type, vehicle, status, endedReason, retries, report_processed |
| `vapi_events` | Raw webhook payloads received from Vapi |

Everything is scoped by `panchayat_id`, so each Panchayat only sees its own data (enforced via the JWT). Startup creates the needed indexes automatically.

---

## User Journey

1. **Sign up** as a Panchayat (`/signup`) → guided steps to add **wards** (`/signup/wards`) and **vehicles/drivers** (`/signup/vehicle`). Addresses are geocoded automatically.
2. **Dashboard** (`/dashboard`) — view wards, vehicles, and logs; edit them at `/dashboard/wards` and `/dashboard/vehicle`.
3. **Log waste** as it's collected (manually, or automatically via evening calls).
4. **Run optimization** → the ML model predicts tomorrow's waste and generates per-vehicle route plans.
5. **Configure Vapi** and call schedule → drivers get automated morning route briefings and evening log-collection calls, with statuses in the Call Activity card.
6. **Loop** — evening totals become new logs, sharpening the next forecast.

---

## Testing

A backend test suite is included:

```bash
# From the repo root, with the backend virtualenv active
python backend_test.py
```

Additional tests live in `tests/`, and JSON run reports are saved under `test_reports/`.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `VAPI_API_KEY is not configured` on calls | Set the **private** key in `backend/.env` and restart the backend |
| `Vapi phone number ID missing` | Add it in Dashboard → Vapi AI Setup, or set `VAPI_PHONE_NUMBER_ID` |
| Can't call +91 drivers | A free Vapi number is US-only and can't dial internationally — import a Twilio number (see `VAPI_INTEGRATION.md` §2b) |
| Scheduled calls don't fire | `PUBLIC_BACKEND_URL` must be set to a reachable HTTPS URL |
| Webhook never arrives | Backend must be publicly reachable (use ngrok locally); if it still doesn't fire, set the Server URL on the assistant (`VAPI_INTEGRATION.md` §6) |
| "missing fields" warning after evening calls | The driver never stated a total/ward list, or the assistant skipped the confirmation step — check the transcript in `vapi_events` |
| "Please add wards and vehicles first" | Optimization needs at least one ward **and** one vehicle |
| Predictions look flat | The model falls back to averages until a ward has ~10+ logs — add more history |
| CORS errors in browser | Set `CORS_ORIGINS=*` (dev) and confirm `REACT_APP_BACKEND_URL` matches the backend |
| `MONGO_URL is not set` on start | `backend/.env` is missing — copy `backend/.env.example` to `backend/.env` before running uvicorn |

---

## Security Notes

- Set a strong `JWT_SECRET` in production (the default is a placeholder).
- Keep `VAPI_API_KEY` backend-only; never ship it to the frontend.
- Set `VAPI_WEBHOOK_SECRET` so webhook deliveries are verified (`X-Vapi-Secret`).
- Restrict `CORS_ORIGINS` to your real frontend origin in production.
- Only call drivers who have consented — automated calls to unconsented numbers breach telecom rules (TCPA in the US, DLT/TRAI norms in India).
- `.env` files are git-ignored — don't commit secrets.

---

*Swachh Gaon 2.0 — cleaner villages through better data.*
