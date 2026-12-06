"""MicroPython RP2040 hardware drivers for SG90, MC-38, TCRT5000, DS18B20, 4x4 Keypad, OLED, and UART1."""

import time

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

try:
    import ujson as json
except ImportError:
    import json

import config


def _ticks_ms():
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.monotonic() * 1000)


def _ticks_diff(a, b):
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(a, b)
    return a - b


class ServoDriver:
    """50 Hz SG90 servo controller with automatic PWM detach to eliminate jitter and brownouts."""

    def __init__(self, pin_num, machine_mod=None):
        if machine_mod is None:
            import machine as machine_mod
        self.pin_num = pin_num
        self._pwm = machine_mod.PWM(machine_mod.Pin(pin_num))
        self._pwm.freq(config.SERVO_FREQ_HZ)
        self.current_angle = 0
        self._move_gen = 0
        self.detach()

    @staticmethod
    def _angle_to_duty_u16(angle):
        us = config.SERVO_UNLOCK_US if int(angle) >= 45 else config.SERVO_LOCK_US
        return int((us * 65535) // 20000)

    def set_angle_sync(self, angle, detach_after=True):
        self.current_angle = 90 if int(angle) >= 45 else 0
        self._pwm.duty_u16(self._angle_to_duty_u16(self.current_angle))
        if detach_after:
            if hasattr(time, "sleep_ms"):
                time.sleep_ms(config.SERVO_DETACH_MS)
            else:
                time.sleep(config.SERVO_DETACH_MS / 1000.0)
            self.detach()

    async def set_angle(self, angle):
        self.current_angle = 90 if int(angle) >= 45 else 0
        self._move_gen += 1
        gen = self._move_gen
        self._pwm.duty_u16(self._angle_to_duty_u16(self.current_angle))
        await asyncio.sleep(config.SERVO_DETACH_MS / 1000.0)
        if gen == self._move_gen:
            self.detach()

    def detach(self):
        self._pwm.duty_u16(0)


class ReedSwitchMonitor:
    """Debounced MC-38 magnetic reed switch input (PULL_UP: 0=Closed, 1=Open)."""

    def __init__(self, pin_num, debounce_ms=config.REED_DEBOUNCE_MS, machine_mod=None):
        if machine_mod is None:
            import machine as machine_mod
        self.pin = machine_mod.Pin(pin_num, machine_mod.Pin.IN, machine_mod.Pin.PULL_UP)
        self.debounce_ms = debounce_ms
        raw = bool(self.pin.value())
        self.stable_open = raw
        self._pending_open = raw
        self._changed_at_ms = _ticks_ms()

    def read_raw_open(self):
        return bool(self.pin.value())

    def poll(self):
        """Return (changed, is_open) after debounce window has settled."""
        now = _ticks_ms()
        raw = bool(self.pin.value())
        if raw != self._pending_open:
            self._pending_open = raw
            self._changed_at_ms = now
            if self.debounce_ms > 0:
                return False, self.stable_open

        if raw != self.stable_open and _ticks_diff(now, self._changed_at_ms) >= self.debounce_ms:
            self.stable_open = raw
            return True, self.stable_open

        return False, self.stable_open


class TcrtIrSensor:
    """Analog TCRT5000 reflective IR floor sensor with median filtering over read_u16()."""

    def __init__(self, pin_num, sample_count=config.TCRT_SAMPLE_COUNT, machine_mod=None):
        if machine_mod is None:
            import machine as machine_mod
        self.adc = machine_mod.ADC(machine_mod.Pin(pin_num))
        self.sample_count = max(1, int(sample_count))

    def read_u16_median(self):
        samples = []
        for _ in range(self.sample_count):
            samples.append(int(self.adc.read_u16()))
            if hasattr(time, "sleep_us"):
                time.sleep_us(250)
        samples.sort()
        return samples[len(samples) // 2]

    def is_parcel_present(self):
        return self.read_u16_median() <= config.TCRT_THRESHOLD_U16


class TempSensor:
    """Non-blocking DS18B20 1-Wire temperature probe on GP2."""

    def __init__(self, pin_num=config.DS18B20_PIN, machine_mod=None, onewire_mod=None, ds18x20_mod=None):
        if machine_mod is None:
            import machine as machine_mod
        if onewire_mod is None:
            import onewire as onewire_mod
        if ds18x20_mod is None:
            import ds18x20 as ds18x20_mod

        self._ow = onewire_mod.OneWire(machine_mod.Pin(pin_num))
        self._ds = ds18x20_mod.DS18X20(self._ow)
        self.roms = self._ds.scan()
        self.last_valid_c = None
        self._first_read_done = False

    def rescan(self):
        self.roms = self._ds.scan()
        return self.roms

    async def read_temp_c(self):
        """Perform non-blocking 750 ms DS18B20 conversion and return filtered Celsius float or None."""
        if not self.roms:
            self.rescan()
        if not self.roms:
            return None

        try:
            self._ds.convert_temp()
            await asyncio.sleep(0.75)
            val = self._ds.read_temp(self.roms[0])
        except Exception:
            return None

        if val is None or val < -40.0 or val > 125.0:
            return None

        # Discard single power-on-reset 85.0 C artifact on initial conversion
        if not self._first_read_done and abs(val - 85.0) < 0.05:
            self._first_read_done = True
            return None

        self._first_read_done = True
        self.last_valid_c = round(float(val), 2)
        return self.last_valid_c


class MatrixKeypad:
    """4x4 matrix keypad scanner with high-Z inactive rows, debounce, and 5s '*' hold detection."""

    def __init__(
        self,
        row_pins=config.KEYPAD_ROW_PINS,
        col_pins=config.KEYPAD_COL_PINS,
        key_map=config.KEYPAD_MAP,
        debounce_ms=config.KEYPAD_DEBOUNCE_MS,
        hold_ms=config.PORTAL_HOLD_MS,
        machine_mod=None,
    ):
        if machine_mod is None:
            import machine as machine_mod
        self._machine = machine_mod
        self.key_map = key_map
        self.debounce_ms = debounce_ms
        self.hold_ms = hold_ms

        self.rows = [machine_mod.Pin(p, machine_mod.Pin.IN) for p in row_pins]
        self.cols = [machine_mod.Pin(p, machine_mod.Pin.IN, machine_mod.Pin.PULL_UP) for p in col_pins]

        self._raw_key = None
        self._raw_since_ms = _ticks_ms()
        self._active_key = None
        self._active_since_ms = _ticks_ms()
        self._hold_fired = False

    def scan_raw(self):
        pressed = None
        for r_idx, r_pin in enumerate(self.rows):
            r_pin.init(self._machine.Pin.OUT, value=0)
            for c_idx, c_pin in enumerate(self.cols):
                if c_pin.value() == 0:
                    pressed = self.key_map[r_idx][c_idx]
                    break
            r_pin.init(self._machine.Pin.IN)
            if pressed is not None:
                break
        return pressed

    def poll(self):
        """Return (new_key_press_or_None, star_hold_triggered_bool)."""
        now = _ticks_ms()
        key = self.scan_raw()

        if key != self._raw_key:
            self._raw_key = key
            self._raw_since_ms = now
            if key is None:
                self._active_key = None
                self._hold_fired = False
            return None, False

        # Debounce settle
        if _ticks_diff(now, self._raw_since_ms) < self.debounce_ms:
            return None, False

        new_press = None
        if key != self._active_key:
            self._active_key = key
            self._active_since_ms = now
            self._hold_fired = False
            if key is not None:
                new_press = key

        hold_triggered = False
        if (
            self._active_key == "*"
            and not self._hold_fired
            and _ticks_diff(now, self._active_since_ms) >= self.hold_ms
        ):
            self._hold_fired = True
            hold_triggered = True

        return new_press, hold_triggered


class OledDisplay:
    """128x64 SSD1306 HUD wrapper with safe no-op degradation if OLED is disconnected."""

    def __init__(
        self,
        i2c_id=config.OLED_I2C_ID,
        sda_pin=config.OLED_SDA_PIN,
        scl_pin=config.OLED_SCL_PIN,
        addr=config.OLED_ADDR,
        machine_mod=None,
    ):
        self.oled = None
        try:
            if machine_mod is None:
                import machine as machine_mod
            from lib.ssd1306 import SSD1306_I2C

            i2c = machine_mod.I2C(
                i2c_id,
                sda=machine_mod.Pin(sda_pin),
                scl=machine_mod.Pin(scl_pin),
                freq=400000,
            )
            if addr in i2c.scan():
                self.oled = SSD1306_I2C(config.OLED_WIDTH, config.OLED_HEIGHT, i2c, addr=addr)
        except Exception:
            self.oled = None

    def show_lines(self, lines):
        if self.oled is None:
            return
        try:
            self.oled.fill(0)
            y = 0
            for line in lines[:6]:
                self.oled.text(str(line)[:16], 0, y, 1)
                y += 10
            self.oled.show()
        except Exception:
            pass

    def render_status(self, sm, mqtt_ok, pin_buf="", banner=""):
        if self.oled is None:
            return
        b1 = sm.boxes[1]
        b2 = sm.boxes[2]

        def _tag(b):
            if b.tamper_alert:
                return "TAMPR"
            if b.status == "AVAILABLE":
                return "AVAIL"
            if b.status == "RESERVED":
                return "RESV"
            return "OCCUP"

        hdr = "%s %s" % (sm.kiosk_id[:9], "MQTT" if mqtt_ok else "OFF ")
        line2 = "B1:%s  %.1fC" % (_tag(b1), sm.temp_c)
        line3 = "B2:%s  %s" % (_tag(b2), "HOT!" if sm.overheat_alert else "OK  ")

        if sm.keypad_locked:
            line4 = "LOCKED: %ds" % sm.keypad_lockout_remaining_s
        elif pin_buf:
            line4 = "PIN: " + ("*" * len(pin_buf)) + "_" * (config.PIN_LENGTH - len(pin_buf))
        else:
            line4 = "Enter 6-dig PIN"

        line5 = banner[:16] if banner else "* Clr | # Enter"
        line6 = "Hold * 5s: Setup"
        self.show_lines((hdr, line2, line3, line4, line5, line6))


class CamUartLink:
    """Newline-delimited JSON UART1 bridge between Pico W and ESP32-S3 CAM."""

    def __init__(
        self,
        uart_id=config.UART_ID,
        baud=config.UART_BAUD,
        tx_pin=config.UART_TX_PIN,
        rx_pin=config.UART_RX_PIN,
        machine_mod=None,
    ):
        if machine_mod is None:
            import machine as machine_mod
        self.uart = machine_mod.UART(
            uart_id,
            baudrate=baud,
            tx=machine_mod.Pin(tx_pin),
            rx=machine_mod.Pin(rx_pin),
        )
        self._rx_buf = bytearray()

    def send_json(self, obj):
        raw = (json.dumps(obj) + "\n").encode("utf-8")
        self.uart.write(raw)

    def poll_messages(self):
        """Read available UART bytes and return list of parsed JSON dict messages."""
        messages = []
        avail = self.uart.any() if hasattr(self.uart, "any") else 0
        if avail:
            chunk = self.uart.read(avail)
            if chunk:
                for b in chunk:
                    if b == 10:  # '\n'
                        line_bytes = bytes(self._rx_buf).strip()
                        self._rx_buf = bytearray()
                        if line_bytes.startswith(b"{") and line_bytes.endswith(b"}"):
                            try:
                                parsed = json.loads(line_bytes.decode("utf-8"))
                                if isinstance(parsed, dict):
                                    messages.append(parsed)
                            except Exception:
                                pass
                    elif b != 13:  # ignore '\r'
                        if len(self._rx_buf) < config.UART_MAX_LINE_BYTES:
                            self._rx_buf.append(b)
                        else:
                            # Overflow protection on corrupted noise: discard line buffer
                            self._rx_buf = bytearray()
        return messages
