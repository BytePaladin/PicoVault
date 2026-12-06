import {
  checkLoginLockout,
  clearLoginFailures,
  getClientIp,
  readJsonBody,
  recordLoginFailure,
  sanitizeUser,
  sendJson,
  setAuthCookie,
  signSessionToken,
  verifyPassword,
} from "../_lib/auth.js";
import { ensureSchema, getSql } from "../_lib/db.js";

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }

  try {
    await ensureSchema();
    const body = await readJsonBody(req);
    const identifier = String(body.identifier || body.username || body.account_number || "").trim();
    const password = String(body.password || "");

    if (!identifier || !password) {
      return sendJson(res, 400, { error: "Username/Account # and password are required." });
    }

    const sql = getSql();
    const ip = getClientIp(req);
    const rateKey = `acct:${identifier.toLowerCase()}`;
    const ipRateKey = `ip:${ip}`;

    const acctLock = await checkLoginLockout(sql, rateKey);
    const ipLock = await checkLoginLockout(sql, ipRateKey);
    if (acctLock.locked || ipLock.locked) {
      const retry = Math.max(acctLock.retryAfterSec, ipLock.retryAfterSec);
      return sendJson(res, 429, {
        error: `Too many failed login attempts. Try again in ${retry}s.`,
        retry_after_s: retry,
      });
    }

    const rows = await sql`
      SELECT id, account_number, flat_no, role, username, password_hash, is_active, must_change_password, created_at, updated_at
      FROM users
      WHERE LOWER(username) = LOWER(${identifier})
         OR UPPER(account_number) = UPPER(${identifier})
      LIMIT 1
    `;
    const user = rows[0];

    if (!user || !verifyPassword(password, user.password_hash)) {
      const f1 = await recordLoginFailure(sql, rateKey);
      const f2 = await recordLoginFailure(sql, ipRateKey);
      if (f1.locked || f2.locked) {
        return sendJson(res, 429, {
          error: "Too many failed login attempts. Account locked for 5 minutes.",
          retry_after_s: 300,
        });
      }
      return sendJson(res, 401, {
        error: `Invalid credentials (${f1.remainingAttempts} attempt(s) remaining before 5-min lockout).`,
      });
    }

    if (!user.is_active) {
      return sendJson(res, 403, { error: "Account is deactivated. Contact building admin." });
    }

    await clearLoginFailures(sql, rateKey);
    await clearLoginFailures(sql, ipRateKey);

    const safeUser = sanitizeUser(user);
    const token = signSessionToken(safeUser);
    setAuthCookie(req, res, token);

    return sendJson(res, 200, { ok: true, user: safeUser });
  } catch (err) {
    console.error("[/api/auth/login]", err);
    return sendJson(res, 500, { error: "Login failed due to a server error." });
  }
}
