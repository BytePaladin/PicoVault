import crypto from "node:crypto";
import { hashPassword, readJsonBody, requireAdmin, sanitizeUser, sendJson } from "../_lib/auth.js";
import { getSql } from "../_lib/db.js";

export default async function handler(req, res) {
  const admin = await requireAdmin(req, res);
  if (!admin) return;

  const sql = getSql();

  if (req.method === "GET") {
    try {
      const rows = await sql`
        SELECT id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
        FROM users
        ORDER BY role ASC, created_at DESC
      `;
      return sendJson(res, 200, { ok: true, users: rows.map(sanitizeUser) });
    } catch (err) {
      console.error("[GET /api/admin/users]", err);
      return sendJson(res, 500, { error: "Failed to list users." });
    }
  }

  if (req.method === "POST") {
    try {
      const body = await readJsonBody(req);
      const accountNumber = String(body.account_number || "").trim().toUpperCase();
      const flatNo = String(body.flat_no || "").trim().toUpperCase();
      const username = String(body.username || "").trim().toLowerCase();
      const password = String(body.password || "");
      const role = body.role === "admin" ? "admin" : "resident";

      if (!/^[A-Z0-9-]{2,24}$/.test(accountNumber)) {
        return sendJson(res, 400, { error: "account_number must be 2–24 alphanumeric/hyphen characters." });
      }
      if (!flatNo || flatNo.length > 12) {
        return sendJson(res, 400, { error: "flat_no must be 1–12 characters." });
      }
      if (!/^[a-zA-Z0-9_.-]{3,32}$/.test(username)) {
        return sendJson(res, 400, { error: "username must be 3–32 valid characters." });
      }
      if (password.length < 8 || password.length > 128) {
        return sendJson(res, 400, { error: "Temporary password must be 8–128 characters." });
      }

      const existing = await sql`
        SELECT account_number, username FROM users
        WHERE UPPER(account_number) = ${accountNumber} OR LOWER(username) = ${username}
        LIMIT 1
      `;
      if (existing.length > 0) {
        return sendJson(res, 409, { error: "Account number or username already exists." });
      }

      const passwordHash = hashPassword(password);
      const inserted = await sql`
        INSERT INTO users (id, account_number, flat_no, role, username, password_hash, is_active, must_change_password)
        VALUES (${crypto.randomUUID()}, ${accountNumber}, ${flatNo}, ${role}, ${username}, ${passwordHash}, TRUE, TRUE)
        RETURNING id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
      `;

      return sendJson(res, 201, { ok: true, user: sanitizeUser(inserted[0]) });
    } catch (err) {
      console.error("[POST /api/admin/users]", err);
      return sendJson(res, 500, { error: "Failed to provision user account." });
    }
  }

  return sendJson(res, 405, { error: "Method not allowed." });
}
