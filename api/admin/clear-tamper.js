import { readJsonBody, requireAdmin, sendJson } from "../_lib/auth.js";
import { getKioskId, getSql } from "../_lib/db.js";
import { sendKioskCommand } from "../_lib/mqtt.js";

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const admin = await requireAdmin(req, res);
  if (!admin) return;

  try {
    const body = await readJsonBody(req);
    const boxId = body.box_id !== undefined && body.box_id !== null ? Number(body.box_id) : undefined;
    if (boxId !== undefined && boxId !== 1 && boxId !== 2) {
      return sendJson(res, 400, { error: "box_id must be 1, 2, or omitted." });
    }

    const resp = await sendKioskCommand("CLEAR_ALERT", boxId ? { box_id: boxId } : {});
    if (!resp.ok) {
      return sendJson(res, 409, { error: resp.message || "Unable to clear tamper alert.", code: resp.code });
    }

    // Optimistically reflect cleared tamper in Postgres until webhook confirms
    const sql = getSql();
    const kioskId = getKioskId();
    const rows = await sql`SELECT boxes_json FROM kiosk_state WHERE kiosk_id = ${kioskId} LIMIT 1`;
    if (rows[0]?.boxes_json) {
      const boxes = { ...rows[0].boxes_json };
      for (const bid of boxId ? [String(boxId)] : ["1", "2"]) {
        if (boxes[bid]) {
          boxes[bid] = { ...boxes[bid], tamper_alert: false };
        }
      }
      await sql`
        UPDATE kiosk_state SET boxes_json = ${JSON.stringify(boxes)}::jsonb, updated_at = NOW()
        WHERE kiosk_id = ${kioskId}
      `;
    }

    return sendJson(res, 200, { ok: true, message: resp.message, code: resp.code });
  } catch (err) {
    console.error("[POST /api/admin/clear-tamper]", err);
    return sendJson(res, 502, { error: err.message || "Failed to reach Pico W over EMQX." });
  }
}
