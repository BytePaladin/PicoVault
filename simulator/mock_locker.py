#!/usr/bin/env python3
"""
Smart Parcel Delivery Kiosk — v7 Hardware Simulator (RP2040 + ESP32-S3 CAM)
Simulates the 2-box resident-booked locker with:
  - TCRT5000 Reflective IR (12/16-bit MicroPython read_u16() 0-65535, GP26/GP27)
  - DS18B20 1-Wire Temperature Probe (GP2, 10s polling, >=32.0 C OVERHEAT)
  - MC-38 Magnetic Reed Switches (GP16/GP19, FORCED_OPEN_TAMPER)
  - 2x SG90 Servos (0 deg Locked / 90 deg Unlocked)
  - 4x4 Physical Keypad (6-digit Drop/Pickup PINs, 3-strike 30s BAD_PIN_LOCKOUT)
  - ESP32-S3 CAM via UART1 -> Cloudinary unsigned upload (preset: smart_locker)
  - EMQX Cloud Serverless over MQTTS (port 8883) with LWT & retained public state
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import random
import secrets
import ssl
import sys
import threading
import time
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    import paho.mqtt.client as mqtt
except ImportError:  # Allows importing KioskStateMachine in minimal environments
    mqtt = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Hardware Constants (v7 — 3-Protocol Final)
# ---------------------------------------------------------------------------
FIRMWARE_VERSION = "v7.0-sim"
TCRT_THRESHOLD_U16 = 30000        # <= 30000 means parcel present (low IR reflection voltage)
TCRT_EMPTY_ADC_NOMINAL = 58000    # Empty box high reading (~58,000)
TCRT_PARCEL_ADC_NOMINAL = 14000   # Parcel present low reading (~14,000)
OVERHEAT_THRESHOLD_C = 32.0       # DS18B20 alert threshold for perishables
TEMP_POLL_INTERVAL_S = 10.0       # 1-Wire polling interval
BAD_PIN_MAX_ATTEMPTS = 3          # 3 consecutive invalid keypad PINs
BAD_PIN_LOCKOUT_S = 30.0          # 30-second keypad lockout duration

PINOUT = {
    1: {"tcrt_gpio": "GP26", "reed_gpio": "GP16", "servo_gpio": "GP14"},
    2: {"tcrt_gpio": "GP27", "reed_gpio": "GP19", "servo_gpio": "GP18"},
    "ds18b20_gpio": "GP2",
    "esp32_uart": "UART1",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def generate_6digit_pin() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


# ---------------------------------------------------------------------------
# Pure-Python 640x480 Baseline JPEG Generator + Cloudinary Unsigned Uploader
# ---------------------------------------------------------------------------
def _encode_solid_vga_jpeg(r: int, g: int, b: int, width: int = 640, height: int = 480) -> bytes:
    """
    Generate a valid baseline 640x480 JPEG image in pure Python (no Pillow dependency)
    using DC-only 8x8 blocks with standard ITU-T T.81 Huffman tables.
    """
    # Convert RGB -> YCbCr (0..255)
    y_val = max(0, min(255, int(0.299 * r + 0.587 * g + 0.114 * b)))
    cb_val = max(0, min(255, int(128 - 0.168736 * r - 0.331264 * g + 0.5 * b)))
    cr_val = max(0, min(255, int(128 + 0.5 * r - 0.418688 * g - 0.081312 * b)))

    # Standard quantization tables (all 1s for crisp DC reproduction)
    qt_y = bytes([1] * 64)
    qt_c = bytes([1] * 64)

    # Minimal Huffman tables:
    # DC Luminance: code 0x00 (len 2) -> category 0; code 0x07 (len 4) -> category 6..etc
    # Using full standard JPEG Annex K DC/AC tables so every decoder accepts it cleanly.
    std_dc_lum_bits = bytes([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0])
    std_dc_lum_vals = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    std_dc_chr_bits = bytes([0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0])
    std_dc_chr_vals = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])

    # AC tables with EOB (0x00) at shortest code
    std_ac_lum_bits = bytes([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D])
    std_ac_lum_vals = bytes([
        0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07,
        0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xA1, 0x08, 0x23, 0x42, 0xB1, 0xC1, 0x15, 0x52, 0xD1, 0xF0,
        0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0A, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x25, 0x26, 0x27, 0x28,
        0x29, 0x2A, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49,
        0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
        0x6A, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
        0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7,
        0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3, 0xC4, 0xC5,
        0xC6, 0xC7, 0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA, 0xE1, 0xE2,
        0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8,
        0xF9, 0xFA,
    ])
    std_ac_chr_bits = bytes([0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77])
    std_ac_chr_vals = bytes([
        0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41, 0x51, 0x07, 0x61, 0x71,
        0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xA1, 0xB1, 0xC1, 0x09, 0x23, 0x33, 0x52, 0xF0,
        0x15, 0x62, 0x72, 0xD1, 0x0A, 0x16, 0x24, 0x34, 0xE1, 0x25, 0xF1, 0x17, 0x18, 0x19, 0x1A, 0x26,
        0x27, 0x28, 0x29, 0x2A, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48,
        0x49, 0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68,
        0x69, 0x6A, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87,
        0x88, 0x89, 0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3, 0xA4, 0xA5,
        0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3,
        0xC4, 0xC5, 0xC6, 0xC7, 0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA,
        0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8,
        0xF9, 0xFA,
    ])

    def build_huffman_map(bits: bytes, vals: bytes) -> dict[int, tuple[int, int]]:
        code = 0
        idx = 0
        table: dict[int, tuple[int, int]] = {}
        for length in range(1, 17):
            count = bits[length - 1]
            for _ in range(count):
                table[vals[idx]] = (code, length)
                code += 1
                idx += 1
            code <<= 1
        return table

    dc_lum_map = build_huffman_map(std_dc_lum_bits, std_dc_lum_vals)
    dc_chr_map = build_huffman_map(std_dc_chr_bits, std_dc_chr_vals)
    ac_lum_eob = build_huffman_map(std_ac_lum_bits, std_ac_lum_vals)[0x00]
    ac_chr_eob = build_huffman_map(std_ac_chr_bits, std_ac_chr_vals)[0x00]

    def encode_dc_value(diff: int) -> tuple[int, int, int]:
        if diff == 0:
            return 0, 0, 0
        abs_v = abs(diff)
        cat = abs_v.bit_length()
        bits_val = diff if diff > 0 else (diff + (1 << cat) - 1)
        return cat, bits_val, cat

    class BitWriter:
        def __init__(self) -> None:
            self.buf = bytearray()
            self.acc = 0
            self.bits = 0

        def write(self, val: int, nbits: int) -> None:
            for i in range(nbits - 1, -1, -1):
                self.acc = (self.acc << 1) | ((val >> i) & 1)
                self.bits += 1
                if self.bits == 8:
                    self.buf.append(self.acc)
                    if self.acc == 0xFF:
                        self.buf.append(0x00)  # Byte stuffing
                    self.acc = 0
                    self.bits = 0

        def flush(self) -> bytes:
            if self.bits > 0:
                pad = 8 - self.bits
                self.write((1 << pad) - 1, pad)
            return bytes(self.buf)

    def segment(marker: int, payload: bytes) -> bytes:
        length = len(payload) + 2
        return bytes([0xFF, marker, (length >> 8) & 0xFF, length & 0xFF]) + payload

    # Quantized DC coefficients (8 * (val - 128) since quant table = 1)
    dc_y = (y_val - 128) * 8
    dc_cb = (cb_val - 128) * 8
    dc_cr = (cr_val - 128) * 8

    bw = BitWriter()
    blocks_x = (width + 7) // 8
    blocks_y = (height + 7) // 8
    prev_y = prev_cb = prev_cr = 0

    for _by in range(blocks_y):
        for _bx in range(blocks_x):
            for prev, target, dc_map, ac_eob in (
                (prev_y, dc_y, dc_lum_map, ac_lum_eob),
                (prev_cb, dc_cb, dc_chr_map, ac_chr_eob),
                (prev_cr, dc_cr, dc_chr_map, ac_chr_eob),
            ):
                diff = target - prev
                cat, vbits, vlen = encode_dc_value(diff)
                hcode, hlen = dc_map[cat]
                bw.write(hcode, hlen)
                if vlen > 0:
                    bw.write(vbits, vlen)
                bw.write(ac_eob[0], ac_eob[1])
            prev_y, prev_cb, prev_cr = dc_y, dc_cb, dc_cr

    out = bytearray()
    out += b"\xFF\xD8"  # SOI
    out += segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")  # APP0
    out += segment(0xDB, b"\x00" + qt_y)  # DQT 0
    out += segment(0xDB, b"\x01" + qt_c)  # DQT 1
    sof0 = (
        bytes([8, (height >> 8) & 0xFF, height & 0xFF, (width >> 8) & 0xFF, width & 0xFF, 3])
        + bytes([1, 0x11, 0, 2, 0x11, 1, 3, 0x11, 1])
    )
    out += segment(0xC0, sof0)  # SOF0
    out += segment(0xC4, b"\x00" + std_dc_lum_bits + std_dc_lum_vals)
    out += segment(0xC4, b"\x10" + std_ac_lum_bits + std_ac_lum_vals)
    out += segment(0xC4, b"\x01" + std_dc_chr_bits + std_dc_chr_vals)
    out += segment(0xC4, b"\x11" + std_ac_chr_bits + std_ac_chr_vals)
    sos = bytes([3, 1, 0x00, 2, 0x11, 3, 0x11, 0x00, 0x3F, 0x00])
    out += segment(0xDA, sos)  # SOS
    out += bw.flush()
    out += b"\xFF\xD9"  # EOI
    return bytes(out)


class CloudinaryUploader:
    """Uploads 640x480 VGA snapshots to Cloudinary using an unsigned upload preset."""

    KIND_COLORS = {
        "DROP_OFF": (22, 163, 74),    # Emerald
        "PICKUP": (37, 99, 235),      # Blue
        "TAMPER": (220, 38, 38),      # Red
        "BAD_PIN": (217, 119, 6),     # Amber
    }

    def __init__(self, cloud_name: str = "", upload_preset: str = "smart_locker") -> None:
        self.cloud_name = cloud_name.strip()
        self.upload_preset = upload_preset.strip() or "smart_locker"

    def capture_and_upload(
        self,
        *,
        kiosk_id: str,
        box_id: int,
        kind: str,
        flat_no: str = "",
        booking_id: str = "",
    ) -> tuple[str, str]:
        """Returns (image_url, source) where source is 'cloudinary' or 'fallback'."""
        if self.cloud_name:
            try:
                url = self._upload_to_cloudinary(
                    kiosk_id=kiosk_id,
                    box_id=box_id,
                    kind=kind,
                    flat_no=flat_no,
                    booking_id=booking_id,
                )
                return url, "cloudinary"
            except Exception as exc:  # pragma: no cover - network path
                print(f"[ESP32-S3] Cloudinary upload failed ({exc}); using fallback preview.", file=sys.stderr)

        return self._build_fallback_svg_uri(kiosk_id=kiosk_id, box_id=box_id, kind=kind, flat_no=flat_no), "fallback"

    def _upload_to_cloudinary(
        self, *, kiosk_id: str, box_id: int, kind: str, flat_no: str, booking_id: str
    ) -> str:
        r, g, b = self.KIND_COLORS.get(kind, (71, 85, 105))
        jpeg_bytes = _encode_solid_vga_jpeg(r, g, b, 640, 480)
        boundary = f"----SmartLockerBoundary{uuid.uuid4().hex}"
        ts = int(time.time())
        public_id = f"{kiosk_id}_box{box_id}_{kind.lower()}_{ts}"
        fields = {
            "upload_preset": self.upload_preset,
            "public_id": public_id,
            "folder": f"smart_locker/{kiosk_id}",
            "context": f"box={box_id}|kind={kind}|flat={flat_no or 'NA'}|booking={booking_id or 'NA'}",
        }

        body = bytearray()
        for key, value in fields.items():
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
            body.extend(f"{value}\r\n".encode("utf-8"))

        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="file"; filename="{public_id}.jpg"\r\n'.encode("utf-8")
        )
        body.extend(b"Content-Type: image/jpeg\r\n\r\n")
        body.extend(jpeg_bytes)
        body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

        endpoint = f"https://api.cloudinary.com/v1_1/{urllib.parse.quote(self.cloud_name)}/image/upload"
        req = urllib.request.Request(
            endpoint,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        secure_url = payload.get("secure_url")
        if not secure_url:
            raise RuntimeError(f"Cloudinary response missing secure_url: {payload}")
        return str(secure_url)

    @staticmethod
    def _build_fallback_svg_uri(*, kiosk_id: str, box_id: int, kind: str, flat_no: str) -> str:
        palette = {
            "DROP_OFF": ("#064e3b", "#10b981", "PARCEL DROP PROOF"),
            "PICKUP": ("#1e3a8a", "#3b82f6", "RESIDENT PICKUP PROOF"),
            "TAMPER": ("#7f1d1d", "#ef4444", "FORCED-OPEN TAMPER"),
            "BAD_PIN": ("#78350f", "#f59e0b", "BAD PIN INTRUDER SNAP"),
        }
        bg, accent, label = palette.get(kind, ("#1e293b", "#94a3b8", kind))
        ts = utc_now_iso()
        unit_text = f"Unit {flat_no}" if flat_no else "Unassigned"
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480" viewBox="0 0 640 480">'
            f'<rect width="640" height="480" fill="{bg}"/>'
            f'<rect x="24" y="24" width="592" height="432" rx="16" fill="none" stroke="{accent}" stroke-width="4"/>'
            f'<text x="48" y="84" fill="{accent}" font-family="monospace" font-size="24" font-weight="bold">'
            f'ESP32-S3 CAM // VGA 640x480</text>'
            f'<text x="48" y="150" fill="#f8fafc" font-family="sans-serif" font-size="34" font-weight="bold">{label}</text>'
            f'<text x="48" y="210" fill="#cbd5e1" font-family="monospace" font-size="22">'
            f'Kiosk: {kiosk_id} | Box {box_id} | {unit_text}</text>'
            f'<text x="48" y="260" fill="#94a3b8" font-family="monospace" font-size="18">Captured: {ts}</text>'
            f'<text x="48" y="420" fill="#64748b" font-family="monospace" font-size="15">'
            f'Simulated local preview (configure CLOUDINARY_CLOUD_NAME for CDN upload)</text>'
            f"</svg>"
        )
        encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
        return f"data:image/svg+xml;base64,{encoded}"


# ---------------------------------------------------------------------------
# Authoritative RP2040 State Machine
# ---------------------------------------------------------------------------
@dataclass
class PhotoRecord:
    kind: str
    url: str
    captured_at: str
    source: str = "cloudinary"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "url": self.url,
            "captured_at": self.captured_at,
            "source": self.source,
        }


@dataclass
class BookingRecord:
    booking_id: str
    box_id: int
    flat_no: str
    passcode: str
    perishable: bool
    drop_pin: Optional[str]
    pickup_pin: str
    drop_pin_used: bool = False
    reserved_at: str = field(default_factory=utc_now_iso)
    occupied_at: Optional[str] = None
    photos: list[PhotoRecord] = field(default_factory=list)

    def to_private_dict(self, status: str) -> dict[str, Any]:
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
            "photos": [p.to_dict() for p in self.photos],
        }


@dataclass
class BoxState:
    box_id: int
    status: str = "AVAILABLE"          # AVAILABLE | RESERVED | OCCUPIED
    servo_angle: int = 0               # 0 = Locked, 90 = Unlocked
    door_open: bool = False
    adc_raw: int = TCRT_EMPTY_ADC_NOMINAL
    parcel_present: bool = False
    tamper_alert: bool = False
    active_session: Optional[str] = None  # None | "DROP" | "PICKUP"
    booking: Optional[BookingRecord] = None
    last_empty_drop_at: Optional[str] = None

    def update_adc(self, adc_raw: int) -> None:
        clamped = max(0, min(65535, int(adc_raw)))
        self.adc_raw = clamped
        self.parcel_present = clamped <= TCRT_THRESHOLD_U16

    def to_public_dict(self) -> dict[str, Any]:
        """Public retained MQTT state: NEVER exposes PINs, passcodes, or photo URLs."""
        pins = PINOUT[self.box_id]
        return {
            "box_id": self.box_id,
            "status": self.status,
            "servo_angle": self.servo_angle,
            "door_open": self.door_open,
            "parcel_present": self.parcel_present,
            "adc_raw": self.adc_raw,
            "adc_threshold": TCRT_THRESHOLD_U16,
            "tamper_alert": self.tamper_alert,
            "unlock_session": self.active_session,
            "flat_no": self.booking.flat_no if self.booking else None,
            "perishable": self.booking.perishable if self.booking else False,
            "booking_id": self.booking.booking_id if self.booking else None,
            "photo_count": len(self.booking.photos) if self.booking else 0,
            "reserved_at": self.booking.reserved_at if self.booking else None,
            "occupied_at": self.booking.occupied_at if self.booking else None,
            "last_empty_drop_at": self.last_empty_drop_at,
            "pins": pins,
        }


class KioskStateMachine:
    """
    Deterministic RP2040 state arbitrator for the 2-Box Smart Parcel Kiosk (v7).
    Produces side-effect messages (targeted responses, events, media pushes)
    so the class can be tested without a live broker.
    """

    def __init__(
        self,
        kiosk_id: str = "kiosk-01",
        uploader: Optional[CloudinaryUploader] = None,
        clock: Optional[Callable[[], float]] = None,
        initial_temp_c: float = 24.5,
    ) -> None:
        self.kiosk_id = kiosk_id
        self.uploader = uploader or CloudinaryUploader()
        self._clock = clock or time.monotonic
        self.started_at = self._clock()
        self.temp_c = round(float(initial_temp_c), 2)
        self.overheat_alert = self.temp_c >= OVERHEAT_THRESHOLD_C
        self.boxes: dict[int, BoxState] = {1: BoxState(box_id=1), 2: BoxState(box_id=2)}
        self.bad_pin_attempts = 0
        self.lockout_until: Optional[float] = None
        self.security_photo_count = 0

    @property
    def keypad_lockout_remaining_s(self) -> int:
        if self.lockout_until is None:
            return 0
        rem = self.lockout_until - self._clock()
        if rem <= 0:
            self.lockout_until = None
            return 0
        return int(rem + 0.999)

    @property
    def keypad_locked(self) -> bool:
        return self.keypad_lockout_remaining_s > 0

    def to_public_state(self) -> dict[str, Any]:
        return {
            "kiosk_id": self.kiosk_id,
            "firmware_version": FIRMWARE_VERSION,
            "uptime_s": int(max(0.0, self._clock() - self.started_at)),
            "updated_at": utc_now_iso(),
            "telemetry": {
                "temp_c": round(self.temp_c, 2),
                "overheat_threshold_c": OVERHEAT_THRESHOLD_C,
                "overheat_alert": self.overheat_alert,
                "ds18b20_gpio": PINOUT["ds18b20_gpio"],
                "poll_interval_s": int(TEMP_POLL_INTERVAL_S),
            },
            "security": {
                "keypad_locked": self.keypad_locked,
                "keypad_lockout_remaining_s": self.keypad_lockout_remaining_s,
                "bad_pin_attempts": self.bad_pin_attempts,
                "bad_pin_max_attempts": BAD_PIN_MAX_ATTEMPTS,
                "security_photo_count": self.security_photo_count,
            },
            "boxes": {
                "1": self.boxes[1].to_public_dict(),
                "2": self.boxes[2].to_public_dict(),
            },
        }

    # ------------------------------------------------------------------
    # Browser MQTT Command Handlers (resp/<client_id>)
    # ------------------------------------------------------------------
    def handle_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        """
        Process a command from `smartlocker/<kiosk_id>/cmd`.
        Returns dict with:
          - response_topic_client_id: str | None
          - response: dict | None
          - events: list[dict]
          - media: list[dict]
          - state_changed: bool
        """
        cmd_id = str(payload.get("cmd_id") or uuid.uuid4().hex[:8])
        client_id = str(payload.get("client_id") or "").strip()
        action = str(payload.get("action") or "").strip().upper()
        events: list[dict[str, Any]] = []
        media: list[dict[str, Any]] = []
        state_changed = False

        def reply(ok: bool, code: str, message: str, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
            resp: dict[str, Any] = {
                "cmd_id": cmd_id,
                "action": action,
                "ok": ok,
                "code": code,
                "message": message,
                "ts": utc_now_iso(),
            }
            if extra:
                resp.update(extra)
            return {
                "client_id": client_id or None,
                "response": resp if client_id else None,
                "events": events,
                "media": media,
                "state_changed": state_changed,
            }

        if action == "PING":
            return reply(True, "PONG", "Pico W arbitrator alive.", {"uptime_s": int(self._clock() - self.started_at)})

        if action == "RESERVE":
            box_id = self._parse_box_id(payload.get("box_id"))
            if box_id is None:
                return reply(False, "INVALID_BOX", "box_id must be 1 or 2.")
            box = self.boxes[box_id]
            if box.status != "AVAILABLE":
                return reply(False, "BOX_UNAVAILABLE", f"Box {box_id} is currently {box.status}.")
            if box.tamper_alert:
                return reply(False, "BOX_TAMPERED", f"Box {box_id} has an active tamper alert.")

            flat_no = str(payload.get("flat_no") or "").strip().upper()
            passcode = str(payload.get("passcode") or "").strip()
            perishable = bool(payload.get("perishable", False))

            if not flat_no or len(flat_no) > 12:
                return reply(False, "INVALID_FLAT", "Enter a valid Flat # (1–12 characters).")
            if not (len(passcode) == 4 and passcode.isdigit()):
                return reply(False, "INVALID_PASSCODE", "Passcode must be exactly 4 digits.")

            drop_pin = generate_6digit_pin()
            pickup_pin = generate_6digit_pin()
            while pickup_pin == drop_pin:
                pickup_pin = generate_6digit_pin()

            booking = BookingRecord(
                booking_id=f"BK-{secrets.token_hex(3).upper()}",
                box_id=box_id,
                flat_no=flat_no,
                passcode=passcode,
                perishable=perishable,
                drop_pin=drop_pin,
                pickup_pin=pickup_pin,
            )
            box.booking = booking
            box.status = "RESERVED"
            box.servo_angle = 0
            box.active_session = None
            box.last_empty_drop_at = None
            state_changed = True

            events.append(
                self._make_event(
                    "RESERVED",
                    "info",
                    f"Box {box_id} reserved for Flat {flat_no}" + (" [Perishable]" if perishable else ""),
                    box_id=box_id,
                    flat_no=flat_no,
                )
            )
            return reply(
                True,
                "RESERVED",
                f"Box {box_id} reserved for Flat {flat_no}.",
                {"booking": booking.to_private_dict(box.status)},
            )

        if action == "AUTH_DRAWER":
            flat_no = str(payload.get("flat_no") or "").strip().upper()
            passcode = str(payload.get("passcode") or "").strip()
            if not flat_no or not (len(passcode) == 4 and passcode.isdigit()):
                return reply(False, "INVALID_INPUT", "Provide Flat # and 4-digit passcode.")

            matches: list[dict[str, Any]] = []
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
                f"Authenticated {len(matches)} active booking(s) for Flat {flat_no}.",
                {"booking": matches[0], "bookings": matches},
            )

        if action == "CANCEL_RESERVE":
            box_id = self._parse_box_id(payload.get("box_id"))
            if box_id is None:
                return reply(False, "INVALID_BOX", "box_id must be 1 or 2.")
            box = self.boxes[box_id]
            if box.status != "RESERVED" or box.booking is None:
                return reply(False, "NOT_RESERVED", f"Box {box_id} can only be cancelled while RESERVED.")
            if box.active_session is not None or box.door_open:
                return reply(False, "DOOR_ACTIVE", f"Box {box_id} is currently mid-access.")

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

            events.append(
                self._make_event(
                    "RESERVATION_CANCELLED",
                    "info",
                    f"Reservation for Box {box_id} (Flat {prev_flat}) cancelled by resident.",
                    box_id=box_id,
                    flat_no=prev_flat,
                )
            )
            return reply(True, "CANCELLED", f"Box {box_id} reservation cancelled.", {"box_id": box_id})

        if action == "CLEAR_ALERT":
            raw_box = payload.get("box_id")
            target_ids = [1, 2] if raw_box is None else ([self._parse_box_id(raw_box)] if self._parse_box_id(raw_box) else [])
            if not target_ids:
                return reply(False, "INVALID_BOX", "box_id must be 1, 2, or omitted.")

            cleared: list[int] = []
            for bid in target_ids:
                b = self.boxes[bid]
                if b.tamper_alert:
                    if b.door_open:
                        return reply(False, "DOOR_OPEN", f"Close Box {bid} door before clearing tamper alert.")
                    b.tamper_alert = False
                    cleared.append(bid)
                    state_changed = True
                    events.append(
                        self._make_event("TAMPER_CLEARED", "info", f"Box {bid} tamper alert cleared.", box_id=bid)
                    )

            if not cleared:
                return reply(True, "NO_ACTIVE_TAMPER", "No active box tamper alert to clear.")
            return reply(True, "TAMPER_CLEARED", f"Cleared tamper alert on Box {', '.join(map(str, cleared))}.")

        return reply(False, "UNKNOWN_ACTION", f"Unsupported command action: {action}")

    # ------------------------------------------------------------------
    # Physical Hardware Actions (Keypad, MC-38 Reed, TCRT5000, DS18B20)
    # ------------------------------------------------------------------
    def submit_keypad_pin(self, pin: str) -> dict[str, Any]:
        """Simulate entering a 6-digit PIN on the physical 4x4 matrix keypad."""
        pin_clean = str(pin).strip()
        events: list[dict[str, Any]] = []
        media: list[dict[str, Any]] = []

        if self.keypad_locked:
            rem = self.keypad_lockout_remaining_s
            return {
                "ok": False,
                "code": "BAD_PIN_LOCKOUT",
                "message": f"Keypad locked out. Try again in {rem}s.",
                "events": events,
                "media": media,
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
                box.servo_angle = 90
                box.active_session = "DROP"
                ev = self._make_event(
                    "KEYPAD_DROP_UNLOCK",
                    "info",
                    f"Box {bid} unlocked via 4x4 keypad for courier drop-off (Flat {box.booking.flat_no}).",
                    box_id=bid,
                    flat_no=box.booking.flat_no,
                )
                events.append(ev)
                return {
                    "ok": True,
                    "code": "DROP_UNLOCKED",
                    "box_id": bid,
                    "message": f"Box {bid} SG90 rotated to 90° (Courier Drop-Off).",
                    "events": events,
                    "media": media,
                    "state_changed": True,
                }

        # Check OCCUPIED boxes for pickup_pin
        for bid in (1, 2):
            box = self.boxes[bid]
            if box.status == "OCCUPIED" and box.booking is not None and box.booking.pickup_pin == pin_clean:
                self.bad_pin_attempts = 0
                box.servo_angle = 90
                box.active_session = "PICKUP"
                ev = self._make_event(
                    "KEYPAD_PICKUP_UNLOCK",
                    "info",
                    f"Box {bid} unlocked via 4x4 keypad for resident pickup (Flat {box.booking.flat_no}).",
                    box_id=bid,
                    flat_no=box.booking.flat_no,
                )
                events.append(ev)
                return {
                    "ok": True,
                    "code": "PICKUP_UNLOCKED",
                    "box_id": bid,
                    "message": f"Box {bid} SG90 rotated to 90° (Resident Pickup).",
                    "events": events,
                    "media": media,
                    "state_changed": True,
                }

        # Invalid PIN -> strike counter
        self.bad_pin_attempts += 1
        if self.bad_pin_attempts < BAD_PIN_MAX_ATTEMPTS:
            rem_tries = BAD_PIN_MAX_ATTEMPTS - self.bad_pin_attempts
            ev = self._make_event(
                "BAD_PIN_ATTEMPT",
                "warning",
                f"Invalid 4x4 keypad PIN ({self.bad_pin_attempts}/{BAD_PIN_MAX_ATTEMPTS}). {rem_tries} attempt(s) left.",
            )
            events.append(ev)
            return {
                "ok": False,
                "code": "BAD_PIN_ATTEMPT",
                "message": ev["message"],
                "events": events,
                "media": media,
                "state_changed": True,
            }

        # 3rd consecutive wrong PIN -> 30s lockout + ESP32-S3 intruder snapshot
        self.bad_pin_attempts = 0
        self.lockout_until = self._clock() + BAD_PIN_LOCKOUT_S
        self.security_photo_count += 1

        target_box = self._primary_active_box()
        photo, media_msg = self._capture_photo(
            box_id=target_box.box_id if target_box else 1,
            kind="BAD_PIN",
            booking=target_box.booking if target_box else None,
        )
        media.append(media_msg)

        ev = self._make_event(
            "BAD_PIN_LOCKOUT",
            "critical",
            f"3 consecutive wrong keypad PINs! Keypad locked for {int(BAD_PIN_LOCKOUT_S)}s + intruder snapshot captured.",
            box_id=target_box.box_id if target_box else None,
            extra={"lockout_s": int(BAD_PIN_LOCKOUT_S), "photo_url": photo.url},
        )
        events.append(ev)
        return {
            "ok": False,
            "code": "BAD_PIN_LOCKOUT",
            "message": ev["message"],
            "events": events,
            "media": media,
            "state_changed": True,
        }

    def set_parcel_present(self, box_id: int, present: bool, adc_override: Optional[int] = None) -> dict[str, Any]:
        """Simulate placing or removing a parcel over the TCRT5000 floor sensor (read_u16 0..65535)."""
        box = self.boxes[box_id]
        if adc_override is not None:
            adc = adc_override
        elif present:
            adc = TCRT_PARCEL_ADC_NOMINAL + random.randint(-700, 700)
        else:
            adc = TCRT_EMPTY_ADC_NOMINAL + random.randint(-700, 700)

        box.update_adc(adc)
        ev = self._make_event(
            "SENSOR_TCRT5000",
            "info",
            f"Box {box_id} TCRT5000 ADC={box.adc_raw} ({'PARCEL PRESENT' if box.parcel_present else 'EMPTY'}).",
            box_id=box_id,
        )
        return {"events": [ev], "media": [], "state_changed": True}

    def set_door_open(self, box_id: int, is_open: bool) -> dict[str, Any]:
        """Simulate MC-38 magnetic reed switch transition (GP16 / GP19)."""
        box = self.boxes[box_id]
        events: list[dict[str, Any]] = []
        media: list[dict[str, Any]] = []

        if box.door_open == is_open:
            return {"events": events, "media": media, "state_changed": False}

        box.door_open = is_open

        if is_open:
            if box.servo_angle == 0:
                # Forced open while locked -> FORCED_OPEN_TAMPER!
                box.tamper_alert = True
                self.security_photo_count += 1
                photo, media_msg = self._capture_photo(box_id=box_id, kind="TAMPER", booking=box.booking)
                media.append(media_msg)
                events.append(
                    self._make_event(
                        "FORCED_OPEN_TAMPER",
                        "critical",
                        f"Box {box_id} MC-38 reed opened while SG90 locked (0°)! Forced-open tamper + photo captured.",
                        box_id=box_id,
                        flat_no=box.booking.flat_no if box.booking else None,
                        extra={"photo_url": photo.url},
                    )
                )
            else:
                events.append(
                    self._make_event("DOOR_OPENED", "info", f"Box {box_id} door opened (authorized).", box_id=box_id)
                )
            return {"events": events, "media": media, "state_changed": True}

        # Door closed -> Lock SG90 back to 0° and evaluate TCRT5000 if in a session
        if box.active_session == "DROP" and box.status == "RESERVED" and box.booking is not None:
            box.servo_angle = 0
            box.active_session = None

            if box.parcel_present:
                # Valid parcel drop: wipe drop_pin, mark drop_pin_used=True, OCCUPIED, capture DROP_OFF photo
                box.booking.drop_pin = None
                box.booking.drop_pin_used = True
                box.booking.occupied_at = utc_now_iso()
                box.status = "OCCUPIED"
                photo, media_msg = self._capture_photo(box_id=box_id, kind="DROP_OFF", booking=box.booking)
                media.append(media_msg)
                events.append(
                    self._make_event(
                        "PARCEL_DROPPED",
                        "success",
                        f"Box {box_id} drop verified (TCRT5000 ADC={box.adc_raw}). Drop PIN wiped; status -> OCCUPIED.",
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                        extra={"photo_url": photo.url},
                    )
                )
            else:
                # Empty-drop fraud rejected! Stay RESERVED and keep drop_pin valid
                box.last_empty_drop_at = utc_now_iso()
                events.append(
                    self._make_event(
                        "EMPTY_DROP_REJECTED",
                        "critical",
                        f"Box {box_id} EMPTY DROP REJECTED! Door closed with TCRT5000 ADC={box.adc_raw} (> {TCRT_THRESHOLD_U16}). Box remains RESERVED.",
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                    )
                )
            return {"events": events, "media": media, "state_changed": True}

        if box.active_session == "PICKUP" and box.status == "OCCUPIED" and box.booking is not None:
            box.servo_angle = 0
            box.active_session = None
            if not box.parcel_present:
                # Parcel removed -> capture PICKUP photo, push media, clear booking -> AVAILABLE
                flat = box.booking.flat_no
                photo, media_msg = self._capture_photo(box_id=box_id, kind="PICKUP", booking=box.booking)
                media.append(media_msg)
                events.append(
                    self._make_event(
                        "PICKUP_COMPLETED",
                        "success",
                        f"Box {box_id} parcel picked up by Flat {flat} (ADC={box.adc_raw}). Status -> AVAILABLE.",
                        box_id=box_id,
                        flat_no=flat,
                        extra={"photo_url": photo.url},
                    )
                )
                box.booking = None
                box.status = "AVAILABLE"
                box.last_empty_drop_at = None
            else:
                events.append(
                    self._make_event(
                        "PICKUP_INCOMPLETE",
                        "warning",
                        f"Box {box_id} door closed with parcel still inside (ADC={box.adc_raw}). Box stays OCCUPIED.",
                        box_id=box_id,
                        flat_no=box.booking.flat_no,
                    )
                )
            return {"events": events, "media": media, "state_changed": True}

        # Normal door close outside session
        if box.servo_angle != 0:
            box.servo_angle = 0
        events.append(self._make_event("DOOR_CLOSED", "info", f"Box {box_id} MC-38 reed closed.", box_id=box_id))
        return {"events": events, "media": media, "state_changed": True}

    def set_temperature(self, temp_c: float) -> dict[str, Any]:
        """Update DS18B20 temperature (GP2) and evaluate OVERHEAT >= 32.0 C threshold."""
        self.temp_c = round(float(temp_c), 2)
        was_overheat = self.overheat_alert
        self.overheat_alert = self.temp_c >= OVERHEAT_THRESHOLD_C
        events: list[dict[str, Any]] = []

        if not was_overheat and self.overheat_alert:
            events.append(
                self._make_event(
                    "OVERHEAT_ALERT",
                    "critical",
                    f"DS18B20 enclosure temperature reached {self.temp_c:.1f}°C (>= {OVERHEAT_THRESHOLD_C:.1f}°C)!",
                )
            )
        elif was_overheat and not self.overheat_alert:
            events.append(
                self._make_event(
                    "OVERHEAT_CLEARED",
                    "info",
                    f"DS18B20 enclosure temperature returned to normal ({self.temp_c:.1f}°C).",
                )
            )
        return {"events": events, "media": [], "state_changed": True}

    def clear_tamper(self, box_id: int) -> dict[str, Any]:
        box = self.boxes[box_id]
        if box.door_open:
            return {"ok": False, "message": f"Box {box_id} door is still open.", "events": [], "state_changed": False}
        if not box.tamper_alert:
            return {"ok": True, "message": f"Box {box_id} has no active tamper alert.", "events": [], "state_changed": False}
        box.tamper_alert = False
        ev = self._make_event("TAMPER_CLEARED", "info", f"Box {box_id} tamper alert cleared from hardware.", box_id=box_id)
        return {"ok": True, "message": ev["message"], "events": [ev], "state_changed": True}

    def tick_10s(self, drift: bool = True) -> dict[str, Any]:
        """10-second DS18B20 polling + lockout expiry check."""
        events: list[dict[str, Any]] = []
        if drift:
            delta = random.uniform(-0.15, 0.15)
            res = self.set_temperature(max(15.0, min(45.0, self.temp_c + delta)))
            events.extend(res["events"])
        if self.lockout_until is not None and self._clock() >= self.lockout_until:
            self.lockout_until = None
            events.append(self._make_event("LOCKOUT_EXPIRED", "info", "30s keypad lockout expired; keypad ready."))
        return {"events": events, "media": [], "state_changed": True}

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_box_id(val: Any) -> Optional[int]:
        try:
            bid = int(val)
        except (TypeError, ValueError):
            return None
        return bid if bid in (1, 2) else None

    def _primary_active_box(self) -> Optional[BoxState]:
        for bid in (1, 2):
            if self.boxes[bid].booking is not None:
                return self.boxes[bid]
        return None

    def _capture_photo(self, *, box_id: int, kind: str, booking: Optional[BookingRecord]) -> tuple[PhotoRecord, dict[str, Any]]:
        url, source = self.uploader.capture_and_upload(
            kiosk_id=self.kiosk_id,
            box_id=box_id,
            kind=kind,
            flat_no=booking.flat_no if booking else "",
            booking_id=booking.booking_id if booking else "",
        )
        now = utc_now_iso()
        photo = PhotoRecord(kind=kind, url=url, captured_at=now, source=source)
        if booking is not None:
            booking.photos.append(photo)
        media_msg = {
            "box_id": box_id,
            "booking_id": booking.booking_id if booking else None,
            "flat_no": booking.flat_no if booking else None,
            "kind": kind,
            "url": url,
            "source": source,
            "captured_at": now,
            "photo_count": len(booking.photos) if booking else self.security_photo_count,
        }
        return photo, media_msg

    def _make_event(
        self,
        event_type: str,
        severity: str,
        message: str,
        *,
        box_id: Optional[int] = None,
        flat_no: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "id": uuid.uuid4().hex[:10],
            "ts": utc_now_iso(),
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


class WebhookMirror:
    """Optional non-blocking HTTP webhook mirror for local v8 testing without EMQX Rules."""

    def __init__(self, url: str = "", secret: str = "") -> None:
        self.url = url.strip()
        self.secret = secret
        self._q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=200)
        if self.url:
            t = threading.Thread(target=self._worker, daemon=True)
            t.start()

    def send(self, topic: str, payload: Any) -> None:
        if not self.url:
            return
        try:
            self._q.put_nowait((topic, payload))
        except queue.Full:
            pass

    def _worker(self) -> None:
        while True:
            topic, payload = self._q.get()
            try:
                body = json.dumps({"topic": topic, "payload": payload}).encode("utf-8")
                headers = {"Content-Type": "application/json"}
                if self.secret:
                    headers["X-PicoVault-Webhook-Secret"] = self.secret
                req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=4):
                    pass
            except Exception as exc:
                print(f"\n[WEBHOOK] Delivery warning ({exc})", file=sys.stderr)


# ---------------------------------------------------------------------------
# MQTT Runner + Interactive Hardware CLI
# ---------------------------------------------------------------------------
class SimulatorRunner:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        kiosk_id: str,
        cloudinary_cloud: str,
        cloudinary_preset: str,
        webhook_url: str = "",
        webhook_secret: str = "",
    ) -> None:
        if mqtt is None:
            raise RuntimeError("paho-mqtt is not installed. Run: pip install -r simulator/requirements.txt")

        self.kiosk_id = kiosk_id
        self.prefix = f"smartlocker/{kiosk_id}"
        self.uploader = CloudinaryUploader(cloudinary_cloud, cloudinary_preset)
        self.webhook = WebhookMirror(webhook_url, webhook_secret)
        self.sm = KioskStateMachine(kiosk_id=kiosk_id, uploader=self.uploader)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.connected_event = threading.Event()
        self._was_locked_prev = False

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"pico-sim-{kiosk_id}-{uuid.uuid4().hex[:6]}",
            protocol=mqtt.MQTTv311,
        )
        if username:
            self.client.username_pw_set(username, password)
        self.client.tls_set(cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.will_set(f"{self.prefix}/status", payload="offline", qos=1, retain=True)

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.host = host
        self.port = port

    def start(self) -> None:
        print(f"[MQTT] Connecting to mqtts://{self.host}:{self.port} (kiosk_id={self.kiosk_id})...")
        self.client.connect(self.host, self.port, keepalive=30)
        self.client.loop_start()
        if not self.connected_event.wait(timeout=12):
            raise TimeoutError("Timed out waiting for EMQX connection. Check host/port/credentials.")

        poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        poll_thread.start()

    def stop(self, simulate_power_loss: bool = False) -> None:
        self.stop_event.set()
        if simulate_power_loss:
            # Drop TCP socket abruptly without MQTT DISCONNECT so EMQX fires LWT "offline"
            sock = self.client.socket()
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self.client.loop_stop()
            print("[POWER LOSS] Socket severed abruptly — EMQX LWT will publish 'offline' after keepalive.")
            return

        try:
            self.client.publish(f"{self.prefix}/status", payload="offline", qos=1, retain=True)
            self.webhook.send(f"{self.prefix}/status", "offline")
            self.client.disconnect()
        finally:
            self.client.loop_stop()

    def _on_connect(self, client: Any, _userdata: Any, _flags: Any, reason_code: Any, _props: Any = None) -> None:
        if reason_code != 0:
            print(f"[MQTT] Connection rejected: {reason_code}")
            return
        print("[MQTT] Connected to EMQX Cloud Serverless over TLS.")
        client.subscribe(f"{self.prefix}/cmd", qos=1)
        client.publish(f"{self.prefix}/status", payload="online", qos=1, retain=True)
        self.webhook.send(f"{self.prefix}/status", "online")
        with self.lock:
            self._publish_state()
        self.connected_event.set()

    def _on_disconnect(self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, _props: Any = None) -> None:
        if not self.stop_event.is_set():
            print(f"\n[MQTT] Disconnected ({reason_code}). Reconnecting...")

    def _on_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception as exc:
            print(f"\n[CMD ERROR] Invalid JSON on {msg.topic}: {exc}")
            return

        with self.lock:
            result = self.sm.handle_command(payload)
            self._emit_result(result)

    def _poll_loop(self) -> None:
        """Polls DS18B20 every 10s and updates countdown while keypad is locked out."""
        last_temp_poll = time.monotonic()
        while not self.stop_event.wait(timeout=1.0):
            now = time.monotonic()
            with self.lock:
                locked_now = self.sm.keypad_locked
                if now - last_temp_poll >= TEMP_POLL_INTERVAL_S:
                    last_temp_poll = now
                    res = self.sm.tick_10s(drift=True)
                    self._emit_result(res)
                elif locked_now or self._was_locked_prev:
                    # Publish live countdown ticks during 30s BAD_PIN_LOCKOUT
                    res = self.sm.tick_10s(drift=False)
                    self._emit_result(res)
                self._was_locked_prev = locked_now

    def _emit_result(self, result: dict[str, Any]) -> None:
        client_id = result.get("client_id")
        response = result.get("response")
        if client_id and response:
            self.client.publish(f"{self.prefix}/resp/{client_id}", json.dumps(response), qos=1, retain=False)

        for ev in result.get("events", []):
            self.client.publish(f"{self.prefix}/events", json.dumps(ev), qos=1, retain=False)
            self.webhook.send(f"{self.prefix}/events", ev)
            print(f"\n[EVENT:{ev['severity'].upper()}] {ev['type']} -> {ev['message']}")

        for media_msg in result.get("media", []):
            self.client.publish(f"{self.prefix}/media", json.dumps(media_msg), qos=1, retain=False)
            self.webhook.send(f"{self.prefix}/media", media_msg)
            print(f"[ESP32-S3] Media pushed ({media_msg['kind']}, {media_msg['source']}): {media_msg['url'][:70]}...")

        if result.get("state_changed"):
            self._publish_state()

    def _publish_state(self) -> None:
        state_obj = self.sm.to_public_state()
        self.client.publish(f"{self.prefix}/state", json.dumps(state_obj), qos=1, retain=True)
        self.webhook.send(f"{self.prefix}/state", state_obj)

    # ------------------------------------------------------------------
    # Interactive CLI Helpers
    # ------------------------------------------------------------------
    def print_status(self) -> None:
        with self.lock:
            st = self.sm.to_public_state()
            print("\n" + "=" * 72)
            print(
                f"Kiosk: {st['kiosk_id']} | DS18B20 (GP2): {st['telemetry']['temp_c']:.1f}°C "
                f"{'[OVERHEAT!]' if st['telemetry']['overheat_alert'] else '[OK]'} | "
                f"Keypad: {'LOCKED ' + str(st['security']['keypad_lockout_remaining_s']) + 's' if st['security']['keypad_locked'] else 'READY'}"
            )
            print("-" * 72)
            for bid in ("1", "2"):
                b = st["boxes"][bid]
                priv = self.sm.boxes[int(bid)].booking
                pin_hint = ""
                if priv:
                    pin_hint = f" | DropPIN={priv.drop_pin or 'WIPED'} PickupPIN={priv.pickup_pin} Pass={priv.passcode}"
                print(
                    f"Box {bid}: {b['status']:<9} | SG90={b['servo_angle']:>2}° | "
                    f"Door={'OPEN' if b['door_open'] else 'CLOSED':<6} | "
                    f"TCRT={b['adc_raw']:>5} ({'PARCEL' if b['parcel_present'] else 'EMPTY '}) | "
                    f"Tamper={'YES' if b['tamper_alert'] else 'NO'} | Photos={b['photo_count']}{pin_hint}"
                )
            print("=" * 72)

    def run_cli(self) -> None:
        menu = """
--- Hardware Simulator CLI (4x4 Keypad + 3 Protocols + ESP32-S3) ---
  1) Enter 6-digit PIN on 4x4 Keypad (Courier Drop / Resident Pickup)
  2) Open / Close Box Door (MC-38 Reed Switch GP16/GP19)
  3) Place / Remove Parcel (TCRT5000 read_u16 0-65535 GP26/GP27)
  4) Shortcut: Simulate Empty-Drop Fraud on a RESERVED box
  5) Shortcut: Simulate Forced-Open Tamper (open door while SG90 = 0°)
  6) Shortcut: Simulate 3x Wrong PIN -> 30s BAD_PIN_LOCKOUT + Intruder Photo
  7) Set DS18B20 Temperature (e.g. 34.5 for OVERHEAT, 24.5 normal)
  8) Clear Box Tamper Alert
  9) Simulate Power Loss (abrupt disconnect -> LWT 'offline')
  s) Show Live Pinout & Hardware State (includes simulator PINs)
  q) Graceful Quit (publishes 'offline')
"""
        print(menu)
        self.print_status()
        while not self.stop_event.is_set():
            try:
                choice = input("\nsim> ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                choice = "q"

            if choice == "s" or choice == "":
                self.print_status()
            elif choice == "h" or choice == "?":
                print(menu)
            elif choice == "1":
                pin = input("Enter 6-digit keypad PIN: ").strip()
                with self.lock:
                    res = self.sm.submit_keypad_pin(pin)
                    print(f"[KEYPAD] {res['message']}")
                    self._emit_result(res)
            elif choice == "2":
                bid = self._prompt_box()
                if bid:
                    with self.lock:
                        new_open = not self.sm.boxes[bid].door_open
                        res = self.sm.set_door_open(bid, new_open)
                        self._emit_result(res)
            elif choice == "3":
                bid = self._prompt_box()
                if bid:
                    with self.lock:
                        new_present = not self.sm.boxes[bid].parcel_present
                        res = self.sm.set_parcel_present(bid, new_present)
                        self._emit_result(res)
            elif choice == "4":
                bid = self._prompt_box()
                if bid:
                    with self.lock:
                        box = self.sm.boxes[bid]
                        if box.status != "RESERVED" or not box.booking or not box.booking.drop_pin:
                            print(f"[SIM] Box {bid} must be RESERVED with an unused drop_pin first.")
                            continue
                        pin = box.booking.drop_pin
                        self._emit_result(self.sm.submit_keypad_pin(pin))
                        self._emit_result(self.sm.set_door_open(bid, True))
                        self._emit_result(self.sm.set_parcel_present(bid, False))
                        self._emit_result(self.sm.set_door_open(bid, False))
            elif choice == "5":
                bid = self._prompt_box()
                if bid:
                    with self.lock:
                        if self.sm.boxes[bid].servo_angle != 0:
                            print(f"[SIM] Box {bid} servo is currently unlocked; locking first to test forced tamper.")
                            self.sm.boxes[bid].servo_angle = 0
                        self._emit_result(self.sm.set_door_open(bid, True))
            elif choice == "6":
                with self.lock:
                    for i in range(3):
                        res = self.sm.submit_keypad_pin("000000" if i < 2 else "999999")
                        self._emit_result(res)
            elif choice == "7":
                raw_t = input("New DS18B20 temperature in °C (e.g. 34.5): ").strip()
                try:
                    t = float(raw_t)
                except ValueError:
                    print("Invalid number.")
                    continue
                with self.lock:
                    self._emit_result(self.sm.set_temperature(t))
            elif choice == "8":
                bid = self._prompt_box()
                if bid:
                    with self.lock:
                        res = self.sm.clear_tamper(bid)
                        print(f"[SIM] {res['message']}")
                        self._emit_result(res)
            elif choice == "9":
                self.stop(simulate_power_loss=True)
                break
            elif choice == "q":
                self.stop(simulate_power_loss=False)
                break
            else:
                print("Unknown option. Type 'h' for menu.")

    @staticmethod
    def _prompt_box() -> Optional[int]:
        raw = input("Box number (1 or 2): ").strip()
        if raw in ("1", "2"):
            return int(raw)
        print("Please enter 1 or 2.")
        return None


def _load_dotenv(env_path: Path) -> dict[str, str]:
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        loaded[k.strip()] = v.strip().strip('"').strip("'")
    return loaded


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Smart Parcel Kiosk v7 Hardware Simulator")
    parser.add_argument("--host", help="EMQX Cloud Serverless host (e.g. xxxxx.emqxsl.com)")
    parser.add_argument("--port", type=int, default=None, help="MQTTS port (default: 8883)")
    parser.add_argument("--username", help="EMQX MQTT username")
    parser.add_argument("--password", help="EMQX MQTT password")
    parser.add_argument("--kiosk-id", default=None, help="Kiosk ID (default: kiosk-01)")
    parser.add_argument("--cloudinary-cloud", default=None, help="Cloudinary cloud name")
    parser.add_argument("--cloudinary-preset", default=None, help="Cloudinary unsigned preset (default: smart_locker)")
    parser.add_argument("--webhook-url", default=None, help="Optional local v8 webhook URL (e.g. http://localhost:3000/api/webhooks/emqx)")
    parser.add_argument("--webhook-secret", default=None, help="Optional X-PicoVault-Webhook-Secret header value")
    args = parser.parse_args(argv)

    env_file_vars = _load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    env_file_vars.update(_load_dotenv(Path(__file__).resolve().parent / ".env"))

    def cfg(arg_val: Any, env_key: str, default: str = "") -> str:
        if arg_val is not None:
            return str(arg_val)
        return os.environ.get(env_key) or env_file_vars.get(env_key) or default

    host = cfg(args.host, "EMQX_HOST")
    if not host:
        host = input("EMQX Host (e.g. xxxxx.ala.us-east-1.emqxsl.com): ").strip()
    port = int(cfg(args.port, "EMQX_PORT", "8883"))
    username = cfg(args.username, "EMQX_USERNAME")
    if not username:
        username = input("EMQX Username: ").strip()
    password = cfg(args.password, "EMQX_PASSWORD")
    if not password:
        password = input("EMQX Password: ").strip()
    kiosk_id = cfg(args.kiosk_id, "KIOSK_ID", "kiosk-01")
    cloud_name = cfg(args.cloudinary_cloud, "CLOUDINARY_CLOUD_NAME", "")
    cloud_preset = cfg(args.cloudinary_preset, "CLOUDINARY_UPLOAD_PRESET", "smart_locker")
    webhook_url = cfg(args.webhook_url, "WEBHOOK_URL", "")
    webhook_secret = cfg(args.webhook_secret, "WEBHOOK_SECRET", "")

    runner = SimulatorRunner(
        host=host,
        port=port,
        username=username,
        password=password,
        kiosk_id=kiosk_id,
        cloudinary_cloud=cloud_name,
        cloudinary_preset=cloud_preset,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
    )
    runner.start()
    runner.run_cli()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
