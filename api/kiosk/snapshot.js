import { requireAuth, sendJson } from "../_lib/auth.js";
import { getKioskId, getSql } from "../_lib/db.js";

const RESIDENT_GLOBAL_EVENT_TYPES = new Set([
  "OVERHEAT_ALERT",
  "OVERHEAT_CLEARED",
  "BAD_PIN_LOCKOUT",
  "LOCKOUT_EXPIRED",
]);

function normalizeBoxes(rawBoxes) {
  const src = rawBoxes && typeof rawBoxes === "object" ? rawBoxes : {};
  const out = {};
  for (const bid of ["1", "2"]) {
    const b = src[bid] || {
      box_id: Number(bid),
      status: "AVAILABLE",
      servo_angle: 0,
      door_open: false,
      parcel_present: false,
      adc_raw: 58000,
      adc_threshold: 30000,
      tamper_alert: false,
      unlock_session: null,
      flat_no: null,
      perishable: false,
      booking_id: null,
      photo_count: 0,
    };
    const defaultServo = bid === "1" ? "GP14" : "GP18";
    out[bid] = {
      ...b,
      pins: {
        tcrt_gpio: b.pins?.tcrt_gpio || (bid === "1" ? "GP26" : "GP27"),
        reed_gpio: b.pins?.reed_gpio || (bid === "1" ? "GP16" : "GP19"),
        servo_gpio: bid === "2" ? "GP18" : b.pins?.servo_gpio || defaultServo,
      },
    };
  }
  return out;
}

export function buildRbacSnapshot({ user, kioskState, bookings, events, media }) {
  const isAdmin = user.role === "admin";
  const mediaByBooking = new Map();
  for (const m of media || []) {
    if (!m.booking_id) continue;
    if (!mediaByBooking.has(m.booking_id)) {
      mediaByBooking.set(m.booking_id, []);
    }
    mediaByBooking.get(m.booking_id).push({
      id: m.id,
      box_id: m.box_id,
      kind: m.kind,
      url: m.url,
      source: m.source,
      captured_at: m.captured_at,
    });
  }

  const visibleBookings = [];
  for (const b of bookings || []) {
    const isMine = b.user_id === user.id;
    if (!isAdmin && !isMine) continue;
    visibleBookings.push({
      booking_id: b.booking_id,
      kiosk_id: b.kiosk_id,
      box_id: b.box_id,
      account_number: b.account_number,
      flat_no: b.flat_no,
      perishable: Boolean(b.perishable),
      status: b.status,
      is_mine: isMine,
      drop_pin: isMine ? b.drop_pin : null,
      pickup_pin: isMine ? b.pickup_pin : null,
      drop_pin_used: Boolean(b.drop_pin_used),
      reserved_at: b.reserved_at,
      occupied_at: b.occupied_at,
      completed_at: b.completed_at,
      photos: isMine
        ? mediaByBooking.get(b.booking_id) || []
        : (mediaByBooking.get(b.booking_id) || []).filter((p) => p.kind === "TAMPER" || p.kind === "BAD_PIN"),
    });
  }

  const visibleEvents = (events || [])
    .filter((ev) => {
      if (isAdmin) return true;
      if (ev.flat_no && ev.flat_no.toUpperCase() === user.flat_no.toUpperCase()) return true;
      return RESIDENT_GLOBAL_EVENT_TYPES.has(ev.type);
    })
    .map((ev) => ({
      id: ev.id,
      kiosk_id: ev.kiosk_id,
      box_id: ev.box_id,
      flat_no: ev.flat_no,
      type: ev.type,
      severity: ev.severity,
      message: ev.message,
      ts: ev.ts,
      ...(isAdmin ? { extra: ev.extra_json || {} } : {}),
    }));

  const intruderMedia = isAdmin
    ? (media || [])
        .filter((m) => m.kind === "TAMPER" || m.kind === "BAD_PIN")
        .map((m) => ({
          id: m.id,
          box_id: m.box_id,
          booking_id: m.booking_id,
          flat_no: m.flat_no,
          kind: m.kind,
          url: m.url,
          source: m.source,
          captured_at: m.captured_at,
        }))
    : [];

  return {
    ok: true,
    kiosk: {
      kiosk_id: kioskState?.kiosk_id || "kiosk-01",
      lwt_status: kioskState?.lwt_status || "unknown",
      telemetry: {
        temp_c: kioskState?.temp_c ?? null,
        overheat_threshold_c: 32.0,
        overheat_alert: Boolean(kioskState?.overheat_alert),
        ds18b20_gpio: "GP2",
      },
      security: {
        keypad_locked: Boolean(kioskState?.keypad_locked),
        keypad_lockout_remaining_s: Number(kioskState?.keypad_lockout_remaining_s || 0),
        bad_pin_attempts: Number(kioskState?.bad_pin_attempts || 0),
      },
      boxes: normalizeBoxes(kioskState?.boxes_json),
      updated_at: kioskState?.updated_at || null,
    },
    bookings: visibleBookings,
    events: visibleEvents,
    intruder_media: intruderMedia,
  };
}

export default async function handler(req, res) {
  if (req.method !== "GET") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const user = await requireAuth(req, res);
  if (!user) return;

  try {
    const sql = getSql();
    const kioskId = getKioskId();

    const [kioskRows, bookingRows, eventRows, mediaRows] = await Promise.all([
      sql`SELECT * FROM kiosk_state WHERE kiosk_id = ${kioskId} LIMIT 1`,
      user.role === "admin"
        ? sql`
            SELECT booking_id, kiosk_id, box_id, user_id, account_number, flat_no, perishable,
                   status, drop_pin, pickup_pin, drop_pin_used, reserved_at, occupied_at, completed_at
            FROM bookings
            WHERE kiosk_id = ${kioskId}
            ORDER BY reserved_at DESC
            LIMIT 40
          `
        : sql`
            SELECT booking_id, kiosk_id, box_id, user_id, account_number, flat_no, perishable,
                   status, drop_pin, pickup_pin, drop_pin_used, reserved_at, occupied_at, completed_at
            FROM bookings
            WHERE kiosk_id = ${kioskId} AND user_id = ${user.id}
            ORDER BY reserved_at DESC
            LIMIT 20
          `,
      sql`
        SELECT id, kiosk_id, box_id, flat_no, type, severity, message, extra_json, ts
        FROM kiosk_events
        WHERE kiosk_id = ${kioskId}
        ORDER BY ts DESC
        LIMIT 100
      `,
      sql`
        SELECT id, kiosk_id, box_id, booking_id, flat_no, kind, url, source, captured_at
        FROM media_photos
        WHERE kiosk_id = ${kioskId}
        ORDER BY captured_at DESC
        LIMIT 80
      `,
    ]);

    const snapshot = buildRbacSnapshot({
      user,
      kioskState: kioskRows[0] || null,
      bookings: bookingRows,
      events: eventRows,
      media: mediaRows,
    });

    return sendJson(res, 200, snapshot);
  } catch (err) {
    console.error("[GET /api/kiosk/snapshot]", err);
    return sendJson(res, 500, { error: "Failed to load kiosk snapshot." });
  }
}
