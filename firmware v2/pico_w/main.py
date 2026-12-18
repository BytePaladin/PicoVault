"""PicoVault v8 Raspberry Pi Pico W entry point."""

import gc
import time

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

import config
from hardware import (
    CamUartLink,
    MatrixKeypad,
    OledDisplay,
    ReedSwitchMonitor,
    ServoDriver,
    TcrtIrSensor,
    TempSensor,
)
from mqtt_client import PicoMqttBridge
from state_manager import KioskStateMachine, utc_now_iso
from wifi_portal import connect_wifi, load_secrets, start_setup_portal


def _sync_ntp():
    try:
        import ntptime
        ntptime.timeout = 5
        ntptime.settime()
        return True
    except Exception:
        return False


class PicoVaultApp:
    """Coordinates hardware drivers, state machine, UART1 ESP32-S3 link, and MQTTS."""

    def __init__(self, secrets, oled):
        self.secrets = secrets
        self.oled = oled
        self.kiosk_id = str(secrets.get("kiosk_id") or config.DEFAULT_KIOSK_ID)

        self.sm = KioskStateMachine(
            kiosk_id=self.kiosk_id,
            state_path=config.STATE_FILE,
            auto_load=True,
        )

        self.servos = {
            1: ServoDriver(config.BOX_PINS[1]["servo_pin"]),
            2: ServoDriver(config.BOX_PINS[2]["servo_pin"]),
        }
        self.reeds = {
            1: ReedSwitchMonitor(config.BOX_PINS[1]["reed_pin"]),
            2: ReedSwitchMonitor(config.BOX_PINS[2]["reed_pin"]),
        }
        self.tcrts = {
            1: TcrtIrSensor(config.BOX_PINS[1]["tcrt_pin"]),
            2: TcrtIrSensor(config.BOX_PINS[2]["tcrt_pin"]),
        }
        self.temp_sensor = TempSensor(config.DS18B20_PIN)
        self.keypad = MatrixKeypad()
        self.cam_uart = CamUartLink()

        self.mqtt = PicoMqttBridge(
            secrets=secrets,
            state_machine=self.sm,
            cam_uart=self.cam_uart,
        )

        self.pin_buf = ""
        self.banner = ""
        self._last_published_adc = {1: config.TCRT_EMPTY_ADC_NOMINAL, 2: config.TCRT_EMPTY_ADC_NOMINAL}
        self._sync_initial_sensors()

    def _sync_initial_sensors(self):
        """Ensure servos are locked at boot and state matches live reed + TCRT sensors."""
        for bid in (1, 2):
            self.servos[bid].set_angle_sync(0, detach_after=True)
            self.sm.boxes[bid].door_open = self.reeds[bid].read_raw_open()
            adc = self.tcrts[bid].read_u16_median()
            self.sm.boxes[bid].update_adc(adc)
            self._last_published_adc[bid] = adc

    def _sync_servos_to_state(self):
        moved = False
        for bid in (1, 2):
            target = self.sm.boxes[bid].servo_angle
            if self.servos[bid].current_angle != target:
                asyncio.create_task(self.servos[bid].set_angle(target))
                moved = True
        return moved

    async def task_keypad_and_oled(self):
        tick_count = 0
        while True:
            key, hold_portal = self.keypad.poll()
            if hold_portal:
                self.oled.show_lines(("Setup Triggered", "Starting AP...", config.AP_SSID, ""))
                await start_setup_portal(oled=self.oled)
                return

            if key is not None:
                if key == "*":
                    self.pin_buf = ""
                    self.banner = "PIN cleared"
                elif key == "C":
                    self.pin_buf = self.pin_buf[:-1]
                elif key == "#":
                    if len(self.pin_buf) == config.PIN_LENGTH:
                        res = self.sm.submit_keypad_pin(self.pin_buf)
                        self.pin_buf = ""
                        self.banner = res.get("code", "")
                        moved = self._sync_servos_to_state()
                        self.mqtt.emit_result(res, delay_camera_ms=config.CAMERA_STAGGER_MS if moved else 0)
                    else:
                        self.banner = "Need 6 digits"
                elif key in "0123456789":
                    if len(self.pin_buf) < config.PIN_LENGTH:
                        self.pin_buf += key
                    self.banner = ""
                    if len(self.pin_buf) == config.PIN_LENGTH:
                        # Auto-submit as soon as 6th digit is entered for fast UX
                        res = self.sm.submit_keypad_pin(self.pin_buf)
                        self.pin_buf = ""
                        self.banner = res.get("code", "")
                        moved = self._sync_servos_to_state()
                        self.mqtt.emit_result(res, delay_camera_ms=config.CAMERA_STAGGER_MS if moved else 0)

                self.oled.render_status(self.sm, self.mqtt.connected, self.pin_buf, self.banner)

            tick_count += 1
            if tick_count >= 10:  # ~250ms periodic OLED refresh
                tick_count = 0
                self.oled.render_status(self.sm, self.mqtt.connected, self.pin_buf, self.banner)

            await asyncio.sleep(config.KEYPAD_SCAN_MS / 1000.0)

    def _handle_door_transition(self, bid, is_open):
        """Handle debounced reed edge: sample fresh IR immediately on door close to prevent fast-slam race."""
        if not is_open:
            adc = self.tcrts[bid].read_u16_median()
            self.sm.boxes[bid].update_adc(adc)
            self._last_published_adc[bid] = adc
        res = self.sm.set_door_open(bid, is_open)
        moved = self._sync_servos_to_state()
        self.mqtt.emit_result(res, delay_camera_ms=config.CAMERA_STAGGER_MS if moved else 0)
        if res.get("events"):
            self.banner = res["events"][0]["type"]
        return res

    async def task_sensors(self):
        ir_cycle = 0
        while True:
            for bid in (1, 2):
                changed, is_open = self.reeds[bid].poll()
                if changed:
                    self._handle_door_transition(bid, is_open)

            ir_cycle += 1
            if ir_cycle >= 5:  # Sample TCRT5000 every ~200ms
                ir_cycle = 0
                for bid in (1, 2):
                    adc = self.tcrts[bid].read_u16_median()
                    prev_present = self.sm.boxes[bid].parcel_present
                    new_present = config.is_parcel_adc(adc)
                    delta = abs(adc - self._last_published_adc[bid])
                    if (new_present != prev_present) or delta >= 2500:
                        res = self.sm.set_parcel_present(bid, adc, emit_event=(new_present != prev_present))
                        self._last_published_adc[bid] = adc
                        self.mqtt.emit_result(res)
                    else:
                        self.sm.boxes[bid].update_adc(adc)

            await asyncio.sleep(0.04)

    async def task_uart_camera(self):
        while True:
            for msg in self.cam_uart.poll_messages():
                if msg.get("cmd") == "CAPTURE_RESULT":
                    res = self.sm.handle_camera_result(msg)
                    self.mqtt.emit_result(res)
            await asyncio.sleep(0.05)

    async def task_temp_and_timers(self):
        elapsed_temp = 0
        elapsed_ntp = 0
        while True:
            await asyncio.sleep(1.0)
            elapsed_temp += 1
            elapsed_ntp += 1

            lock_res = self.sm.tick_lockout()
            if lock_res.get("events") or lock_res.get("state_changed"):
                self.mqtt.emit_result(lock_res)

            if elapsed_temp >= config.TEMP_POLL_INTERVAL_S:
                elapsed_temp = 0
                val = await self.temp_sensor.read_temp_c()
                if val is not None:
                    t_res = self.sm.set_temperature(val)
                    self.mqtt.emit_result(t_res)

            if utc_now_iso() is None and elapsed_ntp >= config.NTP_RETRY_INTERVAL_S:
                elapsed_ntp = 0
                _sync_ntp()

    async def task_mqtt(self, wlan):
        while True:
            if not self.mqtt.connected:
                if not wlan.isconnected():
                    wlan.connect(self.secrets["wifi_ssid"], self.secrets.get("wifi_password", ""))
                    await asyncio.sleep(3.0)
                    continue
                try:
                    self.mqtt.connect()
                except Exception:
                    self.mqtt.mark_disconnected()
                    await asyncio.sleep(self.mqtt.next_backoff_s())
                    continue

            self.mqtt.poll_once()
            await asyncio.sleep(0.05)

    async def run(self, wlan):
        self.oled.render_status(self.sm, False, "", "Boot ready")
        await asyncio.gather(
            self.task_keypad_and_oled(),
            self.task_sensors(),
            self.task_uart_camera(),
            self.task_temp_and_timers(),
            self.task_mqtt(wlan),
        )


async def main_async():
    oled = OledDisplay()
    oled.show_lines(("PicoVault v8", "Booting RP2040", "", ""))

    # Check if operator holds '*' during initial boot window to enter Wi-Fi AP setup
    keypad = MatrixKeypad()
    if keypad.scan_raw() == "*":
        held_ms = 0
        oled.show_lines(("Hold * 5s", "for Wi-Fi Setup", "", ""))
        while held_ms < config.PORTAL_HOLD_MS and keypad.scan_raw() == "*":
            await asyncio.sleep(0.1)
            held_ms += 100
        if held_ms >= config.PORTAL_HOLD_MS:
            await start_setup_portal(oled=oled)
            return

    secrets = load_secrets()
    if secrets is None:
        await start_setup_portal(oled=oled)
        return

    ok, wlan = await connect_wifi(
        secrets["wifi_ssid"],
        secrets.get("wifi_password", ""),
        timeout_s=config.WIFI_CONNECT_TIMEOUT_S,
        oled=oled,
    )
    if not ok:
        await start_setup_portal(oled=oled)
        return

    oled.show_lines(("Wi-Fi Connected", wlan.ifconfig()[0], "Syncing NTP...", ""))
    _sync_ntp()
    gc.collect()

    app = PicoVaultApp(secrets, oled)
    await app.run(wlan)


def main():
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
