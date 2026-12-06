# PicoVault (v8) — Production Smart Parcel Delivery Kiosk

**PicoVault** (`PV`) is a 2-Box Resident-Booked Shared Building Smart Parcel Delivery Kiosk (CSE331L Embedded Systems Project).

In **v8**, the browser holds **zero EMQX credentials**. All user actions go through **Vercel Serverless Functions (`/api/*`)** authenticated with `HttpOnly`, `Secure`, `SameSite=Lax` JWT cookies, backed by **Neon Serverless Postgres** and synchronized in real time via an **EMQX Cloud Serverless HTTP Webhook**.

---

## 1. Architecture & Hardware Pinout (v8)

- **Sole State Arbitrator:** Raspberry Pi Pico W (`simulator/mock_locker.py`).
- **3-Protocol Input Sensors:**
  - `TCRT5000` IR (`read_u16()` `0–65535`, `GP26` / `GP27`): Empty `~58,000`, Parcel `~14,000` (`<= 30,000` threshold). Rejects empty-drop fraud.
  - `DS18B20` 1-Wire (`GP2`): Polled every 10s; triggers `OVERHEAT_ALERT` at `>= 32.0 °C`.
  - `MC-38` Magnetic Reed (`GP16` / `GP19`): Tracks door open/closed; triggers `FORCED_OPEN_TAMPER` if opened while locked (`0°`).
- **Actuators:** `SG90` Servos — Box 1 (`GP14`), Box 2 (`GP18`).
- **4×4 Physical Keypad:** All locker unlocks happen on the physical keypad (`mock_locker.py` CLI). 3 wrong PINs → 30s `BAD_PIN_LOCKOUT` + `BAD_PIN` intruder snapshot.
- **ESP32-S3 CAM (`UART1`):** Uploads VGA 640×480 JPEGs to **Cloudinary** (unsigned preset `PicoVault`).

---

## 2. Repository Structure (Vercel Root Directory = `.`)

```text
├── api/                     # 11 Vercel Serverless Functions (<= 12 Hobby limit)
│   ├── _lib/                # db.js (Neon auto-migration), auth.js (scrypt/JWT/RBAC), mqtt.js
│   ├── auth/                # login.js, logout.js, me.js
│   ├── account/             # profile.js (username/password only; immutable fields locked)
│   ├── admin/               # users.js, user-action.js, clear-tamper.js
│   ├── kiosk/               # snapshot.js (RBAC filtered), reserve.js, cancel.js
│   └── webhooks/            # emqx.js (EMQX Data Integration webhook receiver)
├── public/                  # Static frontend served at / (no mqtt.js, no broker secrets)
├── simulator/               # mock_locker.py (with --webhook-url) + test_simulator.py
├── tests/                   # Node.js backend unit tests (outside api/)
├── package.json
└── vercel.json
```

---

## 3. Cloud Setup & Deployment

### Step 1 — Neon Serverless Postgres
1. Create a free database at [Neon](https://neon.tech/) (or via the Vercel Marketplace).
2. Copy the connection string (`DATABASE_URL`). Tables and the initial Admin user auto-migrate on first API request.

### Step 2 — Vercel Project Configuration
1. Open your Vercel project **Settings → General → Root Directory** and set it to **`.`** (repository root).
2. Under **Settings → Environment Variables**, add:
   - `DATABASE_URL`
   - `JWT_SECRET` (random 32+ char string)
   - `ADMIN_USERNAME` (e.g. `admin`)
   - `ADMIN_PASSWORD` (min 8 chars)
   - `EMQX_HOST` (e.g. `q14f118b.ala.asia-southeast1.emqxsl.com`)
   - `EMQX_PORT` (`8883`)
   - `EMQX_USERNAME`
   - `EMQX_PASSWORD`
   - `KIOSK_ID` (`kiosk-01`)
   - `EMQX_WEBHOOK_SECRET` (random secret shared with EMQX)
3. Redeploy so `api/` and `public/` go live together.

### Step 3 — EMQX Cloud Serverless Webhook (Data Integration)
1. In your EMQX deployment, go to **Data Integration → Webhooks (or HTTP Server Sink)** and create a Rule:
   - **SQL:** `SELECT topic, payload, timestamp FROM "smartlocker/#"`
   - **URL:** `https://<your-vercel-domain>/api/webhooks/emqx`
   - **Method:** `POST`
   - **Headers:** `X-PicoVault-Webhook-Secret: <your EMQX_WEBHOOK_SECRET>`
   - **Body:** `{"topic":"${topic}","payload":${payload}}` (or default EMQX JSON envelope `{ "topic": "${topic}", "payload": "${payload}" }`).

---

## 4. Running Local Tests & Simulator

**Run Simulator Unit Tests:**
```powershell
& "e:\Smart Kiosk\simulator\.venv\Scripts\python.exe" -m unittest discover -s simulator -v
```

**Run Backend Unit Tests:**
```powershell
npm test
```

**Run Simulator (with optional local webhook mirroring for `vercel dev`):**
```powershell
& "e:\Smart Kiosk\simulator\.venv\Scripts\python.exe" "e:\Smart Kiosk\simulator\mock_locker.py" --webhook-url http://localhost:3000/api/webhooks/emqx --webhook-secret <secret>
```
