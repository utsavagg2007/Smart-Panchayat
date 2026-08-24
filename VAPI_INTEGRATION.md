# Swachh Gaon — Vapi AI Integration (Detailed)

This guide explains **exactly** how to connect Vapi AI to Swachh Gaon so
drivers get an automated **morning route briefing** and an **evening
log-collection** call in Hindi.

Design choices:
- Hindi assistants
- Driver phone numbers stored in **E.164** format (`+91...`)
- Calls **auto-scheduled** using the times set on the Dashboard (plus manual test buttons)
- Webhook + extraction schema sent **per call** (`assistantOverrides`) — no
  dashboard wiring needed
- Shared-secret webhook verification (`VAPI_WEBHOOK_SECRET` → `X-Vapi-Secret`)

> Keep your Vapi **private** API key only in the backend `.env`. Never put it
> in the frontend.

---

## ⚠️ 0) Read this first: what "free" actually covers

| What | Reality |
|------|---------|
| **Free Vapi phone number** | ✅ Free, up to 10 per account — **but US-only, and it cannot make international calls.** It **cannot dial +91 Indian drivers.** |
| **Calling Indian drivers (+91)** | ❌ Not possible on a free Vapi number. You must **import a Twilio (or Telnyx/Vonage) number** into Vapi — that number is paid (~$1/mo + per-minute to India). |
| **Free credits** | ✅ New accounts get **$10 credit + ~60 free minutes**. Enough to build and demo the whole flow. |
| **After free credits** | Vapi charges **$0.05/min** platform fee, plus your own LLM + voice + transcription + telephony costs (realistically **~$0.15–0.36/min** all-in). There is **no ongoing free tier.** |

**What this means for Swachh Gaon:**
- You *can* build, test, and demo the entire system for free — a free US Vapi
  number can call a US test number, and the $10/60 minutes cover development.
- To call **real +91 drivers**, import a Twilio number (§2b). Budget roughly
  ₹15–30 per driver per day for two ~2-minute calls.
- Everything else in the app (ML forecasting, routing, dashboard, scheduler)
  is free and unlimited — only the phone minutes cost money.

If your drivers are reachable on WhatsApp/SMS instead, that would be far
cheaper than voice — but the current app is built around voice calls.

---

## 1) What is already implemented in the app

### Backend (FastAPI)
1) **Vapi setup storage** (per Panchayat)
   - `GET /api/vapi/setup`
   - `PUT /api/vapi/setup` (assistant IDs + phone number ID)

2) **Call triggers**
   - `POST /api/vapi/calls/morning/run` — briefs every driver on today's route
   - `POST /api/vapi/calls/evening/run` — collects today's totals from every driver
   - Calls are dispatched **concurrently**, every attempt is tracked in
     `vapi_calls`, and unanswered calls are **retried automatically**
     (default: 1 retry after 10 minutes).

3) **Webhook receiver** (Vapi → backend)
   - `POST /api/vapi/webhook/call-event`
   - Stores every raw payload in `vapi_events`, ignores non-final events,
     updates call status/`endedReason`, extracts the driver's report, splits
     the total into ward-level logs, and re-runs next-day optimization.
   - `POST /api/vapi/webhook/evening-report` — structured fallback for
     manual/external reports.

4) **Scheduler**
   - Ticks every minute in IST and fires the morning/evening batch when the
     current time matches each Panchayat's saved schedule
     (defaults `06:00` / `19:00`).

### Frontend (Dashboard)
- **Vapi AI Setup** card: morning/evening assistant IDs, phone number ID,
  Save, and "Test: Run morning/evening calls now" buttons.
- **Call Activity** card: the latest calls with live status and retry attempts.

---

## 2) Get a Vapi account, API key, and phone number

1. Sign up at [vapi.ai](https://vapi.ai) → you get **$10 credit + ~60 free minutes**.
2. **Dashboard → Settings → API Keys** → copy the **private** key (not public).

### 2a) Free Vapi number — testing only
**Dashboard → Phone Numbers → Create Free Number.** US number, free, but
**cannot call India**. Use it to test the flow against a US number.

### 2b) Import a Twilio number — required to call +91 drivers
1. Create a [Twilio](https://twilio.com) account and buy a number
   (a **US** Twilio number can call India; an **Indian** number needs local
   KYC/regulatory paperwork and a registered address).
2. Enable international permissions for **India** in Twilio:
   *Voice → Settings → Geo Permissions* → tick India.
3. In Vapi: **Phone Numbers → Import** → paste your Twilio Account SID, Auth
   Token, and the number.
4. Copy the **phone number ID** (a UUID) that Vapi shows for it.

> Consent matters: only call drivers who work for the Panchayat and know they
> will receive these calls. Automated calls to people who haven't consented
> violate telecom rules (and India's DLT/TRAI framework for commercial calls).

---

## 3) Create the two assistants (Morning + Evening)

Create two **assistants** in the Vapi dashboard using the ready-made Hindi
prompts in **`backend/vapi_prompts.md`**:

- **A) Morning assistant** — reads the route + round trips (uses
  `{{vehicle_number}}`, `{{round_trips}}`, `{{route_text}}` variables).
- **B) Evening assistant** — asks for total waste + wards visited.

For both: set the **transcriber language to Hindi (`hi`)** and pick a
Hindi-capable voice. Note each assistant's **ID** from its dashboard page.

**No extractor configuration needed** — the backend sends the structured-data
schema with every evening call (see `EVENING_ANALYSIS_PLAN` in
`backend/server.py`).

---

## 4) Configure the backend `.env`

`backend/.env` already lists every variable, active and ready to fill in. A
blank value means "use the default", so only fill in what you need:

```env
# Vapi dashboard → Settings → API Keys (the PRIVATE key)
VAPI_API_KEY="your-private-key"

# Vapi dashboard → Phone Numbers → the number's ID (a UUID, not +91...)
VAPI_PHONE_NUMBER_ID="c7f8a2e1-...."

# Public HTTPS URL of the backend — REQUIRED for webhooks + scheduled calls.
PUBLIC_BACKEND_URL="https://a1b2-49-36-12-34.ngrok-free.app"

# Recommended: shared secret verified on every webhook delivery.
VAPI_WEBHOOK_SECRET="8f3a9c2e7b14"

# Retry tuning (0 attempts disables retries)
VAPI_RETRY_ATTEMPTS="1"
VAPI_RETRY_DELAY_MIN="10"
```

Locally, expose the backend with ngrok and restart it afterwards:

```bash
ngrok http 8001
```

---

## 5) Configure inside the app

Dashboard → **Vapi AI Setup**:
1. Paste the **Morning assistant ID**
2. Paste the **Evening assistant ID**
3. Paste the **Phone number ID** (overrides `VAPI_PHONE_NUMBER_ID` for this Panchayat)
4. **Save Vapi setup**

Then set the **Call Schedule (IST)** card to the times you want the automated
calls to fire.

---

## 6) How data is passed to the assistants

When creating a call the backend sends:

```jsonc
POST https://api.vapi.ai/call
{
  "assistantId": "...",
  "phoneNumberId": "...",
  "customer": { "number": "+919876543210", "name": "Ramesh" },
  "assistantOverrides": {
    "variableValues": { "vehicle_number": "MH12AB0001", "route_text": "Ward A → Ward B", ... },
    "server": { "url": "https://<ngrok>/api/vapi/webhook/call-event", "secret": "..." },
    "analysisPlan": { "structuredDataSchema": { ... } }   // evening only
  }
}
```

Variables are readable in prompts as `{{variable}}`:

**Morning:** `panchayat_name`, `plan_date`, `vehicle_number`, `driver_name`,
`round_trips`, `route_text`.
**Evening:** `panchayat_name`, `date`, `vehicle_number`, `driver_name`,
`wards_expected`.

> **If webhooks never arrive:** Vapi resolves the server URL with the
> precedence `assistant.server.url` → `phoneNumber.serverUrl` →
> `org.serverUrl`. The per-call override normally wins, but if you see calls
> complete with no webhook, set the Server URL directly on **both assistants**
> (and/or org-level) to
> `{PUBLIC_BACKEND_URL}/api/vapi/webhook/call-event?token={VAPI_WEBHOOK_SECRET}`.

---

## 7) How evening data becomes ward-wise logs

1. The backend's `analysisPlan` asks Vapi to extract
   `total_waste_collected` (number) and `wards_visited` (array of ward names).
2. Vapi POSTs the `end-of-call-report` with that data at
   `message.analysis.structuredData`.
3. The backend matches the route plan (vehicle + date), splits the total
   across the visited wards using **Method A (proportional allocation)**
   weighted by each ward's predicted demand, inserts `logs` with
   `source="vapi"`, and regenerates tomorrow's route plans.

Duplicate deliveries are ignored (idempotent per `call_id`), non-final events
(`status-update`, `transcript`, …) are stored and skipped, and ward names are
matched case-insensitively with light fuzziness for transcription noise.

---

## 8) Automatic retries

If the report says `customer-did-not-answer`, `customer-busy`, `voicemail`, or
a provider connection failure, the backend schedules **one retry**
(configurable) after `VAPI_RETRY_DELAY_MIN` minutes — only for the affected
driver, and only while the plan date is still today. Watch it in the
Dashboard's **Call Activity** card.

---

## 9) End-to-end checklist

1) Driver phones saved as E.164 (`+91...`) ✔
2) `VAPI_API_KEY` (private) + `VAPI_PHONE_NUMBER_ID` + `PUBLIC_BACKEND_URL` set, backend restarted ✔
3) Twilio number imported into Vapi if calling real +91 drivers ✔
4) Two assistants created from `backend/vapi_prompts.md`, Hindi transcriber + voice ✔
5) Dashboard → Vapi AI Setup → paste both assistant IDs + phone number ID → Save ✔
6) Test: **Run morning calls now** → phone rings, route is read out ✔
7) Test: **Run evening calls now** → report a total + wards → logs appear with source `vapi` ✔
8) `vapi_events` collection shows the raw webhook payloads (debugging) ✔

---

## 10) Troubleshooting

| Symptom | Fix |
|---------|-----|
| `VAPI_API_KEY is not configured` | Set it in `backend/.env` and restart |
| `Vapi phone number ID missing` | Add it in Dashboard → Vapi AI Setup, or set `VAPI_PHONE_NUMBER_ID` |
| Call rejected / can't dial +91 | You're using a free Vapi number — it can't call internationally. Import a Twilio number (§2b) and enable India geo permissions |
| 400 from Vapi on create call | `phone_number_id` must be the **UUID**, not the `+91...` number; assistant ID must exist in the same account |
| No webhook arrives | `PUBLIC_BACKEND_URL` must be a public HTTPS URL (ngrok locally). If it still doesn't fire, set Server URL on the assistant — see §6 |
| Webhook returns 401 | `X-Vapi-Secret` / `?token=` doesn't match `VAPI_WEBHOOK_SECRET` — restart backend after changing it |
| "missing fields" warning in logs | The driver never gave a number/ward list, or the assistant skipped the confirmation step. Check the transcript in `vapi_events` |
| Assistant speaks English | Set the transcriber language to `hi` and use a Hindi voice |
| No logs after evening call | Check `vapi_events` for the raw payload; confirm a route plan existed for that date |

---

## 11) Security notes

- Vapi private API key lives **only** in backend env.
- Set `VAPI_WEBHOOK_SECRET` in production so only Vapi deliveries are accepted
  (verified via the `X-Vapi-Secret` header).
- Vapi also supports HMAC signature verification — worth enabling at the
  reverse-proxy/app layer for hardened deployments.
