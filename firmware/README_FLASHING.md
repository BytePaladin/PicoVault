# PicoVault v8 — Hardware Wiring, Flashing & Calibration Guide

This guide covers wiring, flashing, and bench calibration for the 2-node embedded architecture:
- **Node 1 (State Arbitrator):** Raspberry Pi Pico W (`RP2040`, MicroPython) running `firmware/pico_w/`
- **Node 2 (Zero-RAM Camera Offload):** ESP32-S3 CAM (`RBD-2765` N16R8 + `OV2640`, Arduino C++) running `firmware/esp32_s3_cam/`

---

## 1. Complete Wiring Table (19-GPIO Pico W + ESP32-S3 CAM)

> **CRITICAL:** Connect **GND** of the Pico W, ESP32-S3 CAM, 5V external servo power supply, and all sensors together (**common ground**). Power the two `SG90` servos from a dedicated **5V >= 2A** supply (or VBUS/VSYS only if bench USB supplies stable current) so servo stall spikes never brown out the RP2040.

### Raspberry Pi Pico W (`firmware/pico_w/config.py`)

| Subsystem | Component | Pico W GPIO | Physical Pin | Destination / Notes |
| :--- | :--- | :--- | :--- | :--- |
| **OLED Display** | SSD1306 SDA | `GP0` (I2C0) | Pin 1 | OLED `SDA` (`0x3C`, 3.3V powered) |
| **OLED Display** | SSD1306 SCL | `GP1` (I2C0) | Pin 2 | OLED `SCL` |
| **Temp Probe** | DS18B20 DQ | `GP2` (1-Wire) | Pin 4 | DS18B20 `DQ` + **4.7 kΩ pull-up resistor to `3V3` (Pin 36)** |
| **Camera Link** | UART1 TX | `GP4` | Pin 6 | **Cross-wire** to ESP32-S3 `GPIO 2` (`UART1 RX`) |
| **Camera Link** | UART1 RX | `GP5` | Pin 7 | **Cross-wire** to ESP32-S3 `GPIO 1` (`UART1 TX`) |
| **4×4 Keypad** | Row 1..4 | `GP6, GP7, GP8, GP9` | Pins 9, 10, 11, 12 | Keypad Rows 1–4 |
| **4×4 Keypad** | Col 1..4 | `GP10, GP11, GP12, GP13` | Pins 14, 15, 16, 17 | Keypad Cols 1–4 |
| **Box 1 Lock** | SG90 PWM | `GP14` | Pin 19 | Box 1 SG90 Orange signal wire (5V Red, GND Brown) |
| **Box 1 Door** | MC-38 Reed | `GP16` | Pin 21 | One reed lead to `GP16`, other lead to `GND` (internal `PULL_UP`) |
| **Box 1 Floor** | TCRT5000 AO | `GP26` (ADC0) | Pin 31 | TCRT5000 Analog Out (`A0`), VCC `3V3`, GND |
| **Box 2 Lock** | SG90 PWM | `GP18` | Pin 24 | Box 2 SG90 Orange signal wire |
| **Box 2 Door** | MC-38 Reed | `GP19` | Pin 25 | One reed lead to `GP19`, other lead to `GND` (internal `PULL_UP`) |
| **Box 2 Floor** | TCRT5000 AO | `GP27` (ADC1) | Pin 32 | TCRT5000 Analog Out (`A0`), VCC `3V3`, GND |

---

## 2. Flashing Raspberry Pi Pico W (Thonny IDE)

1. Download the latest **MicroPython `.uf2` for Raspberry Pi Pico W** (`RPI_PICO_W`).
2. Hold the **BOOTSEL** button while plugging Pico W into USB, release, and copy the `.uf2` onto the `RPI-RP2` drive.
3. Open **Thonny → Tools → Options → Interpreter** and select **MicroPython (Raspberry Pi Pico)**.
4. Copy `firmware/pico_w/secrets.example.json` to `secrets.json` (git-ignored) and fill in your Wi-Fi + EMQX Cloud credentials — **or** leave it blank to use the built-in **`PicoVault-Setup`** Wi-Fi AP portal (`192.168.4.1`)!
5. Upload the contents of `firmware/pico_w/` onto the Pico W root (`/`) preserving `lib/`:
   - `/config.py`
   - `/hardware.py`
   - `/state_manager.py`
   - `/mqtt_client.py`
   - `/wifi_portal.py`
   - `/main.py`
   - `/test_hardware.py`
   - `/lib/ssd1306.py`
   - `/lib/umqtt_simple.py`
   - `/secrets.json` (optional; portal creates it automatically)

### Provisioning Mode (`PicoVault-Setup`)
Pico W automatically launches SoftAP **`PicoVault-Setup`** (`http://192.168.4.1`) if:
- `secrets.json` is missing on flash, OR
- Wi-Fi STA fails to connect within `20s`, OR
- Key **`*`** is held for **`5s`** (during boot or runtime).

---

## 3. Flashing ESP32-S3 CAM (`RBD-2765` N16R8 + OV2640)

1. In **Arduino IDE 2.x**, install the **esp32 by Espressif Systems** Board Package (Boards Manager).
2. Open `firmware/esp32_s3_cam/esp32_s3_cam.ino`.
3. Copy `firmware/esp32_s3_cam/config.example.h` to `firmware/esp32_s3_cam/config.h` (git-ignored) and fill in:
   - `WIFI_SSID` & `WIFI_PASSWORD`
   - `CLOUDINARY_CLOUD_NAME`
   - `CLOUDINARY_UPLOAD_PRESET` (`"PicoVault"`)
4. Select **Tools** settings exactly for **N16R8 OPI PSRAM**:
   - **Board:** `ESP32S3 Dev Module`
   - **USB CDC On Boot:** `Enabled` (for Serial debug output on USB)
   - **Flash Size:** `16MB (128Mb)`
   - **Partition Scheme:** `Huge APP (3MB No OTA/1MB SPIFFS)` (or `16M Flash (3MB APP/...)`)
   - **PSRAM:** **`OPI PSRAM`** *(Required — `QSPI PSRAM` will fail camera allocation!)*
   - **Upload Speed:** `921600`
5. Click **Upload** and verify `[CAM] OV2640 VGA ready (PSRAM free: ...)` in Serial Monitor at `115200` baud.

---

## 4. Hardware Arrival Bench Calibration Checklist

Before running `main.py` unattended, stop `main.py` in Thonny REPL (`Ctrl+C`) and run:

```python
import test_hardware
test_hardware.main()
```

1. **OLED Display (`6`):** Confirm crisp text on `0x3C` (`GP0`/`GP1`).
2. **DS18B20 Probe (`4`):** Confirm ROM ID detected on `GP2` and realistic room temp (`~22–28 °C`).
3. **TCRT5000 Floor IR (`3`):**
   - With box floor empty, trim blue potentiometer on TCRT5000 (or check analog voltage) so `EMPTY` reads **`> 45,000`** (nominal `~58,000`).
   - Place a cardboard box/envelope over the sensor and confirm `PARCEL` drops comfortably **`<= 30,000`** (nominal `~14,000`).
4. **MC-38 Magnetic Reed (`2`):** Hold magnet next to switch -> verify `CLOSED`; pull magnet away -> verify `OPEN`.
5. **SG90 Servos (`1`):** Check mechanical latch clearance at `0°` (`500 us` Locked) and `90°` (`1450 us` Unlocked). Confirm servos go silent after `650 ms` auto-detach.
6. **4×4 Keypad (`5`):** Press every key `0–9`, `A–D`, `*`, `#` and confirm exact character echo.
7. **ESP32-S3 UART1 & Cloudinary (`7`, then `8`):** Confirm `PONG` reply and a real `https://res.cloudinary.com/...` URL returned from `CAPTURE`.

---

## 5. PC Automated Verification (No Hardware Needed)

From repo root:

```powershell
simulator\.venv\Scripts\python.exe -m unittest discover -s firmware\tests -v
```
