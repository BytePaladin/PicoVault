# 2-Box Smart Parcel Delivery Kiosk (v7 — 3-Protocol Final)

Decoupled **Vercel Static Web Portal** (`cloud_web/`) and **Python Hardware Simulator** (`simulator/mock_locker.py`) for the **CSE331L Embedded Systems** 2-Box Resident-Booked Shared Building Smart Parcel Delivery Kiosk.

---

## 1. Architecture Overview (v7)

- **Sole State Arbitrator:** Raspberry Pi Pico W (simulated by `simulator/mock_locker.py`). The browser never mutates box states locally; it sends MQTT commands (`RESERVE`, `AUTH_DRAWER`, `CANCEL_RESERVE`, `CLEAR_ALERT`) and renders the Pico W's retained public state.
- **Physical 4×4 Keypad Unlock Only:** Couriers and residents unlock compartments **exclusively on the physical 4×4 keypad** (simulated via the CLI). The web portal never exposes unlock buttons or generates PINs.
- **3-Protocol Input Sensors:**
  1. `TCRT5000` Analog Reflective IR (`read_u16()` `0–65535`, `GP26`/`GP27`, x2): Empty box reads high (`~58,000`); parcel present drops low (`~14,000`, threshold `<= 30,000`). Rejects empty-drop fraud.
  2. `DS18B20` Digital Temperature Probe (`1-Wire`, `GP2`, x1): Polled every 10s; triggers `OVERHEAT_ALERT` when `temp_c >= 32.0 °C`.
  3. `MC-38` Wired Magnetic Reed Switch (`Digital GPIO`, `GP16`/`GP19`, x2): Tracks door open/close state and triggers `FORCED_OPEN_TAMPER` + `TAMPER` snapshot if pried open while `SG90` is at `0°`.
- **Vision Co-Processor:** `ESP32-S3 CAM N16R8` (`UART1`) captures VGA 640×480 JPEGs, uploads to **Cloudinary** (unsigned preset `smart_locker`), and pushes live photo updates to `smartlocker/<kiosk_id>/media`.
- **Privacy & Targeted Responses:**
  - Public retained `smartlocker/<kiosk_id>/state` only carries `photo_count` (never raw PINs, passcodes, or photo URLs).
  - Private PINs (`drop_pin`, `pickup_pin`, `drop_pin_used`) and `photos[]` are returned only over `smartlocker/<kiosk_id>/resp/<client_id>` after `RESERVE` or `AUTH_DRAWER` (`Flat # + 4-Digit Passcode`).

---

## 2. Repository Structure

```text
Smart Kiosk/
├── cloud_web/
│   ├── index.html          # Mobile-first resident portal
│   ├── styles.css          # Dark/Light responsive UI
│   ├── app.js              # MQTT-over-WSS client, per-client resp/<client_id>, Private Drawer
│   ├── config.example.js   # Optional pre-filled EMQX WSS config template
│   └── vercel.json         # Static hosting & CSP security headers
├── simulator/
│   ├── mock_locker.py      # RP2040 + ESP32-S3 + 3-sensor + 4x4 keypad simulator
│   ├── test_simulator.py   # Unit tests for state machine & hardware protocols
│   └── requirements.txt    # paho-mqtt>=2.0.0
├── .gitignore
└── README.md
```

---

## 3. Cloud Setup (Free Tier, Zero Credit Card)

### Step A — EMQX Cloud Serverless (MQTT)
1. Create a free **Serverless** deployment on [EMQX Cloud](https://www.emqx.com/en/cloud).
2. Note your broker host (e.g., `xxxxx.ala.us-east-1.emqxsl.com`).
3. Under **Access Control → Authentication**, add credentials (e.g., `kiosk_sim` and `kiosk_web`, or one shared test user).
4. Verify ports:
   - **Browser (WSS):** `8084` with path `/mqtt`
   - **Simulator / Pico W (MQTTS):** `8883`

### Step B — Cloudinary (ESP32-S3 Media)
1. Create a free [Cloudinary](https://cloudinary.com/) account and note your **Cloud Name**.
2. Go to **Settings → Upload → Upload presets → Add upload preset**:
   - **Preset name:** `smart_locker`
   - **Signing Mode:** `Unsigned`
   - Save.

### Step C — Vercel Deployment (`cloud_web/`)
1. Push this repo to GitHub/GitLab, or deploy directly with the Vercel CLI (`vercel cloud_web`).
2. In Vercel Project Settings:
   - **Root Directory:** `cloud_web`
   - **Framework Preset:** `Other` (zero build step)
3. Open your deployed site and click **Settings** to enter your EMQX host, port `8084`, username, password, and Kiosk ID (`kiosk-01`).
   - *(Optional for local dev)* Copy `cloud_web/config.example.js` to `cloud_web/config.js` (gitignored) and fill in your defaults.

---

## 4. Running the Python Hardware Simulator

```powershell
cd simulator
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Run the simulator (pass flags, set `EMQX_HOST` / `EMQX_USERNAME` / `EMQX_PASSWORD` / `CLOUDINARY_CLOUD_NAME` in `.env`, or follow the interactive prompts):

```powershell
python mock_locker.py --host <your-emqx-host> --username <user> --password <pass> --cloudinary-cloud <cloud_name>
```

Serve the web portal locally to test alongside the simulator:

```powershell
python -m http.server 8000 -d cloud_web
```

Open `http://localhost:8000` in your browser.

---

## 5. End-to-End Test Scenarios

1. **Reserve Box (`AVAILABLE -> RESERVED`):**
   - Click **Reserve Box 1**, enter Flat `#` (e.g. `4B`), 4-digit passcode (e.g. `2580`), and optional **Perishable**.
   - Pico W generates the 6-digit `drop_pin` & `pickup_pin` and opens your **Private Drawer** via `resp/<client_id>`.
   - Verify public `state` shows `RESERVED` and `photo_count: 0`, with zero PINs exposed.
2. **Cross-Device Private Drawer (`AUTH_DRAWER`):**
   - Open an incognito window (or another device), click **Access My Booking**, and enter `4B` + `2580` to retrieve your PINs and live gallery.
3. **Cancel Reservation (`RESERVED -> AVAILABLE`):**
   - Click **Cancel Reservation** in the Private Drawer while `RESERVED`.
4. **Empty-Drop Fraud Rejection:**
   - In the simulator CLI, choose option `4` (or enter `drop_pin` via option `1`, open door via `2`, leave parcel empty `~58,000`, close door via `2`).
   - Verify `EMPTY_DROP_REJECTED` critical alert appears and Box 1 remains `RESERVED` with `drop_pin` still valid.
5. **Valid Courier Drop (`RESERVED -> OCCUPIED`):**
   - In CLI: enter `drop_pin` (`1`), open door (`2`), place parcel (`3` → ADC drops to `~14,000 <= 30,000`), close door (`2`).
   - Verify `drop_pin` becomes `WIPED` (`drop_pin_used: true`), status transitions to `OCCUPIED`, and the `DROP_OFF` photo appears live in the Private Drawer gallery.
6. **Resident Pickup (`OCCUPIED -> AVAILABLE`):**
   - In CLI: enter `pickup_pin` (`1`), open door (`2`), remove parcel (`3` → ADC rises to `~58,000`), close door (`2`).
   - Verify `PICKUP` photo pushes over `media` and status returns to `AVAILABLE`.
7. **3-Strike Keypad Lockout (`BAD_PIN_LOCKOUT`):**
   - In CLI: select option `6` (or enter 3 wrong PINs via option `1`).
   - Verify 30-second lockout countdown banner, `BAD_PIN_LOCKOUT` event, and `BAD_PIN` intruder snapshot.
8. **Forced-Open Tamper (`FORCED_OPEN_TAMPER`):**
   - In CLI: select option `5` to open `MC-38` while `SG90 == 0°`. Close door (`2`) and click **Clear Tamper** in the portal.
9. **DS18B20 Overheat (`OVERHEAT_ALERT`):**
   - In CLI: select option `7` and enter `34.5`. Verify the `>= 32.0 °C` overheat banner triggers, then enter `24.5` to clear.
10. **Power Loss / LWT:**
    - In CLI: select option `9` to sever the TCP socket. After EMQX keepalive expires, verify the **Pico W: Offline (LWT)** pill turns red.

---

## 6. Running Automated Tests

```powershell
python -m unittest discover -s simulator -v
```
