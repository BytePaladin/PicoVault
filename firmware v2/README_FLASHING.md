# PicoVault v8.1 — Hardware Wiring, Flashing & Calibration Guide

This guide covers wiring, flashing, and bench calibration for the 2-node embedded architecture matched to your exact RoboticsBD parts:
- **Node 1 (State Arbitrator):** Raspberry Pi Pico W (`RP2040`, MicroPython) running `firmware v2/pico_w/` (`v8.1-pico`)
- **Node 2 (Zero-RAM Camera Offload):** ESP32-S3 CAM (`N16R8` + `OV2640`, Arduino C++) running `firmware v2/esp32_s3_cam/`

---

## 1. Power Rail & Protection (Exact Cart — No Multimeter Needed)

1. **Solder the Micro-USB DIP 5P Adapter First:** Snap 5 pins from your male pin header strip and solder them cleanly onto the green Micro-USB DIP 5P board. Do **not** rest loose pins in the holes.
2. **Parallel Power Feed:** Seat the soldered Micro-USB DIP in the center of the breadboard (~rows 28–32). Run **2 red wires** from `VBUS` → top `+5V` rail and **2 black wires** from `GND` → top `GND` rail. Tie the top `GND` rail to the bottom `GND` rail and Pico W `Pin 38 (GND)` (**Star Ground**).
3. **3 Dedicated Capacitor Pairs (`3× 470µF` + `3× 105K100`):**
   - **`470µF 50V` is POLARIZED:** Long leg (`+`) → top `+5V` rail; Short leg (grey `-` stripe) → top `GND` rail.
   - **`105K100 (1µF)` is non-polarized:** Place one beside each `470µF`: **Pair #1** at Box 1 SG90, **Pair #2** at Box 2 SG90, **Pair #3** at ESP32-S3 CAM.
4. **Backfeed Protection (`1N4007`):** Plain black end (anode) → top `+5V` rail; **silver band (cathode)** → Pico W **`Pin 39 (VSYS)`**. Leave `Pin 40 (VBUS)` **100% empty**.
5. **Dedicated 3.3V Sensor Rail:** Jumper Pico W **`Pin 36 (3V3 OUT)`** → bottom red rail (`3.3V ONLY`). Power the OLED, 3-pin DS18B20 module, and both 3-pin IR line trackers exclusively from `3.3V`.

---

## 2. Complete 19-GPIO Pico W Pinout (`firmware/pico_w/config.py`)

| Subsystem | Component Pin | Pico W GPIO | Physical Pin | Destination / Notes |
| :--- | :--- | :--- | :---: | :--- |
| **OLED Display** | SSD1306 `SDA` | `GP0` (`I2C0`) | Pin 1 | `0x3C`, `VCC` → bottom `3.3V`, `GND` → `GND` |
| **OLED Display** | SSD1306 `SCL` | `GP1` (`I2C0`) | Pin 2 | Clock line |
| **Temp Sensor** | DS18B20 Module `'S'` | `GP2` (`1-Wire`) | Pin 4 | Onboard pull-up! `'-'` → `GND`, Middle `'+'` → `3.3V` |
| **Camera Link** | `UART1 TX` | `GP4` | Pin 6 | **Cross-wire** to ESP32-S3 **`GPIO 2` (`RX`)** |
| **Camera Link** | `UART1 RX` | `GP5` | Pin 7 | **Cross-wire** to ESP32-S3 **`GPIO 1` (`TX`)** |
| **4×4 Keypad** | Rows `R1–R4` | `GP6–GP9` | Pins 9–12 | Left 4 wires of keypad ribbon (front view) |
| **4×4 Keypad** | Cols `C1–C4` | `GP10–GP13` | Pins 14–17 | Right 4 wires of keypad ribbon (internal pull-up) |
| **Box 1 Lock** | `SG90` Orange | `GP14` (`PWM`) | Pin 19 | Red → top `+5V`, Brown → `GND` (+ Cap Pair #1) |
| **Box 1 Door** | `MC-38` Reed | `GP16` | Pin 21 | One lead → `GP16`, other lead → `GND` (internal pull-up) |
| **Box 1 Floor** | 3-Pin IR `OUT` | `GP26` (`ADC0`) | Pin 31 | `VCC` → bottom `3.3V` ONLY, `GND` → `Pin 33 (AGND)` |
| **Box 2 Lock** | `SG90` Orange | `GP18` (`PWM`) | Pin 24 | Red → top `+5V`, Brown → `GND` (+ Cap Pair #2) |
| **Box 2 Door** | `MC-38` Reed | `GP19` | Pin 25 | One lead → `GP19`, other lead → `GND` (internal pull-up) |
| **Box 2 Floor** | 3-Pin IR `OUT` | `GP27` (`ADC1`) | Pin 32 | `VCC` → bottom `3.3V` ONLY, `GND` → `Pin 33 (AGND)` |

---

## 3. Built-In v8.1 Hardware Hardening Safeguards

1. **Instant IR Re-Read on Door Close (`main.py`):** Immediately samples `TcrtIrSensor.read_u16_median()` the instant a door closes (`MC-38` edge) before evaluating `set_door_open(bid, False)`, eliminating the 200 ms fast-slam race condition.
2. **1-Line 3-Pin IR Polarity Toggle (`config.py`):** Set `TCRT_ACTIVE_LOW = False` if placing a box 3–5 mm over your 3-pin line tracker causes the ADC reading in `test_hardware.py` option `[3]` to jump HIGH (`> 30000`) instead of LOW (`<= 30000`).
3. **700 ms Staggered Camera Capture (`mqtt_client.py` + `main.py`):** When closing a door moves an SG90 servo (`650 ms` lock pulse), the UART1 `CAPTURE` command to the ESP32-S3 is deferred asynchronously by `CAMERA_STAGGER_MS = 700 ms` so servo current and Wi-Fi TX bursts never overlap on the 5V rail.
4. **Mid-Run `DS18B20` `85.0 °C` Glitch Filter (`hardware.py`):** Rejects `85.0 °C` power-on-reset artifacts on every read (not only boot) so a loose breadboard wire never triggers a false `OVERHEAT_ALERT`.

---

## 4. Flashing Raspberry Pi Pico W (Thonny IDE)

1. Hold **BOOTSEL** while plugging the Pico W into USB, release, and copy `firmware/.tools/RPI_PICO_W-v1.29.0.uf2` (or latest `RPI_PICO_W` `.uf2`) onto `RPI-RP2`.
   - **Expected behavior:** Once copied, the `RPI-RP2` drive disappears automatically and the Pico W reboots into MicroPython as a USB serial `COM` port (`VID_2E8A&PID_0005`).
2. Open Thonny (`firmware/.tools/thonny/thonny.exe`) → **Tools → Options → Interpreter → MicroPython (Raspberry Pi Pico)**, select the Pico's `COM` port, and turn on **View → Files**.
3. Copy `firmware v2/pico_w/secrets.example.json` → `firmware v2/pico_w/secrets.json` (git-ignored; or omit it to configure over the **`PicoVault-Setup`** Wi-Fi AP at `http://192.168.4.1`).
   - **Wi-Fi note:** Pico W only supports **2.4 GHz** Wi-Fi (not 5 GHz), and `wifi_ssid` is **case-sensitive** (e.g., `iQOO` vs `IQOO`).
4. In Thonny's **This computer** panel (`firmware v2/pico_w/`), upload **`lib`** first (creating `/lib/ssd1306.py` and `/lib/umqtt_simple.py`), then upload `config.py`, `hardware.py`, `main.py`, `mqtt_client.py`, `state_manager.py`, `test_hardware.py`, `wifi_portal.py`, and `secrets.json` onto `/`.

---

## 5. Flashing ESP32-S3 CAM (`N16R8` + `OV2640`, Arduino IDE 2.x)

1. Unplug the ESP32-S3 `+5V` breadboard wire before connecting USB-C to your PC (plug into the native `USB` port using a data-capable cable).
2. In Arduino IDE **File → Preferences**, add `https://espressif.github.io/arduino-esp32/package_esp32_index.json` to **Additional boards manager URLs**, then install **`esp32` by Espressif Systems** in **Boards Manager**.
3. Copy `firmware v2/esp32_s3_cam/config.example.h` → `firmware v2/esp32_s3_cam/config.h` (`CLOUDINARY_UPLOAD_PRESET "PicoVault"`). Ensure **2.4 GHz** Wi-Fi and exact **case-sensitive** `WIFI_SSID`.
4. Select exact **Tools** settings:
   - **Board:** `ESP32S3 Dev Module` *(via **Tools → Board → esp32 → ESP32S3 Dev Module** — see Troubleshooting below if Arduino IDE shows `ESP32 Family Device`)*
   - **Port:** Select the ESP32-S3 `COM` port via **Tools → Port**
   - **USB CDC On Boot:** `Enabled`
   - **Flash Size:** `16MB (128Mb)`
   - **Partition Scheme:** `Huge APP (3MB No OTA/1MB SPIFFS)`
   - **PSRAM:** **`OPI PSRAM`** *(critical!)*
   - **Upload Speed:** `921600` (drop to `115200` if serial upload fails)
5. Click **Upload** (`esp32_s3_cam.ino`). After `Hard resetting via RTS pin...`, press **RST** once and verify `[CAM] OV2640 VGA ready` and `[WIFI] ... Connected:` in Serial Monitor (`115200` baud).

---

## 6. Bench Calibration & PC Verification

In Thonny REPL (`Ctrl+C` first):
```python
import test_hardware
test_hardware.main()
```

From repo root on PC:
```powershell
simulator\.venv\Scripts\python.exe -m unittest discover -s "firmware v2\tests" -v
```

---

## 7. Real-World Flashing & Bring-Up Troubleshooting

- **`Failed to connect to ESP32-S3: No serial data received`:** Factory firmware on the native `USB` port (`VID_303A&PID_4001`) often blocks automatic reset. Put the board into Download Mode manually: **Hold `BOOT` → tap `RST` → release `BOOT`**, then re-check **Tools → Port** (the COM port number often changes in Download Mode, e.g. `PID_1001`) and click **Upload**.
- **`Invalid value for '--chip' / '-c': '{build.mcu}'` (`exit status 2`):** Arduino IDE 2.x auto-matches ESP32-S3 Download Mode (`PID_1001`) to a placeholder **`ESP32 Family Device`** if you pick the port from the top dropdown. Fix by choosing **`Tools → Board → esp32 → ESP32S3 Dev Module`** and **`Tools → Port → COMx`** separately, confirming the bottom-right status bar says **`ESP32S3 Dev Module on COMx`**, then re-checking **OPI PSRAM** and the other Tools options before clicking **Upload**.
- **ESP32-S3 won't connect to phone hotspot:** Verify the hotspot **AP Band is set to 2.4 GHz** (not 5 GHz), security is **WPA2-Personal**, the hotspot hasn't auto-slept from inactivity, and `WIFI_SSID` matches **exact letter casing**.
- **3-Pin IR Line Tracker reports `EMPTY` when covered / `PARCEL` when empty:** 3-pin comparator IR trackers are often **Active-HIGH** (`> 30,000` when covered, `< 2,000` when empty). `firmware v2/pico_w/config.py` defaults to `TCRT_ACTIVE_LOW = False` for these modules (set `True` if using bare analog TCRT5000).
- **Camera warmth & `FB-OVF` / Cloudinary timeout:** `esp32_s3_cam.ino` uses `CAMERA_GRAB_WHEN_EMPTY` (`fb_count = 1`) to avoid idle `cam_hal: FB-OVF` overflow spam and `Stream::setTimeout(SOCKET_TIMEOUT_S * 1000UL)` for ESP32 Arduino core 4.x. Mild warmth (~45–60 °C) while `OV2640` is powered at `20 MHz` is normal once `[CAM] OV2640 VGA ready` succeeds; unplug immediately only if painfully hot within seconds (check ribbon seating/shorts).
