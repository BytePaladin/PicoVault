import {
  hashPassword,
  readJsonBody,
  requireAuth,
  sanitizeUser,
  sendJson,
  setAuthCookie,
  signSessionToken,
  validateProfilePatchBody,
  verifyPassword,
} from "../_lib/auth.js";
import { getSql } from "../_lib/db.js";

export default async function handler(req, res) {
  if (req.method !== "PATCH") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  const user = await requireAuth(req, res);
  if (!user) return;

  try {
    const body = await readJsonBody(req);
    const validation = validateProfilePatchBody(body);
    if (!validation.ok) {
      return sendJson(res, validation.status, { error: validation.error });
    }

    const sql = getSql();
    const rows = await sql`
      SELECT id, account_number, flat_no, role, username, password_hash, is_active, must_change_password, created_at, updated_at
      FROM users
      WHERE id = ${user.id}
      LIMIT 1
    `;
    const dbUser = rows[0];
    if (!dbUser) {
      return sendJson(res, 404, { error: "User not found." });
    }

    let nextUsername = dbUser.username;
    let nextPasswordHash = dbUser.password_hash;
    let nextMustChange = Boolean(dbUser.must_change_password);

    if (validation.username !== undefined) {
      const normalizedUsername = validation.username.toLowerCase();
      if (normalizedUsername !== dbUser.username.toLowerCase()) {
        const conflict = await sql`
          SELECT id FROM users WHERE LOWER(username) = LOWER(${normalizedUsername}) AND id <> ${user.id} LIMIT 1
        `;
        if (conflict.length > 0) {
          return sendJson(res, 409, { error: "That username is already taken." });
        }
        nextUsername = normalizedUsername;
      }
    }

    if (validation.newPassword !== undefined) {
      if (!verifyPassword(validation.currentPassword, dbUser.password_hash)) {
        return sendJson(res, 401, { error: "Current password is incorrect." });
      }
      nextPasswordHash = hashPassword(validation.newPassword);
      nextMustChange = false;
    }

    const updated = await sql`
      UPDATE users
      SET username = ${nextUsername},
          password_hash = ${nextPasswordHash},
          must_change_password = ${nextMustChange},
          updated_at = NOW()
      WHERE id = ${user.id}
      RETURNING id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
    `;

    const safeUser = sanitizeUser(updated[0]);
    setAuthCookie(req, res, signSessionToken(safeUser));
    return sendJson(res, 200, { ok: true, user: safeUser });
  } catch (err) {
    console.error("[/api/account/profile]", err);
    return sendJson(res, 500, { error: "Failed to update account profile." });
  }
}
