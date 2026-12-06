import crypto from "node:crypto";
import jwt from "jsonwebtoken";
import { ensureSchema, getSql } from "./db.js";

export const SESSION_COOKIE_NAME = "pv_session";
export const MAX_LOGIN_ATTEMPTS = 5;
export const LOCKOUT_MINUTES = 5;
export const IMMUTABLE_ACCOUNT_FIELDS = ["account_number", "flat_no", "role", "is_active", "id"];

export function hashPassword(password) {
  if (typeof password !== "string" || password.length === 0) {
    throw new Error("Password must be a non-empty string.");
  }
  const salt = crypto.randomBytes(16).toString("hex");
  const derived = crypto.scryptSync(password, salt, 64).toString("hex");
  return `${salt}:${derived}`;
}

export function verifyPassword(password, storedHash) {
  if (typeof password !== "string" || typeof storedHash !== "string") {
    return false;
  }
  const parts = storedHash.split(":");
  if (parts.length !== 2) return false;
  const [salt, expectedHex] = parts;
  if (!salt || !expectedHex) return false;

  try {
    const derived = crypto.scryptSync(password, salt, 64);
    const expected = Buffer.from(expectedHex, "hex");
    if (derived.length !== expected.length) return false;
    return crypto.timingSafeEqual(derived, expected);
  } catch {
    return false;
  }
}

function getJwtSecret() {
  const secret = process.env.JWT_SECRET;
  if (!secret || secret.length < 16) {
    throw new Error("JWT_SECRET environment variable must be configured (at least 16 characters).");
  }
  return secret;
}

export function signSessionToken(user) {
  return jwt.sign(
    {
      sub: user.id,
      role: user.role,
      account_number: user.account_number,
      flat_no: user.flat_no,
      username: user.username,
    },
    getJwtSecret(),
    { algorithm: "HS256", expiresIn: "24h" }
  );
}

export function verifySessionToken(token) {
  return jwt.verify(token, getJwtSecret(), { algorithms: ["HS256"] });
}

export function parseCookies(req) {
  const raw = req.headers?.cookie || "";
  const cookies = {};
  for (const part of raw.split(";")) {
    const idx = part.indexOf("=");
    if (idx === -1) continue;
    const key = part.slice(0, idx).trim();
    const val = part.slice(idx + 1).trim();
    if (key) {
      try {
        cookies[key] = decodeURIComponent(val);
      } catch {
        cookies[key] = val;
      }
    }
  }
  return cookies;
}

function isHttpsRequest(req) {
  return Boolean(
    process.env.VERCEL ||
      req?.headers?.["x-forwarded-proto"] === "https" ||
      process.env.NODE_ENV === "production"
  );
}

export function setAuthCookie(req, res, token) {
  const parts = [
    `${SESSION_COOKIE_NAME}=${encodeURIComponent(token)}`,
    "HttpOnly",
    "Path=/",
    "SameSite=Lax",
    "Max-Age=86400",
  ];
  if (isHttpsRequest(req)) {
    parts.push("Secure");
  }
  res.setHeader("Set-Cookie", parts.join("; "));
}

export function clearAuthCookie(req, res) {
  const parts = [
    `${SESSION_COOKIE_NAME}=`,
    "HttpOnly",
    "Path=/",
    "SameSite=Lax",
    "Max-Age=0",
  ];
  if (isHttpsRequest(req)) {
    parts.push("Secure");
  }
  res.setHeader("Set-Cookie", parts.join("; "));
}

export function sanitizeUser(row) {
  if (!row) return null;
  return {
    id: row.id,
    account_number: row.account_number,
    flat_no: row.flat_no,
    role: row.role,
    username: row.username,
    is_active: Boolean(row.is_active),
    must_change_password: Boolean(row.must_change_password),
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
}

export function sendJson(res, status, data) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  res.end(JSON.stringify(data));
}

export async function readJsonBody(req) {
  if (req.body !== undefined && req.body !== null) {
    if (typeof req.body === "object" && !Buffer.isBuffer(req.body)) {
      return req.body;
    }
    const text = Buffer.isBuffer(req.body) ? req.body.toString("utf8") : String(req.body);
    return text.trim() ? JSON.parse(text) : {};
  }

  const chunks = [];
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  const raw = Buffer.concat(chunks).toString("utf8").trim();
  if (!raw) return {};
  return JSON.parse(raw);
}

export function validateProfilePatchBody(body) {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return { ok: false, status: 400, error: "Invalid JSON payload." };
  }

  const attemptedImmutable = IMMUTABLE_ACCOUNT_FIELDS.filter((field) =>
    Object.prototype.hasOwnProperty.call(body, field)
  );
  if (attemptedImmutable.length > 0) {
    return {
      ok: false,
      status: 403,
      error: `Immutable field(s) cannot be modified: ${attemptedImmutable.join(", ")}.`,
    };
  }

  const nextUsername =
    body.username !== undefined ? String(body.username).trim() : undefined;
  const currentPassword =
    body.current_password !== undefined ? String(body.current_password) : undefined;
  const newPassword =
    body.new_password !== undefined ? String(body.new_password) : undefined;

  if (nextUsername === undefined && newPassword === undefined) {
    return { ok: false, status: 400, error: "Provide username and/or new_password to update." };
  }

  if (nextUsername !== undefined && !/^[a-zA-Z0-9_.-]{3,32}$/.test(nextUsername)) {
    return {
      ok: false,
      status: 400,
      error: "Username must be 3–32 characters (letters, numbers, _, ., -).",
    };
  }

  if (newPassword !== undefined) {
    if (!currentPassword) {
      return { ok: false, status: 400, error: "current_password is required to change password." };
    }
    if (newPassword.length < 8 || newPassword.length > 128) {
      return { ok: false, status: 400, error: "New password must be 8–128 characters." };
    }
  }

  return {
    ok: true,
    username: nextUsername,
    currentPassword,
    newPassword,
  };
}

export async function requireAuth(req, res) {
  try {
    const cookies = parseCookies(req);
    const token = cookies[SESSION_COOKIE_NAME];
    if (!token) {
      sendJson(res, 401, { error: "Authentication required." });
      return null;
    }

    let decoded;
    try {
      decoded = verifySessionToken(token);
    } catch {
      sendJson(res, 401, { error: "Session expired or invalid." });
      return null;
    }

    await ensureSchema();
    const sql = getSql();
    const rows = await sql`
      SELECT id, account_number, flat_no, role, username, is_active, must_change_password, created_at, updated_at
      FROM users
      WHERE id = ${decoded.sub}
      LIMIT 1
    `;
    const user = rows[0];
    if (!user) {
      sendJson(res, 401, { error: "Account no longer exists." });
      return null;
    }
    if (!user.is_active) {
      clearAuthCookie(req, res);
      sendJson(res, 403, { error: "Account is deactivated. Contact building admin." });
      return null;
    }
    return sanitizeUser(user);
  } catch (err) {
    console.error("[requireAuth]", err);
    sendJson(res, 500, { error: "Authentication service error." });
    return null;
  }
}

export async function requireAdmin(req, res) {
  const user = await requireAuth(req, res);
  if (!user) return null;
  if (user.role !== "admin") {
    sendJson(res, 403, { error: "Admin privileges required." });
    return null;
  }
  return user;
}

export function getClientIp(req) {
  const xff = req.headers?.["x-forwarded-for"];
  if (typeof xff === "string" && xff.trim()) {
    return xff.split(",")[0].trim();
  }
  return req.socket?.remoteAddress || "unknown";
}

export async function checkLoginLockout(sql, rateKey) {
  const rows = await sql`
    SELECT attempts, locked_until
    FROM login_rate_limits
    WHERE rate_key = ${rateKey}
    LIMIT 1
  `;
  const row = rows[0];
  if (!row || !row.locked_until) return { locked: false, retryAfterSec: 0 };

  const lockedUntilMs = new Date(row.locked_until).getTime();
  const nowMs = Date.now();
  if (lockedUntilMs > nowMs) {
    return {
      locked: true,
      retryAfterSec: Math.ceil((lockedUntilMs - nowMs) / 1000),
    };
  }
  return { locked: false, retryAfterSec: 0 };
}

export async function recordLoginFailure(sql, rateKey) {
  const rows = await sql`
    INSERT INTO login_rate_limits (rate_key, attempts, locked_until, updated_at)
    VALUES (${rateKey}, 1, NULL, NOW())
    ON CONFLICT (rate_key) DO UPDATE SET
      attempts = CASE
        WHEN login_rate_limits.locked_until IS NOT NULL AND login_rate_limits.locked_until <= NOW() THEN 1
        ELSE login_rate_limits.attempts + 1
      END,
      locked_until = CASE
        WHEN (
          CASE
            WHEN login_rate_limits.locked_until IS NOT NULL AND login_rate_limits.locked_until <= NOW() THEN 1
            ELSE login_rate_limits.attempts + 1
          END
        ) >= ${MAX_LOGIN_ATTEMPTS}
        THEN NOW() + (${LOCKOUT_MINUTES} * INTERVAL '1 minute')
        ELSE NULL
      END,
      updated_at = NOW()
    RETURNING attempts, locked_until
  `;
  const row = rows[0];
  const locked = Boolean(row?.locked_until && new Date(row.locked_until).getTime() > Date.now());
  return {
    attempts: Number(row?.attempts || 1),
    locked,
    remainingAttempts: Math.max(0, MAX_LOGIN_ATTEMPTS - Number(row?.attempts || 1)),
  };
}

export async function clearLoginFailures(sql, rateKey) {
  await sql`DELETE FROM login_rate_limits WHERE rate_key = ${rateKey}`;
}

export function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const bufA = Buffer.from(a, "utf8");
  const bufB = Buffer.from(b, "utf8");
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}
