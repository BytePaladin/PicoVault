import { readJsonBody, requireAuth, sendJson } from "../_lib/auth.js";
import { getKioskId, getSql } from "../_lib/db.js";
import { sendKioskCommand } from "../_lib/mqtt.js";

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const user = await requireAuth(req, res);
  if (!user) return;

  try {
    const body = await readJsonBody(req);
    const bookingId = body.booking_id ? String(body.booking_id).trim() : null;
    const boxId = body.box_id !== undefined && body.box_id !== null ? Number(body.box_id) : null;

    const sql = getSql();
    const kioskId = getKioskId();

    let rows = [];
    if (bookingId) {
      rows = await sql`
        SELECT * FROM bookings
        WHERE booking_id = ${bookingId} AND kiosk_id = ${kioskId}
        LIMIT 1
      `;
    } else if (boxId === 1 || boxId === 2) {
      rows = await sql`
        SELECT * FROM bookings
        WHERE kiosk_id = ${kioskId} AND box_id = ${boxId} AND status = 'RESERVED'
        ORDER BY reserved_at DESC
        LIMIT 1
      `;
    } else {
      return sendJson(res, 400, { error: "Provide booking_id or box_id (1 or 2)." });
    }

    const booking = rows[0];
    if (!booking) {
      return sendJson(res, 404, { error: "Reservation not found." });
    }

    if (booking.user_id !== user.id && user.role !== "admin") {
      return sendJson(res, 403, { error: "You are not authorized to cancel this reservation." });
    }

    if (booking.status !== "RESERVED") {
      return sendJson(res, 409, { error: `Cannot cancel booking in status ${booking.status}.` });
    }

    const resp = await sendKioskCommand("CANCEL_RESERVE", {
      box_id: booking.box_id,
      flat_no: booking.flat_no,
      passcode: booking.internal_passcode,
    });

    if (!resp.ok) {
      return sendJson(res, 409, { error: resp.message || "Pico W rejected cancellation.", code: resp.code });
    }

    await sql`
      UPDATE bookings
      SET status = 'CANCELLED',
          drop_pin = NULL,
          pickup_pin = NULL,
          completed_at = NOW()
      WHERE booking_id = ${booking.booking_id}
    `;

    const ksRows = await sql`SELECT boxes_json FROM kiosk_state WHERE kiosk_id = ${kioskId} LIMIT 1`;
    if (ksRows[0]?.boxes_json) {
      const boxes = { ...ksRows[0].boxes_json };
      const key = String(booking.box_id);
      if (boxes[key]) {
        boxes[key] = {
          ...boxes[key],
          status: "AVAILABLE",
          flat_no: null,
          perishable: false,
          booking_id: null,
          photo_count: 0,
        };
        await sql`
          UPDATE kiosk_state
          SET boxes_json = ${JSON.stringify(boxes)}::jsonb, updated_at = NOW()
          WHERE kiosk_id = ${kioskId}
        `;
      }
    }

    return sendJson(res, 200, { ok: true, message: resp.message, booking_id: booking.booking_id });
  } catch (err) {
    console.error("[POST /api/kiosk/cancel]", err);
    return sendJson(res, 502, { error: err.message || "Failed to cancel reservation." });
  }
}
