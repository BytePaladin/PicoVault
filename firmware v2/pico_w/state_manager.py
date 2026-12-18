"""Pure MicroPython RP2040 state arbitrator with atomic Flash persistence and zero-RAM camera offload."""

import os
import time

try:
    import ujson as json
except ImportError:
    import json

import config


def _default_clock():
    """Return monotonic elapsed seconds safe across RP2040 ticks_ms wrap and CPython."""
    if hasattr(time, "ticks_ms") and hasattr(time, "ticks_diff"):
        state = {"last": time.ticks_ms(), "total_ms": 0}

        def _mp_clock():
            now = time.ticks_ms()
            delta = time.ticks_diff(now, state["last"])
            if delta > 0:
                state["total_ms"] += delta
            state["last"] = now
            return state["total_ms"] / 1000.0

        return _mp_clock
    return time.monotonic


def utc_now_iso(gmtime_fn=None):
    """Return ISO-8601 UTC timestamp, or None when NTP clock is not yet synced (year < 2025)."""
    fn = gmtime_fn if gmtime_fn is not None else time.gmtime
    tm = fn()
    year = int(tm[0])
    if year < 2025:
        return None
    return "%04d-%02d-%02dT%02d:%02d:%02dZ" % (
        year,
        int(tm[1]),
        int(tm[2]),
        int(tm[3]),
        int(tm[4]),
        int(tm[5]),
    )


def _rand_bytes(n):
    try:
        return os.urandom(n)
    except Exception:
        # Defensive PRNG fallback if os.urandom is unavailable in a minimal stub
        return bytes([((time.ticks_ms() if hasattr(time, "ticks_ms") else int(time.time() * 1000)) >> (i * 3)) & 0xFF for i in range(n)])


def _rand_hex(nbytes, upper=False):
    raw = _rand_bytes(nbytes)
    fmt = "%02X" if upper else "%02x"
    return "".join(fmt % b for b in raw)


def generate_6digit_pin():
    """Generate an unbiased 6-digit numeric PIN string using hardware RNG."""
    limit = 4294000000  # Largest multiple of 1,000,000 below 2^32
    while True:
        raw = _rand_bytes(4)
        val = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
        if val < limit:
            return "%06d" % (val % 1000000)


class BookingRecord:
    def __init__(
        self,
        booking_id,
        box_id,
        flat_no,
        passcode,
        perishable,
        drop_pin,
        pickup_pin,
        drop_pin_used=False,
        reserved_at=None,
        occupied_at=None,
        photo_count=0,
        set_reserved_now=True,
    ):
        self.booking_id = booking_id
        self.box_id = int(box_id)
        self.flat_no = flat_no
        self.passcode = passcode
        self.perishable = bool(perishable)
        self.drop_pin = drop_pin
        self.pickup_pin = pickup_pin
        self.drop_pin_used = bool(drop_pin_used)
        self.reserved_at = reserved_at if reserved_at is not None else (utc_now_iso() if set_reserved_now else None)
        self.occupied_at = occupied_at
        self.photo_count = int(photo_count)

    def to_private_dict(self, status):
        return {
            "booking_id": self.booking_id,
            "box_id": self.box_id,
            "flat_no": self.flat_no,
            "perishable": self.perishable,
            "status": status,
            "drop_pin": self.drop_pin,
            "pickup_pin": self.pickup_pin,
            "drop_pin_used": self.drop_pin_used,
            "reserved_at": self.reserved_at,
            "occupied_at": self.occupied_at,
            "photos": [],
        }

    def to_flash_dict(self):
        return {
            "booking_id": self.booking_id,
            "box_id": self.box_id,
            "flat_no": self.flat_no,
            "passcode": self.passcode,
            "perishable": self.perishable,
            "drop_pin": self.drop_pin,
            "pickup_pin": self.pickup_pin,
            "drop_pin_used": self.drop_pin_used,
            "reserved_at": self.reserved_at,
            "occupied_at": self.occupied_at,
            "photo_count": self.photo_count,
        }

    @classmethod
    def from_flash_dict(cls, data):
        return cls(
            booking_id=str(data["booking_id"]),
            box_id=int(data["box_id"]),
            flat_no=str(data["flat_no"]),
            passcode=str(data["passcode"]),
            perishable=bool(data.get("perishable", False)),
            drop_pin=data.get("drop_pin"),
            pickup_pin=str(data["pickup_pin"]),
            drop_pin_used=bool(data.get("drop_pin_used", False)),
            reserved_at=data.get("reserved_at"),
            occupied_at=data.get("occupied_at"),
            photo_count=int(data.get("photo_count", 0)),
            set_reserved_now=False,
        )


class BoxState:
    def __init__(self, box_id):
        self.box_id = int(box_id)
        self.status = "AVAILABLE"          # AVAILABLE | RESERVED | OCCUPIED
        self.servo_angle = 0               # 0 = Locked, 90 = Unlocked
        self.door_open = False
        self.adc_raw = config.TCRT_EMPTY_ADC_NOMINAL
        self.parcel_present = False
        self.tamper_alert = False
        self.active_session = None         # None | "DROP" | "PICKUP"
        self.booking = None
        self.last_empty_drop_at = None

    def update_adc(self, adc_raw):
        clamped = int(adc_raw)
        if clamped < 0:
            clamped = 0
        elif clamped > 65535:
            clamped = 65535
        self.adc_raw = clamped
        self.parcel_present = config.is_parcel_adc(clamped)

    def to_public_dict(self):
        """Public retained MQTT state: NEVER exposes PINs, passcodes, or photo URLs."""
        pins = config.PINOUT[self.box_id]
        b = self.booking
        return {
            "box_id": self.box_id,
            "status": self.status,
            "servo_angle": self.servo_angle,
            "door_open": self.door_open,
            "parcel_present": self.parcel_present,
            "adc_raw": self.adc_raw,
            "adc_threshold": config.TCRT_THRESHOLD_U16,
            "tamper_alert": self.tamper_alert,
            "unlock_session": self.active_session,
            "flat_no": b.flat_no if b is not None else None,
            "perishable": b.perishable if b is not None else False,
            "booking_id": b.booking_id if b is not None else None,
            "photo_count": b.photo_count if b is not None else 0,
            "reserved_at": b.reserved_at if b is not None else None,
            "occupied_at": b.occupied_at if b is not None else None,
            "last_empty_drop_at": self.last_empty_drop_at,
            "pins": pins,
        }

    def to_flash_dict(self):
        return {
            "box_id": self.box_id,
            "status": self.status,
            "tamper_alert": self.tamper_alert,
            "last_empty_drop_at": self.last_empty_drop_at,
            "booking": self.booking.to_flash_dict() if self.booking is not None else None,
        }


class KioskStateMachine:
    """Deterministic RP2040 state arbitrator with atomic Flash persistence and UART camera offload."""

    def __init__(
        self,
        kiosk_id=config.DEFAULT_KIOSK_ID,
        clock=None,
        gmtime_fn=None,
        initial_temp_c=24.5,
        state_path=config.STATE_FILE,
        auto_load=False,
    ):
        self.kiosk_id = kiosk_id
        self._clock = clock if clock is not None else _default_clock()
        self._gmtime = gmtime_fn
        self.state_path = state_path
        self.started_at = self._clock()
        self.temp_c = round(float(initial_temp_c), 2)
        self.overheat_alert = self.temp_c >= config.OVERHEAT_THRESHOLD_C
        self.boxes = {1: BoxState(1), 2: BoxState(2)}
        self.bad_pin_attempts = 0
        self.lockout_until = None
        self.security_photo_count = 0
        self._pending_captures = {}  # req_id -> metadata dict (max ~8 items, tiny RAM footprint)

        if auto_load and self.state_path:
            self.load_state()

    @property
    def keypad_lockout_remaining_s(self):
        if self.lockout_until is None:
            return 0
        rem = self.lockout_until - self._clock()
        if rem <= 0:
            self.lockout_until = None
            return 0
        return int(rem + 0.999)

    @property
    def keypad_locked(self):
        return self.keypad_lockout_remaining_s > 0

    def _iso_now(self):
        return utc_now_iso(self._gmtime)

    # ------------------------------------------------------------------
    # Atomic Flash Persistence (state.json)
    # ------------------------------------------------------------------
    def save_state(self):
        """Atomically persist durable booking and tamper state to Flash."""
        if not self.state_path:
            return False

        payload = {
            "version": 1,
            "kiosk_id": self.kiosk_id,
            "security_photo_count": self.security_photo_count,
            "boxes": {
                "1": self.boxes[1].to_flash_dict(),
                "2": self.boxes[2].to_flash_dict(),
            },
        }
        tmp_path = self.state_path + ".tmp"
        raw = json.dumps(payload)

        f = open(tmp_path, "w")
        try:
            f.write(raw)
            if hasattr(f, "flush"):
                f.flush()
        finally:
            f.close()

        if hasattr(os, "sync"):
            try:
                os.sync()
            except Exception:
                pass

        if hasattr(os, "replace"):
            os.replace(tmp_path, self.state_path)
        else:
            try:
                os.rename(tmp_path, self.state_path)
            except OSError:
                try:
                    os.remove(self.state_path)
                except OSError:
                    pass
                os.rename(tmp_path, self.state_path)
        return True

    def load_state(self):
        """Load persisted durable state from Flash if present, keeping locks safe (0 deg)."""
        if not self.state_path:
            return False
        try:
            f = open(self.state_path, "r")
            try:
                data = json.loads(f.read())
            finally:
                f.close()
        except OSError:
            return False
        except Exception:
            return False

        if not isinstance(data, dict):
            return False

        self.security_photo_count = int(data.get("security_photo_count", 0))
        boxes_raw = data.get("boxes") or {}
        for bid in (1, 2):
            bdata = boxes_raw.get(str(bid))
            if not isinstance(bdata, dict):
                continue
            box = self.boxes[bid]
            status = str(bdata.get("status", "AVAILABLE"))
            if status in ("AVAILABLE", "RESERVED", "OCCUPIED"):
                box.status = status
            box.tamper_alert = bool(bdata.get("tamper_alert", False))
            box.last_empty_drop_at = bdata.get("last_empty_drop_at")
            box.servo_angle = 0
            box.active_session = None

            bk = bdata.get("booking")
            if isinstance(bk, dict) and box.status in ("RESERVED", "OCCUPIED"):
                try:
                    box.booking = BookingRecord.from_flash_dict(bk)
                except Exception:
                    box.booking = None
                    box.status = "AVAILABLE"
            else:
                box.booking = None
                if box.status != "AVAILABLE":
                    box.status = "AVAILABLE"
        return True

    # ------------------------------------------------------------------
    # Public Retained State
    # ------------------------------------------------------------------
    def to_public_state(self):
        uptime = int(max(0.0, self._clock() - self.started_at))
        return {
            "kiosk_id": self.kiosk_id,
            "firmware_version": config.FIRMWARE_VERSION,
            "uptime_s": uptime,
            "updated_at": self._iso_now(),
            "telemetry": {
                "temp_c": round(self.temp_c, 2),
                "overheat_threshold_c": config.OVERHEAT_THRESHOLD_C,
                "overheat_alert": self.overheat_alert,
                "ds18b20_gpio": config.DS18B20_GPIO_STR,
                "poll_interval_s": config.TEMP_POLL_INTERVAL_S,
            },
            "security": {
                "keypad_locked": self.keypad_locked,
                "keypad_lockout_remaining_s": self.keypad_lockout_remaining_s,
                "bad_pin_attempts": self.bad_pin_attempts,
                "bad_pin_max_attempts": config.BAD_PIN_MAX_ATTEMPTS,
                "security_photo_count": self.security_photo_count,
            },
            "boxes": {
                "1": self.boxes[1].to_public_dict(),
                "2": self.boxes[2].to_public_dict(),
            },
        }

    # ------------------------------------------------------------------
    # MQTT Command Handlers (smartlocker/<kiosk_id>/cmd -> resp/<client_id>)
    # ------------------------------------------------------------------
    def handle_command(self, payload):
        if not isinstance(payload, dict):
            return {
                "client_id": None,
                "response": None,
                "events": [],
                "media": [],
                "camera_requests": [],
                "state_changed": False,
            }

        cmd_id = str(payload.get("cmd_id") or _rand_hex(4))
        client_id = str(payload.get("client_id") or "").strip()
        action = str(payload.get("action") or "").strip().upper()
        events = []
        media = []
        camera_requests = []
        state_changed = False

        def reply(ok, code, message, extra=None):
            resp = {
                "cmd_id": cmd_id,
                "action": action,
                "ok": ok,
                "code": code,
                "message": message,
                "ts": self._iso_now(),
            }
            if extra:
                resp.update(extra)
            return {
                "client_id": client_id or None,
                "response": resp if client_id else None,
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": state_changed,
            }

        if action == "PING":
            return reply(
                True,
                "PONG",
                "Pico W arbitrator alive.",
                {"uptime_s": int(max(0.0, self._clock() - self.started_at))},
            )

        if action == "RESERVE":
            box_id = self._parse_box_id(payload.get("box_id"))
            if box_id is None:
                return reply(False, "INVALID_BOX", "box_id must be 1 or 2.")
            box = self.boxes[box_id]
            if box.status != "AVAILABLE":
                return reply(False, "BOX_UNAVAILABLE", "Box %d is currently %s." % (box_id, box.status))
            if box.tamper_alert:
                return reply(False, "BOX_TAMPERED", "Box %d has an active tamper alert." % box_id)

            flat_no = str(payload.get("flat_no") or "").strip().upper()
            passcode = str(payload.get("passcode") or "").strip()
            perishable = bool(payload.get("perishable", False))

            if not flat_no or len(flat_no) > 12:
                return reply(False, "INVALID_FLAT", "Enter a valid Flat # (1-12 characters).")
            if not (len(passcode) == 4 and passcode.isdigit()):
                return reply(False, "INVALID_PASSCODE", "Passcode must be exactly 4 digits.")

            drop_pin = generate_6digit_pin()
            pickup_pin = generate_6digit_pin()
            while pickup_pin == drop_pin:
                pickup_pin = generate_6digit_pin()

            booking = BookingRecord(
                booking_id="BK-" + _rand_hex(3, upper=True),
                box_id=box_id,
                flat_no=flat_no,
                passcode=passcode,
                perishable=perishable,
                drop_pin=drop_pin,
                pickup_pin=pickup_pin,
                reserved_at=self._iso_now(),
                set_reserved_now=False,
            )
            box.booking = booking
            box.status = "RESERVED"
            box.servo_angle = 0
            box.active_session = None
            box.last_empty_drop_at = None
            state_changed = True
            self.save_state()

            msg = "Box %d reserved for Flat %s%s" % (
                box_id,
                flat_no,
                " [Perishable]" if perishable else "",
            )
            events.append(
                self._make_event("RESERVED", "info", msg, box_id=box_id, flat_no=flat_no)
            )
            return reply(
                True,
                "RESERVED",
                "Box %d reserved for Flat %s." % (box_id, flat_no),
                {"booking": booking.to_private_dict(box.status)},
            )

        if action == "AUTH_DRAWER":
            flat_no = str(payload.get("flat_no") or "").strip().upper()
            passcode = str(payload.get("passcode") or "").strip()
            if not flat_no or not (len(passcode) == 4 and passcode.isdigit()):
                return reply(False, "INVALID_INPUT", "Provide Flat # and 4-digit passcode.")

            matches = []
            for bid in (1, 2):
                b = self.boxes[bid]
                if (
                    b.status in ("RESERVED", "OCCUPIED")
                    and b.booking is not None
                    and b.booking.flat_no == flat_no
                    and b.booking.passcode == passcode
                ):
                    matches.append(b.booking.to_private_dict(b.status))

            if not matches:
                return reply(False, "AUTH_FAILED", "No active booking found for that Flat # and passcode.")

            return reply(
                True,
                "AUTH_OK",
                "Authenticated %d active booking(s) for Flat %s." % (len(matches), flat_no),
                {"booking": matches[0], "bookings": matches},
            )

        if action == "CANCEL_RESERVE":
            box_id = self._parse_box_id(payload.get("box_id"))
            if box_id is None:
                return reply(False, "INVALID_BOX", "box_id must be 1 or 2.")
            box = self.boxes[box_id]
            if box.status != "RESERVED" or box.booking is None:
                return reply(False, "NOT_RESERVED", "Box %d can only be cancelled while RESERVED." % box_id)
            if box.active_session is not None or box.door_open:
                return reply(False, "DOOR_ACTIVE", "Box %d is currently mid-access." % box_id)

            flat_no = str(payload.get("flat_no") or "").strip().upper()
            passcode = str(payload.get("passcode") or "").strip()
            if box.booking.flat_no != flat_no or box.booking.passcode != passcode:
                return reply(False, "AUTH_FAILED", "Invalid Flat # or 4-digit passcode.")

            prev_flat = box.booking.flat_no
            box.booking = None
            box.status = "AVAILABLE"
            box.servo_angle = 0
            box.active_session = None
            state_changed = True
            self.save_state()

            events.append(
                self._make_event(
                    "RESERVATION_CANCELLED",
                    "info",
                    "Reservation for Box %d (Flat %s) cancelled by resident." % (box_id, prev_flat),
                    box_id=box_id,
                    flat_no=prev_flat,
                )
            )
            return reply(True, "CANCELLED", "Box %d reservation cancelled." % box_id, {"box_id": box_id})

        if action == "CLEAR_ALERT":
            raw_box = payload.get("box_id")
            if raw_box is None:
                target_ids = [1, 2]
            else:
                parsed = self._parse_box_id(raw_box)
                target_ids = [parsed] if parsed is not None else []
            if not target_ids:
                return reply(False, "INVALID_BOX", "box_id must be 1, 2, or omitted.")

            cleared = []
            for bid in target_ids:
                b = self.boxes[bid]
                if b.tamper_alert:
                    if b.door_open:
                        return reply(False, "DOOR_OPEN", "Close Box %d door before clearing tamper alert." % bid)
                    b.tamper_alert = False
                    cleared.append(bid)
                    state_changed = True
                    events.append(
                        self._make_event("TAMPER_CLEARED", "info", "Box %d tamper alert cleared." % bid, box_id=bid)
                    )

            if state_changed:
                self.save_state()

            if not cleared:
                return reply(True, "NO_ACTIVE_TAMPER", "No active box tamper alert to clear.")
            label = ", ".join(str(x) for x in cleared)
            return reply(True, "TAMPER_CLEARED", "Cleared tamper alert on Box %s." % label)

        return reply(False, "UNKNOWN_ACTION", "Unsupported command action: %s" % action)

    # ------------------------------------------------------------------
    # Physical Hardware Actions (Keypad, MC-38 Reed, TCRT5000, DS18B20)
    # ------------------------------------------------------------------
    def submit_keypad_pin(self, pin):
        """Process a 6-digit PIN entered on the physical 4x4 matrix keypad."""
        pin_clean = str(pin).strip()
        events = []
        media = []
        camera_requests = []

        if self.keypad_locked:
            rem = self.keypad_lockout_remaining_s
            return {
                "ok": False,
                "code": "BAD_PIN_LOCKOUT",
                "message": "Keypad locked out. Try again in %ds." % rem,
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": False,
            }

        # Check RESERVED boxes for unused drop_pin
        for bid in (1, 2):
            box = self.boxes[bid]
            if (
                box.status == "RESERVED"
                and box.booking is not None
                and not box.booking.drop_pin_used
                and box.booking.drop_pin == pin_clean
            ):
                self.bad_pin_attempts = 0
                box.servo_angle = config.SERVO_UNLOCK_ANGLE
                box.active_session = "DROP"
                ev = self._make_event(
                    "KEYPAD_DROP_UNLOCK",
                    "info",
                    "Box %d unlocked via 4x4 keypad for courier drop-off (Flat %s)." % (bid, box.booking.flat_no),
                    box_id=bid,
                    flat_no=box.booking.flat_no,
                )
                events.append(ev)
                return {
                    "ok": True,
                    "code": "DROP_UNLOCKED",
                    "box_id": bid,
                    "message": "Box %d SG90 rotated to 90 deg (Courier Drop-Off)." % bid,
                    "events": events,
                    "media": media,
                    "camera_requests": camera_requests,
                    "state_changed": True,
                }

        # Check OCCUPIED boxes for pickup_pin
        for bid in (1, 2):
            box = self.boxes[bid]
            if box.status == "OCCUPIED" and box.booking is not None and box.booking.pickup_pin == pin_clean:
                self.bad_pin_attempts = 0
                box.servo_angle = config.SERVO_UNLOCK_ANGLE
                box.active_session = "PICKUP"
                ev = self._make_event(
                    "KEYPAD_PICKUP_UNLOCK",
                    "info",
                    "Box %d unlocked via 4x4 keypad for resident pickup (Flat %s)." % (bid, box.booking.flat_no),
                    box_id=bid,
                    flat_no=box.booking.flat_no,
                )
                events.append(ev)
                return {
                    "ok": True,
                    "code": "PICKUP_UNLOCKED",
                    "box_id": bid,
                    "message": "Box %d SG90 rotated to 90 deg (Resident Pickup)." % bid,
                    "events": events,
                    "media": media,
                    "camera_requests": camera_requests,
                    "state_changed": True,
                }

        # Invalid PIN -> strike counter
        self.bad_pin_attempts += 1
        if self.bad_pin_attempts < config.BAD_PIN_MAX_ATTEMPTS:
            rem_tries = config.BAD_PIN_MAX_ATTEMPTS - self.bad_pin_attempts
            ev = self._make_event(
                "BAD_PIN_ATTEMPT",
                "warning",
                "Invalid 4x4 keypad PIN (%d/%d). %d attempt(s) left."
                % (self.bad_pin_attempts, config.BAD_PIN_MAX_ATTEMPTS, rem_tries),
            )
            events.append(ev)
            return {
                "ok": False,
                "code": "BAD_PIN_ATTEMPT",
                "message": ev["message"],
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": True,
            }

        # 3rd consecutive wrong PIN -> 30s lockout + queue ESP32-S3 intruder snapshot
        self.bad_pin_attempts = 0
        self.lockout_until = self._clock() + config.BAD_PIN_LOCKOUT_S
        self.security_photo_count += 1

        target_box = self._primary_active_box()
        cam_req = self._queue_camera_capture(
            box_id=target_box.box_id if target_box is not None else 1,
            kind="BAD_PIN",
            booking=target_box.booking if target_box is not None else None,
            photo_count=target_box.booking.photo_count + 1 if (target_box and target_box.booking) else self.security_photo_count,
        )
        if target_box and target_box.booking:
            target_box.booking.photo_count += 1
        camera_requests.append(cam_req)
        self.save_state()

        ev = self._make_event(
            "BAD_PIN_LOCKOUT",
            "critical",
            "3 consecutive wrong keypad PINs! Keypad locked for %ds + intruder snapshot queued."
            % config.BAD_PIN_LOCKOUT_S,
            box_id=target_box.box_id if target_box is not None else None,
            extra={"lockout_s": config.BAD_PIN_LOCKOUT_S, "req_id": cam_req["req_id"]},
        )
        events.append(ev)
        return {
            "ok": False,
            "code": "BAD_PIN_LOCKOUT",
            "message": ev["message"],
            "events": events,
            "media": media,
            "camera_requests": camera_requests,
            "state_changed": True,
        }

    def set_parcel_present(self, box_id, adc_raw, emit_event=True):
        """Update TCRT5000 ADC reading (read_u16 0..65535) and parcel presence."""
        box = self.boxes[box_id]
        prev_present = box.parcel_present
        box.update_adc(adc_raw)
        events = []
        if emit_event or (box.parcel_present != prev_present):
            ev = self._make_event(
                "SENSOR_TCRT5000",
                "info",
                "Box %d TCRT5000 ADC=%d (%s)."
                % (box_id, box.adc_raw, "PARCEL PRESENT" if box.parcel_present else "EMPTY"),
                box_id=box_id,
            )
            events.append(ev)
        return {
            "events": events,
            "media": [],
            "camera_requests": [],
            "state_changed": True,
        }

    def set_door_open(self, box_id, is_open):
        """Process MC-38 magnetic reed switch transition (GP16 / GP19)."""
        box = self.boxes[box_id]
        events = []
        media = []
        camera_requests = []

        if box.door_open == bool(is_open):
            return {
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": False,
            }

        box.door_open = bool(is_open)

        if box.door_open:
            if box.servo_angle == 0:
                box.tamper_alert = True
                self.security_photo_count += 1
                next_count = (box.booking.photo_count + 1) if box.booking is not None else self.security_photo_count
                cam_req = self._queue_camera_capture(
                    box_id=box_id,
                    kind="TAMPER",
                    booking=box.booking,
                    photo_count=next_count,
                )
                if box.booking is not None:
                    box.booking.photo_count = next_count
                camera_requests.append(cam_req)
                self.save_state()

                events.append(
                    self._make_event(
                        "FORCED_OPEN_TAMPER",
                        "critical",
                        "Box %d MC-38 reed opened while SG90 locked (0 deg)! Forced-open tamper + photo queued."
                        % box_id,
                        box_id=box_id,
                        flat_no=box.booking.flat_no if box.booking is not None else None,
                        extra={"req_id": cam_req["req_id"]},
                    )
                )
            else:
                events.append(
                    self._make_event(
                        "DOOR_OPENED",
                        "info",
                        "Box %d door opened (authorized)." % box_id,
                        box_id=box_id,
                    )
                )
            return {
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": True,
            }

        # Door closed -> Lock SG90 back to 0 deg and evaluate TCRT5000 if in a session
        if box.active_session == "DROP" and box.status == "RESERVED" and box.booking is not None:
            box.servo_angle = 0
            box.active_session = None

            if box.parcel_present:
                box.booking.drop_pin = None
                box.booking.drop_pin_used = True
                box.booking.occupied_at = self._iso_now()
                box.status = "OCCUPIED"
                box.booking.photo_count += 1
                cam_req = self._queue_camera_capture(
                    box_id=box_id,
                    kind="DROP_OFF",
                    booking=box.booking,
                    photo_count=box.booking.photo_count,
                )
                camera_requests.append(cam_req)
                self.save_state()

                events.append(
                    self._make_event(
                        "PARCEL_DROPPED",
                        "success",
                        "Box %d drop verified (TCRT5000 ADC=%d). Drop PIN wiped; status -> OCCUPIED."
                        % (box_id, box.adc_raw),
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                        extra={"req_id": cam_req["req_id"]},
                    )
                )
            else:
                box.last_empty_drop_at = self._iso_now()
                self.save_state()
                events.append(
                    self._make_event(
                        "EMPTY_DROP_REJECTED",
                        "critical",
                        "Box %d EMPTY DROP REJECTED! Door closed with TCRT5000 ADC=%d (%s %d). Box remains RESERVED."
                        % (box_id, box.adc_raw, ">" if config.TCRT_ACTIVE_LOW else "<", config.TCRT_THRESHOLD_U16),
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                    )
                )
            return {
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": True,
            }

        if box.active_session == "PICKUP" and box.status == "OCCUPIED" and box.booking is not None:
            box.servo_angle = 0
            box.active_session = None

            if not box.parcel_present:
                bk = box.booking
                flat = bk.flat_no
                bk.photo_count += 1
                cam_req = self._queue_camera_capture(
                    box_id=box_id,
                    kind="PICKUP",
                    booking=bk,
                    photo_count=bk.photo_count,
                )
                camera_requests.append(cam_req)

                events.append(
                    self._make_event(
                        "PICKUP_COMPLETED",
                        "success",
                        "Box %d parcel picked up by Flat %s (ADC=%d). Status -> AVAILABLE."
                        % (box_id, flat, box.adc_raw),
                        box_id=box_id,
                        flat_no=flat,
                        extra={"req_id": cam_req["req_id"]},
                    )
                )
                box.booking = None
                box.status = "AVAILABLE"
                box.last_empty_drop_at = None
                self.save_state()
            else:
                events.append(
                    self._make_event(
                        "PICKUP_INCOMPLETE",
                        "warning",
                        "Box %d door closed with parcel still inside (ADC=%d). Box stays OCCUPIED."
                        % (box_id, box.adc_raw),
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                    )
                )
            return {
                "events": events,
                "media": media,
                "camera_requests": camera_requests,
                "state_changed": True,
            }

        # Normal door close outside session
        if box.servo_angle != 0:
            box.servo_angle = 0
        events.append(
            self._make_event("DOOR_CLOSED", "info", "Box %d MC-38 reed closed." % box_id, box_id=box_id)
        )
        return {
            "events": events,
            "media": media,
            "camera_requests": camera_requests,
            "state_changed": True,
        }

    def set_temperature(self, temp_c):
        """Update DS18B20 temperature (GP2) and evaluate OVERHEAT >= 32.0 C threshold."""
        self.temp_c = round(float(temp_c), 2)
        was_overheat = self.overheat_alert
        self.overheat_alert = self.temp_c >= config.OVERHEAT_THRESHOLD_C
        events = []

        if not was_overheat and self.overheat_alert:
            events.append(
                self._make_event(
                    "OVERHEAT_ALERT",
                    "critical",
                    "DS18B20 enclosure temperature reached %.1f C (>= %.1f C)!"
                    % (self.temp_c, config.OVERHEAT_THRESHOLD_C),
                )
            )
        elif was_overheat and not self.overheat_alert:
            events.append(
                self._make_event(
                    "OVERHEAT_CLEARED",
                    "info",
                    "DS18B20 enclosure temperature returned to normal (%.1f C)." % self.temp_c,
                )
            )
        return {
            "events": events,
            "media": [],
            "camera_requests": [],
            "state_changed": True,
        }

    def tick_lockout(self):
        """Check whether keypad lockout timer has expired and emit LOCKOUT_EXPIRED."""
        events = []
        if self.lockout_until is not None and self._clock() >= self.lockout_until:
            self.lockout_until = None
            events.append(
                self._make_event("LOCKOUT_EXPIRED", "info", "30s keypad lockout expired; keypad ready.")
            )
        return {
            "events": events,
            "media": [],
            "camera_requests": [],
            "state_changed": bool(events) or self.keypad_locked,
        }

    def handle_camera_result(self, msg):
        """Process incoming UART1 CAPTURE_RESULT JSON from ESP32-S3 CAM."""
        if not isinstance(msg, dict) or msg.get("cmd") != "CAPTURE_RESULT":
            return {"events": [], "media": [], "state_changed": False}

        req_id = str(msg.get("req_id") or "")
        pending = self._pending_captures.pop(req_id, None)

        box_id = int(msg.get("box_id") or (pending["box_id"] if pending else 1))
        kind = str(msg.get("kind") or (pending["kind"] if pending else "DROP_OFF"))
        booking_id = msg.get("booking_id") if msg.get("booking_id") is not None else (pending["booking_id"] if pending else None)
        flat_no = msg.get("flat_no") if msg.get("flat_no") is not None else (pending["flat_no"] if pending else None)
        photo_count = pending["photo_count"] if pending else 1
        captured_at = pending["captured_at"] if pending else self._iso_now()

        if booking_id == "":
            booking_id = None
        if flat_no == "":
            flat_no = None

        ok = bool(msg.get("ok"))
        url = str(msg.get("url") or "").strip()

        if ok and url:
            media_msg = {
                "box_id": box_id,
                "booking_id": booking_id,
                "flat_no": flat_no,
                "kind": kind,
                "url": url,
                "source": str(msg.get("source") or "cloudinary"),
                "captured_at": captured_at,
                "photo_count": photo_count,
            }
            return {"events": [], "media": [media_msg], "state_changed": False}

        err = str(msg.get("error") or "Camera upload failed")
        ev = self._make_event(
            "CAMERA_UPLOAD_FAILED",
            "warning",
            "ESP32-S3 photo upload failed (%s): %s" % (kind, err),
            box_id=box_id,
            flat_no=flat_no,
        )
        return {"events": [ev], "media": [], "state_changed": False}

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_box_id(val):
        try:
            bid = int(val)
        except (TypeError, ValueError):
            return None
        return bid if bid in (1, 2) else None

    def _primary_active_box(self):
        for bid in (1, 2):
            if self.boxes[bid].booking is not None:
                return self.boxes[bid]
        return None

    def _queue_camera_capture(self, box_id, kind, booking, photo_count):
        req_id = _rand_hex(4)
        flat_no = booking.flat_no if booking is not None else ""
        booking_id = booking.booking_id if booking is not None else ""

        # Bound pending map size to keep RP2040 heap small even if UART disconnected
        if len(self._pending_captures) >= 8:
            oldest = next(iter(self._pending_captures))
            self._pending_captures.pop(oldest, None)

        self._pending_captures[req_id] = {
            "box_id": int(box_id),
            "kind": str(kind),
            "booking_id": booking_id or None,
            "flat_no": flat_no or None,
            "photo_count": int(photo_count),
            "captured_at": self._iso_now(),
        }

        return {
            "cmd": "CAPTURE",
            "req_id": req_id,
            "kiosk_id": self.kiosk_id,
            "box_id": int(box_id),
            "kind": str(kind),
            "flat_no": flat_no,
            "booking_id": booking_id,
        }

    def _make_event(self, event_type, severity, message, box_id=None, flat_no=None, extra=None):
        ev = {
            "id": _rand_hex(5),
            "ts": self._iso_now(),
            "kiosk_id": self.kiosk_id,
            "type": event_type,
            "severity": severity,
            "message": message,
        }
        if box_id is not None:
            ev["box_id"] = box_id
        if flat_no is not None:
            ev["flat_no"] = flat_no
        if extra:
            ev.update(extra)
        return ev
