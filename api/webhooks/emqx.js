import crypto from "node:crypto";
import { readJsonBody, sendJson, timingSafeEqualStr } from "../_lib/auth.js";
import { ensureSchema, getKioskId, getSql } from "../_lib/db.js";

export function normalizeLwtStatus(payload) {
  if (payload && typeof payload === "object") {
    const inner = payload.status ?? payload.lwt_status ?? "";
    const text = String(inner).trim().replace(/^"|"$/g, "").toLowerCase();
    return text === "online" ? "online" : "offline";
  }
  const text = String(payload ?? "")
    .trim()
    .replace(/^"|"$/g, "")
    .toLowerCase();
  return text === "online" ? "online" : "offline";
}

export function parseWebhookEnvelopes(rawBody) {
  if (Array.isArray(rawBody)) {
    return rawBody.flatMap((item) => parseWebhookEnvelopes(item));
  }
  if (!rawBody || typeof rawBody !== "object") {
    return [];
  }
  if (typeof rawBody.topic === "string") {
    let payload = rawBody.payload;
    if (typeof payload === "string") {
      const trimmed = payload.trim();
      if (
        (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
        (trimmed.startsWith("[") && trimmed.endsWith("]"))
      ) {
        try {
          payload = JSON.parse(trimmed);
        } catch {
          // keep raw plain-text payload (e.g. "online" / "offline")
        }
      }
    }
    return [{ topic: rawBody.topic.trim(), payload }];
  }
  return [];
}

async function processEnvelope(sql, defaultKioskId, { topic, payload }) {
  const parts = topic.split("/");
  if (parts.length < 3 || parts[0] !== "smartlocker") {
    return { ignored: true, topic };
  }

  const kioskId = parts[1] || defaultKioskId;
  const channel = parts.slice(2).join("/");

  if (channel === "status") {
    const lwtStatus = normalizeLwtStatus(payload);
    await sql`
      INSERT INTO kiosk_state (kiosk_id, lwt_status, updated_at)
      VALUES (${kioskId}, ${lwtStatus}, NOW())
      ON CONFLICT (kiosk_id) DO UPDATE SET
        lwt_status = EXCLUDED.lwt_status,
        updated_at = NOW()
    `;
    return { ok: true, channel: "status", lwt_status: lwtStatus };
  }

  if (channel === "state" && payload && typeof payload === "object") {
    const tel = payload.telemetry || {};
    const sec = payload.security || {};
    const boxes = payload.boxes || {};

    await sql`
      INSERT INTO kiosk_state (
        kiosk_id, temp_c, overheat_alert, keypad_locked,
        keypad_lockout_remaining_s, bad_pin_attempts, boxes_json, raw_state, updated_at
      )
      VALUES (
        ${kioskId},
        ${tel.temp_c ?? null},
        ${Boolean(tel.overheat_alert)},
        ${Boolean(sec.keypad_locked)},
        ${Number(sec.keypad_lockout_remaining_s || 0)},
        ${Number(sec.bad_pin_attempts || 0)},
        ${JSON.stringify(boxes)}::jsonb,
        ${JSON.stringify(payload)}::jsonb,
        NOW()
      )
      ON CONFLICT (kiosk_id) DO UPDATE SET
        temp_c = EXCLUDED.temp_c,
        overheat_alert = EXCLUDED.overheat_alert,
        keypad_locked = EXCLUDED.keypad_locked,
        keypad_lockout_remaining_s = EXCLUDED.keypad_lockout_remaining_s,
        bad_pin_attempts = EXCLUDED.bad_pin_attempts,
        boxes_json = EXCLUDED.boxes_json,
        raw_state = EXCLUDED.raw_state,
        updated_at = NOW()
    `;

    // Sync authoritative box lifecycle into bookings (including wiping both PINs on AVAILABLE)
    for (const bidKey of ["1", "2"]) {
      const box = boxes[bidKey];
      if (!box) continue;
      const boxId = Number(box.box_id || bidKey);

      if (box.status === "OCCUPIED" && box.booking_id) {
        await sql`
          UPDATE bookings
          SET status = 'OCCUPIED',
              drop_pin = NULL,
              drop_pin_used = TRUE,
              occupied_at = COALESCE(occupied_at, NOW())
          WHERE booking_id = ${box.booking_id}
            AND status IN ('RESERVED', 'OCCUPIED')
        `;
      } else if (box.status === "AVAILABLE") {
        await sql`
          UPDATE bookings
          SET status = CASE WHEN drop_pin_used THEN 'PICKUP_COMPLETED' ELSE 'CANCELLED' END,
              drop_pin = NULL,
              pickup_pin = NULL,
              completed_at = COALESCE(completed_at, NOW())
          WHERE kiosk_id = ${kioskId}
            AND box_id = ${boxId}
            AND status IN ('RESERVED', 'OCCUPIED')
        `;
      }
    }

    return { ok: true, channel: "state" };
  }

  if (channel === "events" && payload && typeof payload === "object") {
    const evId = String(payload.id || crypto.randomUUID());
    const evType = String(payload.type || "EVENT");
    const severity = String(payload.severity || "info");
    const message = String(payload.message || "");
    const boxId = payload.box_id !== undefined && payload.box_id !== null ? Number(payload.box_id) : null;
    const flatNo = payload.flat_no ? String(payload.flat_no).toUpperCase() : null;
    const ts = payload.ts || new Date().toISOString();

    const extra = { ...payload };
    delete extra.id;
    delete extra.ts;
    delete extra.kiosk_id;
    delete extra.type;
    delete extra.severity;
    delete extra.message;
    delete extra.box_id;
    delete extra.flat_no;

    await sql`
      INSERT INTO kiosk_events (id, kiosk_id, box_id, flat_no, type, severity, message, extra_json, ts)
      VALUES (
        ${evId}, ${kioskId}, ${boxId}, ${flatNo}, ${evType}, ${severity}, ${message},
        ${JSON.stringify(extra)}::jsonb, ${ts}::timestamptz
      )
      ON CONFLICT (id) DO NOTHING
    `;

    if ((evType === "PICKUP_COMPLETED" || evType === "RESERVATION_CANCELLED") && boxId) {
      const nextStatus = evType === "PICKUP_COMPLETED" ? "PICKUP_COMPLETED" : "CANCELLED";
      await sql`
        UPDATE bookings
        SET status = ${nextStatus},
            drop_pin = NULL,
            pickup_pin = NULL,
            completed_at = COALESCE(completed_at, NOW())
        WHERE kiosk_id = ${kioskId}
          AND box_id = ${boxId}
          AND status IN ('RESERVED', 'OCCUPIED')
      `;
    }

    return { ok: true, channel: "events", type: evType };
  }

  if (channel === "media" && payload && typeof payload === "object") {
    const boxId = Number(payload.box_id || 1);
    const kind = String(payload.kind || "DROP_OFF");
    const url = String(payload.url || "");
    const capturedAt = payload.captured_at || new Date().toISOString();
    const bookingId = payload.booking_id ? String(payload.booking_id) : null;
    const flatNo = payload.flat_no ? String(payload.flat_no).toUpperCase() : null;
    const source = String(payload.source || "cloudinary");

    if (!url) {
      return { ok: false, channel: "media", error: "Missing url" };
    }

    const mediaId = crypto
      .createHash("sha256")
      .update(`${kioskId}|${boxId}|${kind}|${capturedAt}|${url}`)
      .digest("hex")
      .slice(0, 24);

    await sql`
      INSERT INTO media_photos (id, kiosk_id, box_id, booking_id, flat_no, kind, url, source, captured_at)
      VALUES (${mediaId}, ${kioskId}, ${boxId}, ${bookingId}, ${flatNo}, ${kind}, ${url}, ${source}, ${capturedAt}::timestamptz)
      ON CONFLICT (id) DO NOTHING
    `;

    return { ok: true, channel: "media", kind };
  }

  return { ignored: true, topic };
}

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const expectedSecret = process.env.EMQX_WEBHOOK_SECRET || "";
  if (!expectedSecret) {
    return sendJson(res, 500, { error: "EMQX_WEBHOOK_SECRET is not configured." });
  }

  const providedSecret = String(req.headers?.["x-picovault-webhook-secret"] || "");
  if (!timingSafeEqualStr(providedSecret, expectedSecret)) {
    return sendJson(res, 401, { error: "Unauthorized webhook secret." });
  }

  try {
    await ensureSchema();
    const rawBody = await readJsonBody(req);
    const envelopes = parseWebhookEnvelopes(rawBody);
    if (envelopes.length === 0) {
      return sendJson(res, 400, { error: "Expected { topic, payload } webhook body." });
    }

    const sql = getSql();
    const defaultKioskId = getKioskId();
    const results = [];
    for (const env of envelopes) {
      results.push(await processEnvelope(sql, defaultKioskId, env));
    }

    return sendJson(res, 200, { ok: true, processed: results.length, results });
  } catch (err) {
    console.error("[POST /api/webhooks/emqx]", err);
    return sendJson(res, 500, { error: "Webhook ingestion failed." });
  }
}
