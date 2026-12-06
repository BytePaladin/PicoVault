import crypto from "node:crypto";
import { readJsonBody, requireAuth, sendJson } from "../_lib/auth.js";
import { getKioskId, getSql } from "../_lib/db.js";
import { sendKioskCommand } from "../_lib/mqtt.js";

export function generateInternalPasscode() {
  return String(crypto.randomInt(0, 10000)).padStart(4, "0");
}

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const user = await requireAuth(req, res);
  if (!user) return;

  try {
    const body = await readJsonBody(req);
    const boxId = Number(body.box_id);
    const perishable = Boolean(body.perishable);

    if (boxId !== 1 && boxId !== 2) {
      return sendJson(res, 400, { error: "box_id must be 1 or 2." });
    }

    const sql = getSql();
    const kioskId = getKioskId();

    // Enforce user's immutable account flat_no and account_number
    const flatNo = user.flat_no;
    const accountNumber = user.account_number;
    const internalPasscode = generateInternalPasscode();

    const resp = await sendKioskCommand("RESERVE", {
      box_id: boxId,
      flat_no: flatNo,
      passcode: internalPasscode,
      perishable,
    });

    if (!resp.ok || !resp.booking) {
      return sendJson(res, 409, {
        error: resp.message || `Box ${boxId} could not be reserved.`,
        code: resp.code,
      });
    }

    const b = resp.booking;
    await sql`
      INSERT INTO bookings (
        booking_id, kiosk_id, box_id, user_id, account_number, flat_no,
        perishable, status, internal_passcode, drop_pin, pickup_pin, drop_pin_used, reserved_at
      )
      VALUES (
        ${b.booking_id}, ${kioskId}, ${boxId}, ${user.id}, ${accountNumber}, ${flatNo},
        ${perishable}, 'RESERVED', ${internalPasscode}, ${b.drop_pin}, ${b.pickup_pin}, FALSE, NOW()
      )
      ON CONFLICT (booking_id) DO NOTHING
    `;

    // Optimistically update kiosk_state box status so immediate UI polls match
    const ksRows = await sql`SELECT boxes_json FROM kiosk_state WHERE kiosk_id = ${kioskId} LIMIT 1`;
    if (ksRows[0]?.boxes_json) {
      const boxes = { ...ksRows[0].boxes_json };
      const key = String(boxId);
      boxes[key] = {
        ...(boxes[key] || { box_id: boxId }),
        status: "RESERVED",
        flat_no: flatNo,
        perishable,
        booking_id: b.booking_id,
        photo_count: 0,
      };
      await sql`
        UPDATE kiosk_state
        SET boxes_json = ${JSON.stringify(boxes)}::jsonb, updated_at = NOW()
        WHERE kiosk_id = ${kioskId}
      `;
    }

    return sendJson(res, 201, {
      ok: true,
      message: resp.message,
      booking: {
        booking_id: b.booking_id,
        kiosk_id: kioskId,
        box_id: boxId,
        account_number: accountNumber,
        flat_no: flatNo,
        perishable,
        status: "RESERVED",
        is_mine: true,
        drop_pin: b.drop_pin,
        pickup_pin: b.pickup_pin,
        drop_pin_used: false,
        reserved_at: b.reserved_at,
        photos: [],
      },
    });
  } catch (err) {
    console.error("[POST /api/kiosk/reserve]", err);
    return sendJson(res, 502, { error: err.message || "Failed to reach Pico W over EMQX." });
  }
}
