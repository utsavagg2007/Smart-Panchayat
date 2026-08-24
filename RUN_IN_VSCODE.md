# Run Swachh Gaon on VS Code (Local)

This project is:
- Frontend: React + Tailwind (CRA + CRACO)
- Backend: FastAPI
- Database: MongoDB
- Voice calls: Vapi AI

---

## 1) Prerequisites
Install:
- **Python 3.11+**
- **Node.js 18+** (20 recommended)
- **Yarn**
- **MongoDB** (local) OR MongoDB Atlas
- VS Code extensions (recommended):
  - Python
  - ESLint
  - Prettier

---

## 2) Open the project in VS Code
1) Download/clone the code.
2) Open the folder in VS Code.

---

## 3) Backend setup
### A) Create backend virtualenv
```bash
cd backend
python -m venv .venv
```
Activate:
- Windows (PowerShell):
```bash
.\.venv\Scripts\Activate.ps1
```
- macOS/Linux:
```bash
source .venv/bin/activate
```

### B) Install backend dependencies
```bash
pip install -r requirements.txt
```

### C) Configure backend env
`backend/.env` ships with **every** variable already listed and active (same
content as `backend/.env.example`). A **blank value means "use the default"**,
so the app starts fine as-is — you only need to fill in:

```env
# Required for voice calls — Vapi dashboard → Settings → API Keys (PRIVATE key)
VAPI_API_KEY="your-private-key"

# Required to place calls — Vapi dashboard → Phone Numbers → the number's ID (a UUID)
VAPI_PHONE_NUMBER_ID="c7f8a2e1-...."

# Required for scheduled calls + post-call webhooks (see step 5 below)
PUBLIC_BACKEND_URL="https://a1b2-49-36-12-34.ngrok-free.app"
```

Everything else (`MONGO_URL`, `DB_NAME`, `CORS_ORIGINS`, `JWT_SECRET`,
`JWT_TTL_MIN`, `VAPI_API_BASE`, `VAPI_WEBHOOK_SECRET`, and the retry knobs)
has a working default already in the file — see the comments there.

### D) Run backend
```bash
uvicorn server:app --reload --host 0.0.0.0 --port 8001
```

---

## 4) Frontend setup
### A) Install dependencies
```bash
cd ../frontend
yarn
```

### B) Configure frontend env
Create/edit `frontend/.env`:
```env
REACT_APP_BACKEND_URL=http://localhost:8001
```

### C) Run frontend
```bash
yarn start
```
Open:
- http://localhost:3000/home

---

## 5) IMPORTANT for the Vapi webhook locally
Vapi must hit a **public** URL when a call ends.

### Use ngrok
In a new terminal:
```bash
ngrok http 8001
```
Copy the HTTPS URL and set it as:
```env
PUBLIC_BACKEND_URL="https://xxxx.ngrok-free.app"
```
Restart backend. (The webhook URL is sent with every call — nothing to
configure inside Vapi.)

---

## 6) Using Vapi inside the app

> **Heads-up on cost:** new Vapi accounts get **$10 credit + ~60 free minutes**
> — enough to build and demo. A **free Vapi number is US-only and cannot dial
> +91 drivers**; to call real drivers, import a Twilio number into Vapi. Full
> details in `VAPI_INTEGRATION.md`.

1) Get a phone number in Vapi (**Phone Numbers** → create a free US number for
   testing, or **Import** a Twilio number for +91 calling). Copy its **ID**.
2) Create the two Vapi assistants (Morning + Evening) using
   `backend/vapi_prompts.md`, with the transcriber language set to Hindi (`hi`).
3) In Swachh Gaon Dashboard → **Vapi AI Setup**:
   - Morning assistant ID
   - Evening assistant ID
   - Phone number ID
4) Click **Save Vapi setup**.
5) Click **Test: Run morning calls now** and watch the **Call Activity** card.

If you see an error, read the message shown inside the Vapi card.

---

## Troubleshooting
- If calls fail with "VAPI_API_KEY is not configured": set it in `backend/.env` and restart.
- If calls fail with "Vapi phone number ID missing": paste the number's UUID in the dashboard.
- If calls to +91 are rejected: you're on a free Vapi number — import a Twilio number.
- If scheduled calls don't run: `PUBLIC_BACKEND_URL` must be set.
- If evening logs never appear: check `vapi_events` in MongoDB for the raw payload.
- If no routes: the call endpoints will auto-generate routes for today.
