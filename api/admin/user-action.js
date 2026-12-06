import {
  clearLoginFailures,
  hashPassword,
  readJsonBody,
  requireAdmin,
  sanitizeUser,
  sendJson,
} from "../_lib/auth.js";
import { getSql } from "../_lib/db.js";

export default async function handler(req, res) {
  if (req.method !== "PATCH") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const admin = await requireAdmin(req, res);
  if (!admin) return;

  try {
    const body = await readJsonBody(req);
    const userId = String(body.user_id || "").trim();
    const action = String(body.action || "").trim();

    if (!userId || !action) {
      return sendJson(res, 400, { error: "user_id and action are required." });
    }

    const sql = getSql();
    const targetRows = await sql`
      SELECT id, account_number, flat_no, role, username, is_active, must_change_password
      FROM users
      WHERE id = ${userId}
      LIMIT 1
    `;
    const target = targetRows[0];
    if (!target) {
      return sendJson(res, 404, { error: "User not found." });
    }

    if (action === "toggle_active") {
      if (target.id === admin.id) {
        return sendJson(res, 400, { error: "Admin cannot deactivate their own account." });
      }
      const nextActive = !Boolean(target.is_active);
      const updated = await sql`
        UPDATE users
        SET is_active = ${nextActive}, updated_at = NOW()
        WHERE id = ${userId}
        RETURNING id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
      `;
      return sendJson(res, 200, { ok: true, user: sanitizeUser(updated[0]) });
    }

    if (action === "reset_password") {
      const newPassword = String(body.new_password || "");
      if (newPassword.length < 8 || newPassword.length > 128) {
        return sendJson(res, 400, { error: "Temporary reset password must be 8–128 characters." });
      }
      const passwordHash = hashPassword(newPassword);
      const updated = await sql`
        UPDATE users
        SET password_hash = ${passwordHash}, must_change_password = TRUE, updated_at = NOW()
        WHERE id = ${userId}
        RETURNING id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
      `;
      await clearLoginFailures(sql, `acct:${target.username.toLowerCase()}`);
      await clearLoginFailures(sql, `acct:${target.account_number.toLowerCase()}`);
      return sendJson(res, 200, { ok: true, user: sanitizeUser(updated[0]) });
    }

    return sendJson(res, 400, { error: `Unsupported action: ${action}` });
  } catch (err) {
    console.error("[PATCH /api/admin/user-action]", err);
    return sendJson(res, 500, { error: "Failed to execute admin user action." });
  }
}
