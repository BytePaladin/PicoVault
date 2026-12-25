"""PC-runnable unit test suite for PicoVault v8 Raspberry Pi Pico W firmware.

Stubs MicroPython hardware modules so the exact firmware source in firmware/pico_w/
can be verified on a desktop Python 3 interpreter without attached hardware.
"""

import errno
import json
import os
from pathlib import Path
import ssl
import struct
import sys
import tempfile
import types
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
PICO_DIR = Path(__file__).resolve().parents[1] / "pico_w"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(PICO_DIR) not in sys.path:
    sys.path.insert(0, str(PICO_DIR))

from simulator.mock_locker import KioskStateMachine as SimStateMachine  # noqa: E402
import config  # noqa: E402
import state_manager  # noqa: E402
from state_manager import KioskStateMachine  # noqa: E402
import hardware  # noqa: E402
import wifi_portal  # noqa: E402
from lib.umqtt_simple import MQTTClient, _is_idle_socket_error  # noqa: E402
from mqtt_client import PicoMqttBridge  # noqa: E402


# ---------------------------------------------------------------------------
# Lightweight Hardware Stubs for RP2040 Peripherals
# ---------------------------------------------------------------------------
class FakePin:
    IN = 0
    OUT = 1
    PULL_UP = 2

    def __init__(self, pin_num, mode=IN, pull=None, value=1):
        self.pin_num = pin_num
        self.mode = mode
        self.pull = pull
        self._value = value

    def init(self, mode, value=None):
        self.mode = mode
        if value is not None:
            self._value = value

    def value(self, val=None):
        if val is None:
            return self._value
        self._value = val
        return None


class FakePWM:
    def __init__(self, pin):
        self.pin = pin
        self.freq_hz = None
        self.last_duty = None
        self.duty_history = []

    def freq(self, val):
        self.freq_hz = val

    def duty_u16(self, val):
        self.last_duty = val
        self.duty_history.append(val)


class FakeADC:
    def __init__(self, pin, samples=None):
        self.pin = pin
        self.samples = list(samples or [58000])
        self._idx = 0

    def read_u16(self):
        val = self.samples[self._idx % len(self.samples)]
        self._idx += 1
        return val


class FakeUART:
    def __init__(self, uart_id, baudrate=115200, tx=None, rx=None):
        self.uart_id = uart_id
        self.baudrate = baudrate
        self.tx = tx
        self.rx = rx
        self.tx_log = bytearray()
        self.rx_queue = bytearray()

    def write(self, data):
        self.tx_log.extend(data)
        return len(data)

    def any(self):
        return len(self.rx_queue)

    def read(self, n):
        out = bytes(self.rx_queue[:n])
        del self.rx_queue[:n]
        return out


class FakeMachine:
    Pin = FakePin
    PWM = FakePWM
    ADC = FakeADC
    UART = FakeUART


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------
class TestPinoutAndConfig(unittest.TestCase):
    def test_19_unique_gpios_and_locked_pins(self):
        self.assertEqual(len(config.ALL_USED_GPIOS), 19)
        self.assertEqual(len(set(config.ALL_USED_GPIOS)), 19)
        # RP2040 CYW43 internal pins (23, 24, 25, 29) must never be used
        for reserved in (23, 24, 25, 29):
            self.assertNotIn(reserved, config.ALL_USED_GPIOS)

        self.assertEqual(config.BOX_PINS[1]["servo_gpio"], "GP14")
        self.assertEqual(config.BOX_PINS[1]["reed_gpio"], "GP16")
        self.assertEqual(config.BOX_PINS[1]["tcrt_gpio"], "GP26")
        self.assertEqual(config.BOX_PINS[2]["servo_gpio"], "GP18")
        self.assertEqual(config.BOX_PINS[2]["reed_gpio"], "GP19")
        self.assertEqual(config.BOX_PINS[2]["tcrt_gpio"], "GP27")
        self.assertEqual(config.DS18B20_GPIO_STR, "GP2")
        self.assertEqual(config.PINOUT["esp32_uart"], "UART1")


class TestStateParityAndProtocol(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = str(Path(self.tmpdir.name) / "state.json")
        self.clock = FakeClock(50.0)
        self.synced_gmtime = lambda: (2026, 12, 6, 14, 30, 0, 6, 340)
        self.sm = KioskStateMachine(
            kiosk_id="kiosk-01",
            clock=self.clock,
            gmtime_fn=self.synced_gmtime,
            state_path=self.state_path,
        )
        self._orig_tcrt_active_low = config.TCRT_ACTIVE_LOW
        config.TCRT_ACTIVE_LOW = True

    def tearDown(self):
        config.TCRT_ACTIVE_LOW = self._orig_tcrt_active_low
        self.tmpdir.cleanup()

    def test_public_state_schema_matches_simulator_and_omits_secrets(self):
        sim = SimStateMachine(kiosk_id="kiosk-01")
        self.sm.handle_command({
            "cmd_id": "c1",
            "client_id": "api-1",
            "action": "RESERVE",
            "box_id": 2,
            "flat_no": "3B",
            "passcode": "4242",
            "perishable": True,
        })
        sim.handle_command({
            "cmd_id": "c1",
            "client_id": "api-1",
            "action": "RESERVE",
            "box_id": 2,
            "flat_no": "3B",
            "passcode": "4242",
            "perishable": True,
        })

        pico_pub = self.sm.to_public_state()
        sim_pub = sim.to_public_state()

        self.assertEqual(set(pico_pub.keys()), set(sim_pub.keys()))
        self.assertEqual(set(pico_pub["telemetry"].keys()), set(sim_pub["telemetry"].keys()))
        self.assertEqual(set(pico_pub["security"].keys()), set(sim_pub["security"].keys()))
        self.assertEqual(
            set(pico_pub["boxes"]["2"].keys()),
            set(sim_pub["boxes"]["2"].keys()),
        )
        self.assertEqual(pico_pub["boxes"]["2"]["pins"], sim_pub["boxes"]["2"]["pins"])

        raw_json = json.dumps(pico_pub)
        self.assertNotIn("drop_pin", raw_json)
        self.assertNotIn("pickup_pin", raw_json)
        self.assertNotIn("4242", raw_json)

    def test_full_drop_empty_rejection_parcel_drop_and_pickup_with_uart_media(self):
        # 1. PING
        ping = self.sm.handle_command({"cmd_id": "p1", "client_id": "c1", "action": "PING"})
        self.assertTrue(ping["response"]["ok"])
        self.assertEqual(ping["response"]["code"], "PONG")

        # 2. RESERVE Box 1
        res = self.sm.handle_command({
            "cmd_id": "r1",
            "client_id": "c1",
            "action": "RESERVE",
            "box_id": 1,
            "flat_no": "1A",
            "passcode": "7788",
            "perishable": False,
        })
        self.assertTrue(res["response"]["ok"])
        bk = res["response"]["booking"]
        self.assertRegex(bk["booking_id"], r"^BK-[0-9A-F]{6}$")
        self.assertRegex(bk["drop_pin"], r"^\d{6}$")
        self.assertRegex(bk["pickup_pin"], r"^\d{6}$")
        self.assertNotEqual(bk["drop_pin"], bk["pickup_pin"])

        # Pickup PIN rejected before drop
        early = self.sm.submit_keypad_pin(bk["pickup_pin"])
        self.assertFalse(early["ok"])

        # Reset strike count by unlocking with Drop PIN
        unlock_drop = self.sm.submit_keypad_pin(bk["drop_pin"])
        self.assertTrue(unlock_drop["ok"])
        self.assertEqual(unlock_drop["code"], "DROP_UNLOCKED")
        self.assertEqual(self.sm.boxes[1].servo_angle, 90)

        # Open & close door while EMPTY -> EMPTY_DROP_REJECTED, keeps RESERVED & drop_pin intact
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, 58200)
        empty_close = self.sm.set_door_open(1, False)
        self.assertEqual(empty_close["events"][0]["type"], "EMPTY_DROP_REJECTED")
        self.assertEqual(self.sm.boxes[1].status, "RESERVED")
        self.assertIsNotNone(self.sm.boxes[1].booking.drop_pin)
        self.assertEqual(len(empty_close["camera_requests"]), 0)

        # Unlock again, place parcel (<= 30000), close door -> OCCUPIED + UART CAPTURE
        self.assertTrue(self.sm.submit_keypad_pin(bk["drop_pin"])["ok"])
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, 13800)
        drop_close = self.sm.set_door_open(1, False)
        self.assertEqual(drop_close["events"][0]["type"], "PARCEL_DROPPED")
        self.assertEqual(self.sm.boxes[1].status, "OCCUPIED")
        self.assertIsNone(self.sm.boxes[1].booking.drop_pin)
        self.assertTrue(self.sm.boxes[1].booking.drop_pin_used)
        self.assertEqual(len(drop_close["camera_requests"]), 1)

        cam_req = drop_close["camera_requests"][0]
        self.assertEqual(cam_req["cmd"], "CAPTURE")
        self.assertEqual(cam_req["kind"], "DROP_OFF")

        # Simulate ESP32-S3 returning Cloudinary URL over UART1
        cam_done = self.sm.handle_camera_result({
            "cmd": "CAPTURE_RESULT",
            "req_id": cam_req["req_id"],
            "ok": True,
            "box_id": 1,
            "kind": "DROP_OFF",
            "booking_id": bk["booking_id"],
            "flat_no": "1A",
            "url": "https://res.cloudinary.com/demo/image/upload/v1/drop.jpg",
            "source": "cloudinary",
        })
        self.assertEqual(len(cam_done["media"]), 1)
        self.assertEqual(cam_done["media"][0]["captured_at"], "2026-12-06T14:30:00Z")
        self.assertEqual(cam_done["media"][0]["photo_count"], 1)

        # Pickup flow
        unlock_pick = self.sm.submit_keypad_pin(bk["pickup_pin"])
        self.assertTrue(unlock_pick["ok"])
        self.assertEqual(unlock_pick["code"], "PICKUP_UNLOCKED")
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, 59000)
        pick_close = self.sm.set_door_open(1, False)
        self.assertEqual(pick_close["events"][0]["type"], "PICKUP_COMPLETED")
        self.assertEqual(self.sm.boxes[1].status, "AVAILABLE")
        self.assertIsNone(self.sm.boxes[1].booking)
        self.assertEqual(len(pick_close["camera_requests"]), 1)

        # Failed camera upload emits warning event instead of invalid empty media URL
        cam_fail = self.sm.handle_camera_result({
            "cmd": "CAPTURE_RESULT",
            "req_id": pick_close["camera_requests"][0]["req_id"],
            "ok": False,
            "error": "Wi-Fi offline",
        })
        self.assertEqual(len(cam_fail["media"]), 0)
        self.assertEqual(cam_fail["events"][0]["type"], "CAMERA_UPLOAD_FAILED")

    def test_tamper_clear_alert_bad_pin_lockout_and_overheat(self):
        # Forced open while locked -> TAMPER + CAPTURE
        tamper = self.sm.set_door_open(2, True)
        self.assertEqual(tamper["events"][0]["type"], "FORCED_OPEN_TAMPER")
        self.assertTrue(self.sm.boxes[2].tamper_alert)
        self.assertEqual(len(tamper["camera_requests"]), 1)

        # Cannot clear tamper while door open
        deny = self.sm.handle_command({"cmd_id": "ca1", "client_id": "c1", "action": "CLEAR_ALERT", "box_id": 2})
        self.assertFalse(deny["response"]["ok"])
        self.assertEqual(deny["response"]["code"], "DOOR_OPEN")

        # Close door then clear tamper
        self.sm.set_door_open(2, False)
        cleared = self.sm.handle_command({"cmd_id": "ca2", "client_id": "c1", "action": "CLEAR_ALERT", "box_id": 2})
        self.assertTrue(cleared["response"]["ok"])
        self.assertFalse(self.sm.boxes[2].tamper_alert)

        # 3-strike wrong PIN -> 30s lockout -> expires after 30s
        self.assertEqual(self.sm.submit_keypad_pin("111111")["code"], "BAD_PIN_ATTEMPT")
        self.assertEqual(self.sm.submit_keypad_pin("222222")["code"], "BAD_PIN_ATTEMPT")
        lock = self.sm.submit_keypad_pin("333333")
        self.assertEqual(lock["code"], "BAD_PIN_LOCKOUT")
        self.assertEqual(len(lock["camera_requests"]), 1)
        self.assertTrue(self.sm.keypad_locked)

        self.clock.advance(31.0)
        exp = self.sm.tick_lockout()
        self.assertEqual(exp["events"][0]["type"], "LOCKOUT_EXPIRED")
        self.assertFalse(self.sm.keypad_locked)

        # Overheat alert >= 32.0 C and recovery
        hot = self.sm.set_temperature(32.5)
        self.assertEqual(hot["events"][0]["type"], "OVERHEAT_ALERT")
        cool = self.sm.set_temperature(29.8)
        self.assertEqual(cool["events"][0]["type"], "OVERHEAT_CLEARED")


class TestSafeguardsNTPAndAtomicFlash(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = str(Path(self.tmpdir.name) / "state.json")
        self._orig_tcrt_active_low = config.TCRT_ACTIVE_LOW
        config.TCRT_ACTIVE_LOW = True

    def tearDown(self):
        config.TCRT_ACTIVE_LOW = self._orig_tcrt_active_low
        self.tmpdir.cleanup()

    def test_unsynced_ntp_returns_none_timestamps(self):
        # Simulate RP2040 boot clock (2021-01-01 before ntptime.settime)
        unsynced_sm = KioskStateMachine(
            gmtime_fn=lambda: (2021, 1, 1, 0, 0, 5, 4, 1),
            state_path=self.state_path,
        )
        self.assertIsNone(unsynced_sm.to_public_state()["updated_at"])

        res = unsynced_sm.handle_command({
            "cmd_id": "r1",
            "client_id": "c1",
            "action": "RESERVE",
            "box_id": 1,
            "flat_no": "2C",
            "passcode": "9090",
        })
        self.assertIsNone(res["response"]["ts"])
        self.assertIsNone(res["response"]["booking"]["reserved_at"])
        self.assertIsNone(res["events"][0]["ts"])

        # Camera queued under unsynced clock emits captured_at=None -> webhook falls back cleanly
        unsynced_sm.submit_keypad_pin(res["response"]["booking"]["drop_pin"])
        unsynced_sm.set_door_open(1, True)
        unsynced_sm.set_parcel_present(1, 12000)
        dropped = unsynced_sm.set_door_open(1, False)
        cam_res = unsynced_sm.handle_camera_result({
            "cmd": "CAPTURE_RESULT",
            "req_id": dropped["camera_requests"][0]["req_id"],
            "ok": True,
            "url": "https://res.cloudinary.com/demo/image/upload/v1/ok.jpg",
        })
        self.assertIsNone(cam_res["media"][0]["captured_at"])

    def test_atomic_flash_persistence_and_reboot_recovery(self):
        sm1 = KioskStateMachine(
            gmtime_fn=lambda: (2026, 12, 6, 15, 0, 0, 6, 340),
            state_path=self.state_path,
        )
        res = sm1.handle_command({
            "cmd_id": "r1",
            "client_id": "c1",
            "action": "RESERVE",
            "box_id": 1,
            "flat_no": "5D",
            "passcode": "1234",
            "perishable": True,
        })
        drop_pin = res["response"]["booking"]["drop_pin"]
        # Simulate unlocked active DROP session right before power loss
        sm1.submit_keypad_pin(drop_pin)
        self.assertEqual(sm1.boxes[1].servo_angle, 90)
        sm1.save_state()

        # Reboot into fresh instance -> booking & PINs survive, lock safely resets to 0 deg
        sm2 = KioskStateMachine(
            gmtime_fn=lambda: (2026, 12, 6, 15, 0, 5, 6, 340),
            state_path=self.state_path,
            auto_load=True,
        )
        self.assertEqual(sm2.boxes[1].status, "RESERVED")
        self.assertEqual(sm2.boxes[1].booking.flat_no, "5D")
        self.assertEqual(sm2.boxes[1].booking.drop_pin, drop_pin)
        self.assertEqual(sm2.boxes[1].servo_angle, 0)
        self.assertIsNone(sm2.boxes[1].active_session)

        # Verify fallback path when os.replace is absent (MicroPython LittleFS)
        orig_replace = state_manager.os.replace
        try:
            state_manager.os = types.SimpleNamespace(
                rename=os.rename,
                remove=os.remove,
                urandom=os.urandom,
            )
            sm2.set_door_open(2, True)  # triggers save_state onto existing state.json
            self.assertTrue(Path(self.state_path).exists())
        finally:
            state_manager.os = os


class TestMQTTClientAndHardwareDrivers(unittest.TestCase):
    def test_mqtt_idle_socket_errors_never_disconnect(self):
        self.assertTrue(_is_idle_socket_error(OSError(errno.EAGAIN, "EAGAIN")))
        self.assertTrue(_is_idle_socket_error(OSError(-110, "ETIMEDOUT")))
        self.assertTrue(_is_idle_socket_error(OSError(-26880, "MBEDTLS_ERR_SSL_WANT_READ")))
        self.assertTrue(_is_idle_socket_error(ssl.SSLWantReadError()))
        self.assertFalse(_is_idle_socket_error(OSError(errno.ECONNRESET, "reset")))

        class IdleSock:
            def settimeout(self, _t):
                pass

            def read(self, _n):
                raise OSError(-26880, "MBEDTLS_ERR_SSL_WANT_READ")

        client = MQTTClient("pico-test", "broker.example.com", ssl=True)
        client.sock = IdleSock()
        self.assertIsNone(client.check_msg())

    def test_mqtt_connect_packet_includes_lwt_and_qos0_publish(self):
        client = MQTTClient("pico-w-kiosk-01", "broker.example.com", port=8883, user="u1", password="p1", ssl=True)
        client.set_last_will("smartlocker/kiosk-01/status", "offline", retain=True, qos=0)
        pkt = client._build_connect_packet(clean_session=True)
        self.assertEqual(pkt[0], 0x10)
        self.assertIn(b"MQTT", pkt)
        self.assertIn(b"smartlocker/kiosk-01/status", pkt)
        self.assertIn(b"offline", pkt)

        # Verify incoming PUBLISH dispatch via check_msg
        sent = bytearray()
        pub_payload = b'{"action":"PING"}'
        pub_body = struct.pack("!H", len(b"topic")) + b"topic" + pub_payload
        rx = bytearray(bytes([0x30, len(pub_body)]) + pub_body)

        class LoopSock:
            def settimeout(self, _t):
                pass

            def write(self, data):
                sent.extend(data)
                return len(data)

            def read(self, n):
                out = bytes(rx[:n])
                del rx[:n]
                return out

        received = []
        client.set_callback(lambda t, m: received.append((t, m)))
        client.sock = LoopSock()
        client.check_msg()
        self.assertEqual(received, [(b"topic", b'{"action":"PING"}')])

        # Large (>127 byte) QoS=0 publish encoding
        big_msg = b"x" * 200
        client.publish("smartlocker/kiosk-01/state", big_msg, retain=True, qos=0)
        self.assertEqual(sent[0], 0x31)  # PUBLISH + RETAIN, QoS 0

    def test_servo_tcrt_reed_and_uart_drivers(self):
        servo = hardware.ServoDriver(14, machine_mod=FakeMachine)
        servo.set_angle_sync(90, detach_after=True)
        self.assertEqual(servo._pwm.freq_hz, 50)
        self.assertEqual(servo._pwm.duty_history[-1], 0)  # auto-detached!
        self.assertEqual(servo._pwm.duty_history[-2], hardware.ServoDriver._angle_to_duty_u16(90))

        # Median filter rejects single 5000 spike among ~58000 readings (Active-LOW fixture)
        orig_flag = config.TCRT_ACTIVE_LOW
        config.TCRT_ACTIVE_LOW = True
        try:
            tcrt = hardware.TcrtIrSensor(26, sample_count=7, machine_mod=FakeMachine)
            tcrt.adc = FakeADC(FakePin(26), samples=[58100, 57900, 5000, 58050, 58200, 57950, 58000])
            self.assertEqual(tcrt.read_u16_median(), 58000)
            self.assertFalse(tcrt.is_parcel_present())
        finally:
            config.TCRT_ACTIVE_LOW = orig_flag

        # Reed debounce test (immediate when debounce_ms=0 + noise rejection when debounce_ms=50)
        reed = hardware.ReedSwitchMonitor(16, debounce_ms=0, machine_mod=FakeMachine)
        self.assertTrue(reed.stable_open)  # PULL_UP default 1 = open
        reed.pin._value = 0
        changed, is_open = reed.poll()
        self.assertTrue(changed)
        self.assertFalse(is_open)

        reed_debounced = hardware.ReedSwitchMonitor(16, debounce_ms=50, machine_mod=FakeMachine)
        reed_debounced.pin._value = 0
        self.assertEqual(reed_debounced.poll(), (False, True))  # First edge starts 50ms debounce
        reed_debounced.pin._value = 1  # Glitch bounces back before 50ms -> rejected
        self.assertEqual(reed_debounced.poll(), (False, True))

        # UART1 handles ESP32 bootloader chatter alongside valid JSON line
        cam = hardware.CamUartLink(machine_mod=FakeMachine)
        cam.send_json({"cmd": "PING", "req_id": "t1"})
        self.assertIn(b'"cmd": "PING"', bytes(cam.uart.tx_log))
        cam.uart.rx_queue.extend(
            b"ets Jul 29 2019 boot log noise\r\n"
            b'{"cmd":"CAPTURE_RESULT","req_id":"r1","ok":true,"url":"https://x.test/1.jpg"}\n'
        )
        msgs = cam.poll_messages()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["url"], "https://x.test/1.jpg")

    def test_wifi_portal_form_parser_and_secrets_persistence(self):
        form = wifi_portal.parse_form_urlencoded(
            "wifi_ssid=Home+Net&wifi_password=p%40ss%2B1&emqx_host=test.emqxsl.com&emqx_port=8883&kiosk_id=kiosk-01"
        )
        self.assertEqual(form["wifi_ssid"], "Home Net")
        self.assertEqual(form["wifi_password"], "p@ss+1")

        with tempfile.TemporaryDirectory() as tmp:
            spath = str(Path(tmp) / "secrets.json")
            wifi_portal.save_secrets(form, path=spath)
            loaded = wifi_portal.load_secrets(path=spath)
            self.assertEqual(loaded["emqx_host"], "test.emqxsl.com")


class TestV81HardwareHardening(unittest.TestCase):
    def test_tcrt_active_high_toggle_for_3pin_line_tracker(self):
        orig_flag = config.TCRT_ACTIVE_LOW
        try:
            config.TCRT_ACTIVE_LOW = False
            self.assertFalse(config.is_parcel_adc(500))
            self.assertTrue(config.is_parcel_adc(64000))

            tcrt = hardware.TcrtIrSensor(26, sample_count=5, machine_mod=FakeMachine)
            tcrt.adc = FakeADC(FakePin(26), samples=[64200, 64500, 64100, 64300, 64400])
            self.assertTrue(tcrt.is_parcel_present())

            with tempfile.TemporaryDirectory() as tmp:
                sm = KioskStateMachine(state_path=str(Path(tmp) / "st.json"), auto_load=False)
                r = sm.handle_command({
                    "cmd_id": "r-ah", "client_id": "c1", "action": "RESERVE",
                    "box_id": 1, "flat_no": "4B", "passcode": "1234", "perishable": False,
                })
                sm.submit_keypad_pin(r["response"]["booking"]["drop_pin"])
                sm.set_door_open(1, True)
                sm.set_parcel_present(1, 64500)  # Active-HIGH parcel reading!
                closed = sm.set_door_open(1, False)
                self.assertEqual(sm.boxes[1].status, "OCCUPIED")
                self.assertEqual(closed["events"][0]["type"], "PARCEL_DROPPED")
        finally:
            config.TCRT_ACTIVE_LOW = orig_flag

    def test_ds18b20_rejects_mid_run_85c_reset_artifact(self):
        import asyncio

        class FakeOW:
            def __init__(self, _pin):
                pass

        class FakeDS:
            def __init__(self, _ow):
                self.val = 85.0
            def scan(self):
                return [b"\x28\x01\x02\x03\x04\x05\x06\x07"]
            def convert_temp(self):
                pass
            def read_temp(self, _rom):
                return self.val

        ow_mod = types.SimpleNamespace(OneWire=FakeOW)
        ds_mod = types.SimpleNamespace(DS18X20=FakeDS)
        ts = hardware.TempSensor(2, machine_mod=FakeMachine, onewire_mod=ow_mod, ds18x20_mod=ds_mod)

        orig_sleep = hardware.asyncio.sleep
        async def _fast_sleep(_s):
            pass

        async def _run():
            ts._ds.val = 85.0
            r1 = await ts.read_temp_c()
            ts._ds.val = 26.5
            r2 = await ts.read_temp_c()
            ts._ds.val = 85.0  # mid-run loose wire power-on-reset glitch
            r3 = await ts.read_temp_c()
            return r1, r2, r3

        hardware.asyncio.sleep = _fast_sleep
        try:
            r1, r2, r3 = asyncio.run(_run())
        finally:
            hardware.asyncio.sleep = orig_sleep

        self.assertIsNone(r1)
        self.assertEqual(r2, 26.5)
        self.assertIsNone(r3)

    def test_staggered_camera_capture_defers_uart_until_after_servo_detach(self):
        import asyncio
        import mqtt_client

        sent_at = []

        class FakeCam:
            def send_json(self, req):
                sent_at.append((asyncio.get_running_loop().time(), req))

        sm = KioskStateMachine(auto_load=False)
        bridge = mqtt_client.PicoMqttBridge(
            secrets={"emqx_host": "test.emqxsl.com", "kiosk_id": "kiosk-01"},
            state_machine=sm,
            cam_uart=FakeCam(),
        )

        async def _run():
            t0 = asyncio.get_running_loop().time()
            bridge.emit_result(
                {"camera_requests": [{"cmd": "CAPTURE", "req_id": "stag1", "box_id": 1, "kind": "DROP_OFF"}]},
                delay_camera_ms=60,
            )
            self.assertEqual(len(sent_at), 0)  # Must NOT fire immediately while servo is moving
            await asyncio.sleep(0.10)
            self.assertEqual(len(sent_at), 1)
            self.assertGreaterEqual(sent_at[0][0] - t0, 0.045)
            self.assertEqual(sent_at[0][1]["req_id"], "stag1")

        asyncio.run(_run())

    def test_fast_slam_door_close_samples_fresh_ir_before_drop_check(self):
        import asyncio
        import main as pico_main

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                orig_state_file = config.STATE_FILE
                orig_detach = config.SERVO_DETACH_MS
                orig_stagger = config.CAMERA_STAGGER_MS
                orig_tcrt = config.TCRT_ACTIVE_LOW
                config.STATE_FILE = str(Path(tmp) / "st.json")
                config.SERVO_DETACH_MS = 10
                config.CAMERA_STAGGER_MS = 20
                config.TCRT_ACTIVE_LOW = True

                orig_machine = sys.modules.get("machine")
                orig_ow = sys.modules.get("onewire")
                orig_ds = sys.modules.get("ds18x20")
                sys.modules["machine"] = FakeMachine
                sys.modules["onewire"] = types.SimpleNamespace(OneWire=lambda _p: None)
                sys.modules["ds18x20"] = types.SimpleNamespace(DS18X20=lambda _ow: types.SimpleNamespace(scan=lambda: [], convert_temp=lambda: None, read_temp=lambda _r: 25.0))
                try:
                    oled = hardware.OledDisplay(machine_mod=FakeMachine)
                    app = pico_main.PicoVaultApp(
                        {"wifi_ssid": "x", "emqx_host": "test.emqxsl.com", "kiosk_id": "kiosk-01"},
                        oled,
                    )
                    r = app.sm.handle_command({
                        "cmd_id": "fs1", "client_id": "c1", "action": "RESERVE",
                        "box_id": 1, "flat_no": "4B", "passcode": "1234", "perishable": False,
                    })
                    app.sm.submit_keypad_pin(r["response"]["booking"]["drop_pin"])
                    app._sync_servos_to_state()
                    app._handle_door_transition(1, True)

                    # Box state STILL has stale empty reading (58000) because 200ms IR loop hasn't run yet!
                    app.sm.boxes[1].update_adc(58000)
                    self.assertFalse(app.sm.boxes[1].parcel_present)

                    # Courier drops parcel and slams door immediately -> hardware ADC now reads 13000
                    app.tcrts[1].adc = FakeADC(FakePin(26), samples=[13000] * 7)
                    res_close = app._handle_door_transition(1, False)
                    await asyncio.sleep(0.04)

                    self.assertEqual(app.sm.boxes[1].status, "OCCUPIED")
                    self.assertEqual(res_close["events"][0]["type"], "PARCEL_DROPPED")
                finally:
                    config.STATE_FILE = orig_state_file
                    config.SERVO_DETACH_MS = orig_detach
                    config.CAMERA_STAGGER_MS = orig_stagger
                    config.TCRT_ACTIVE_LOW = orig_tcrt
                    if orig_machine is None:
                        sys.modules.pop("machine", None)
                    else:
                        sys.modules["machine"] = orig_machine
                    if orig_ow is None:
                        sys.modules.pop("onewire", None)
                    else:
                        sys.modules["onewire"] = orig_ow
                    if orig_ds is None:
                        sys.modules.pop("ds18x20", None)
                    else:
                        sys.modules["ds18x20"] = orig_ds

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
