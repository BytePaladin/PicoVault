"""Standalone MicroPython bench-test & calibration utility for PicoVault hardware."""

import time

try:
    import ujson as json
except ImportError:
    import json

import config
from hardware import (
    CamUartLink,
    MatrixKeypad,
    OledDisplay,
    ReedSwitchMonitor,
    ServoDriver,
    TcrtIrSensor,
)


def _sleep_ms(ms):
    if hasattr(time, "sleep_ms"):
        time.sleep_ms(ms)
    else:
        time.sleep(ms / 1000.0)


def test_servos():
    print("\n--- Testing SG90 Servos (Box 1 GP14, Box 2 GP18) ---")
    s1 = ServoDriver(config.BOX_PINS[1]["servo_pin"])
    s2 = ServoDriver(config.BOX_PINS[2]["servo_pin"])
    for label, angle in (("UNLOCK (90 deg)", 90), ("LOCK (0 deg)", 0)):
        print("Box 1 -> %s" % label)
        s1.set_angle_sync(angle, detach_after=True)
        _sleep_ms(400)
        print("Box 2 -> %s" % label)
        s2.set_angle_sync(angle, detach_after=True)
        _sleep_ms(400)
    print("Servo sweep complete (PWM detached).")


def test_reeds(seconds=10):
    print("\n--- Live MC-38 Reed Switches (%ds) ---" % seconds)
    r1 = ReedSwitchMonitor(config.BOX_PINS[1]["reed_pin"])
    r2 = ReedSwitchMonitor(config.BOX_PINS[2]["reed_pin"])
    for _ in range(seconds * 4):
        b1 = "OPEN" if r1.read_raw_open() else "CLOSED"
        b2 = "OPEN" if r2.read_raw_open() else "CLOSED"
        print("Box 1 (GP16): %-6s | Box 2 (GP19): %-6s" % (b1, b2))
        _sleep_ms(250)


def test_tcrt(seconds=10):
    mode = "ACTIVE_LOW (<= %d)" % config.TCRT_THRESHOLD_U16 if config.TCRT_ACTIVE_LOW else "ACTIVE_HIGH (>= %d)" % config.TCRT_THRESHOLD_U16
    print("\n--- IR Floor Sensor Calibration [%s = PARCEL] ---" % mode)
    print("Tip: Place a box 3-5mm above sensor. If reading jumps HIGH (>30000), set TCRT_ACTIVE_LOW = False in config.py.")
    t1 = TcrtIrSensor(config.BOX_PINS[1]["tcrt_pin"])
    t2 = TcrtIrSensor(config.BOX_PINS[2]["tcrt_pin"])
    for _ in range(seconds * 4):
        a1 = t1.read_u16_median()
        a2 = t2.read_u16_median()
        v1 = "PARCEL" if config.is_parcel_adc(a1) else "EMPTY"
        v2 = "PARCEL" if config.is_parcel_adc(a2) else "EMPTY"
        print("Box 1 (GP26): %5d [%6s] | Box 2 (GP27): %5d [%6s]" % (a1, v1, a2, v2))
        _sleep_ms(250)


def test_ds18b20():
    print("\n--- DS18B20 1-Wire Probe (GP2) ---")
    import ds18x20
    import machine
    import onewire

    ow = onewire.OneWire(machine.Pin(config.DS18B20_PIN))
    ds = ds18x20.DS18X20(ow)
    roms = ds.scan()
    if not roms:
        print("ERROR: No DS18B20 found on GP2 (check module '-'/'+'/'S' wiring; bare probe needs 4.7k pull-up to 3V3).")
        return
    print("Found %d ROM(s): %s" % (len(roms), [r.hex() for r in roms]))
    ds.convert_temp()
    _sleep_ms(750)
    for rom in roms:
        print("ROM %s -> %.2f C" % (rom.hex(), ds.read_temp(rom)))


def test_keypad():
    print("\n--- 4x4 Matrix Keypad Test (press '#' to exit) ---")
    kp = MatrixKeypad()
    while True:
        key, hold = kp.poll()
        if hold:
            print("[HOLD] '*' held 5s (setup portal trigger)")
        if key is not None:
            print("Key pressed: %s" % key)
            if key == "#":
                break
        _sleep_ms(25)


def test_oled():
    print("\n--- SSD1306 OLED Test (GP0 SDA / GP1 SCL @ 0x3C) ---")
    oled = OledDisplay()
    if oled.oled is None:
        print("ERROR: SSD1306 not detected on I2C0 (0x3C).")
        return
    oled.show_lines((
        "PicoVault BENCH",
        "OLED 128x64 OK",
        "GP0=SDA GP1=SCL",
        "TCRT<=30000",
        "DS18B20 GP2",
        "UART1 GP4/GP5",
    ))
    print("OLED pattern rendered.")


def test_uart_cam(capture=False):
    print("\n--- ESP32-S3 CAM UART1 Link (GP4 TX / GP5 RX) ---")
    cam = CamUartLink()
    req = {"cmd": "PING", "req_id": "bench01"}
    cam.send_json(req)
    print("Sent PING -> waiting up to 3s for ESP32-S3 reply...")
    got_pong = False
    for _ in range(60):
        for msg in cam.poll_messages():
            print("RX:", json.dumps(msg))
            if msg.get("cmd") == "PONG":
                got_pong = True
        if got_pong:
            break
        _sleep_ms(50)
    if not got_pong:
        print("WARNING: No PONG received (verify cross-wiring GP4->GPIO2, GP5<-GPIO1 & shared GND).")

    if capture:
        cap_req = {
            "cmd": "CAPTURE",
            "req_id": "benchcap1",
            "kiosk_id": config.DEFAULT_KIOSK_ID,
            "box_id": 1,
            "kind": "DROP_OFF",
            "flat_no": "BENCH",
            "booking_id": "BK-BENCH",
        }
        cam.send_json(cap_req)
        print("Sent CAPTURE -> waiting up to 15s for Cloudinary upload...")
        for _ in range(300):
            for msg in cam.poll_messages():
                print("RX:", json.dumps(msg))
                if msg.get("cmd") == "CAPTURE_RESULT":
                    return
            _sleep_ms(50)
        print("Timed out waiting for CAPTURE_RESULT.")


def run_smoke_all():
    test_oled()
    test_ds18b20()
    test_tcrt(seconds=2)
    test_reeds(seconds=2)
    test_servos()
    test_uart_cam(capture=False)


def main():
    while True:
        print("\n=== PicoVault v8 Hardware Bench Test ===")
        print("1) Sweep SG90 Servos (GP14, GP18)")
        print("2) Read MC-38 Reed Switches (GP16, GP19)")
        print("3) Calibrate TCRT5000 IR Floor Sensors (GP26, GP27)")
        print("4) Read DS18B20 1-Wire Temp Probe (GP2)")
        print("5) Test 4x4 Matrix Keypad (GP6-GP13)")
        print("6) Test SSD1306 OLED Display (GP0-GP1)")
        print("7) Ping ESP32-S3 CAM via UART1 (GP4-GP5)")
        print("8) Trigger Test Cloudinary Capture via ESP32-S3")
        print("9) Run All Automated Checks")
        print("q) Quit")
        choice = input("Select test: ").strip().lower()
        if choice == "1":
            test_servos()
        elif choice == "2":
            test_reeds()
        elif choice == "3":
            test_tcrt()
        elif choice == "4":
            test_ds18b20()
        elif choice == "5":
            test_keypad()
        elif choice == "6":
            test_oled()
        elif choice == "7":
            test_uart_cam(capture=False)
        elif choice == "8":
            test_uart_cam(capture=True)
        elif choice == "9":
            run_smoke_all()
        elif choice == "q":
            break


if __name__ == "__main__":
    main()
