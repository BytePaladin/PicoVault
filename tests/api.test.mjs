import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

process.env.JWT_SECRET = "test-jwt-secret-key-at-least-32-chars-long";
process.env.EMQX_WEBHOOK_SECRET = "test-webhook-secret-123";

import {
  hashPassword,
  signSessionToken,
  validateProfilePatchBody,
  verifyPassword,
  verifySessionToken,
} from "../api/_lib/auth.js";
import { generateInternalPasscode } from "../api/kiosk/reserve.js";
import { buildRbacSnapshot } from "../api/kiosk/snapshot.js";
import webhookHandler, { normalizeLwtStatus, parseWebhookEnvelopes } from "../api/webhooks/emqx.js";

test("scrypt password hashing and timing-safe verification", () => {
  const hash = hashPassword("ResidentPass123!");
  assert.ok(hash.includes(":"));
  assert.equal(verifyPassword("ResidentPass123!", hash), true);
  assert.equal(verifyPassword("WrongPass", hash), false);
  assert.equal(verifyPassword("ResidentPass123!", "malformed"), false);
});

test("JWT session token signs and verifies user claims", () => {
  const token = signSessionToken({
    id: "u-1",
    role: "resident",
    account_number: "PV-1001",
    flat_no: "4B",
    username: "resident_4b",
  });
  const claims = verifySessionToken(token);
  assert.equal(claims.sub, "u-1");
  assert.equal(claims.role, "resident");
  assert.equal(claims.flat_no, "4B");
});

test("profile PATCH strictly rejects immutable fields (account_number, flat_no, role)", () => {
  for (const field of ["account_number", "flat_no", "role", "is_active", "id"]) {
    const res = validateProfilePatchBody({ username: "newname", [field]: "HACK" });
    assert.equal(res.ok, false);
    assert.equal(res.status, 403);
  }

  const missingCur = validateProfilePatchBody({ new_password: "NewPassword123!" });
  assert.equal(missingCur.ok, false);
  assert.equal(missingCur.status, 400);

  const valid = validateProfilePatchBody({
    username: "alice_4b",
    current_password: "OldPassword123!",
    new_password: "NewPassword123!",
  });
  assert.equal(valid.ok, true);
  assert.equal(valid.username, "alice_4b");
});

test("generateInternalPasscode returns 4 numeric digits", () => {
  for (let i = 0; i < 20; i++) {
    const p = generateInternalPasscode();
    assert.match(p, /^\d{4}$/);
  }
});

test("RBAC snapshot isolates resident bookings/media and enforces Box 2 GP18 label", () => {
  const residentA = { id: "u-a", role: "resident", flat_no: "4B", account_number: "PV-1001" };
  const admin = { id: "u-adm", role: "admin", flat_no: "ADMIN", account_number: "ADMIN-001" };

  const bookings = [
    {
      booking_id: "BK-A",
      kiosk_id: "kiosk-01",
      box_id: 1,
      user_id: "u-a",
      account_number: "PV-1001",
      flat_no: "4B",
      perishable: true,
      status: "RESERVED",
      drop_pin: "111222",
      pickup_pin: "333444",
      drop_pin_used: false,
      reserved_at: "2026-12-06T12:00:00Z",
    },
    {
      booking_id: "BK-B",
      kiosk_id: "kiosk-01",
      box_id: 2,
      user_id: "u-b",
      account_number: "PV-1002",
      flat_no: "5A",
      perishable: false,
      status: "OCCUPIED",
      drop_pin: null,
      pickup_pin: "555666",
      drop_pin_used: true,
      reserved_at: "2026-12-06T12:05:00Z",
    },
  ];

  const events = [
    { id: "e1", kiosk_id: "kiosk-01", box_id: 1, flat_no: "4B", type: "RESERVED", severity: "info", message: "Box 1" },
    { id: "e2", kiosk_id: "kiosk-01", box_id: 2, flat_no: "5A", type: "PARCEL_DROPPED", severity: "success", message: "Box 2" },
    { id: "e3", kiosk_id: "kiosk-01", box_id: null, flat_no: null, type: "BAD_PIN_LOCKOUT", severity: "critical", message: "Lockout" },
  ];

  const media = [
    { id: "m1", box_id: 1, booking_id: "BK-A", flat_no: "4B", kind: "DROP_OFF", url: "https://res.cloudinary.com/a.jpg", source: "cloudinary", captured_at: "2026-12-06T12:01:00Z" },
    { id: "m2", box_id: 2, booking_id: "BK-B", flat_no: "5A", kind: "DROP_OFF", url: "https://res.cloudinary.com/b.jpg", source: "cloudinary", captured_at: "2026-12-06T12:06:00Z" },
    { id: "m3", box_id: 2, booking_id: null, flat_no: null, kind: "TAMPER", url: "https://res.cloudinary.com/tamper.jpg", source: "cloudinary", captured_at: "2026-12-06T12:07:00Z" },
  ];

  const resSnap = buildRbacSnapshot({ user: residentA, kioskState: null, bookings, events, media });
  assert.equal(resSnap.kiosk.boxes["2"].pins.servo_gpio, "GP18");
  assert.equal(resSnap.bookings.length, 1);
  assert.equal(resSnap.bookings[0].booking_id, "BK-A");
  assert.equal(resSnap.bookings[0].pickup_pin, "333444");
  assert.equal(resSnap.intruder_media.length, 0);
  assert.deepEqual(
    resSnap.events.map((e) => e.id),
    ["e1", "e3"]
  );

  const admSnap = buildRbacSnapshot({ user: admin, kioskState: null, bookings, events, media });
  assert.equal(admSnap.bookings.length, 2);
  assert.equal(admSnap.bookings[0].pickup_pin, null); // Admin doesn't see resident PINs
  assert.equal(admSnap.intruder_media.length, 1);
  assert.equal(admSnap.intruder_media[0].kind, "TAMPER");
  assert.equal(admSnap.events.length, 3);
});

test("webhook handles plain-text status payloads and JSON envelopes", () => {
  assert.equal(normalizeLwtStatus("online"), "online");
  assert.equal(normalizeLwtStatus(" offline \n"), "offline");
  assert.equal(normalizeLwtStatus('"online"'), "online");

  const envs = parseWebhookEnvelopes({
    topic: "smartlocker/kiosk-01/status",
    payload: "online",
  });
  assert.equal(envs.length, 1);
  assert.equal(envs[0].topic, "smartlocker/kiosk-01/status");
  assert.equal(envs[0].payload, "online");

  const stateEnvs = parseWebhookEnvelopes({
    topic: "smartlocker/kiosk-01/state",
    payload: '{"telemetry":{"temp_c":24.5}}',
  });
  assert.equal(stateEnvs[0].payload.telemetry.temp_c, 24.5);
});

test("webhook rejects missing or invalid X-PicoVault-Webhook-Secret with 401", async () => {
  let statusCode = 0;
  let bodyStr = "";
  const mockReq = { method: "POST", headers: { "x-picovault-webhook-secret": "wrong" } };
  const mockRes = {
    statusCode: 200,
    setHeader() {},
    end(chunk) {
      statusCode = this.statusCode;
      bodyStr = chunk;
    },
  };
  await webhookHandler(mockReq, mockRes);
  assert.equal(statusCode, 401);
  assert.match(bodyStr, /Unauthorized/);
});

test("api/ contains <= 11 non-underscore serverless function files (Vercel Hobby limit)", () => {
  const apiRoot = path.resolve("api");
  const endpoints = [];
  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name.startsWith("_")) continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile() && entry.name.endsWith(".js")) endpoints.push(full);
    }
  }
  walk(apiRoot);
  assert.ok(endpoints.length <= 11, `Expected <= 11 API functions, found ${endpoints.length}: ${endpoints.join(", ")}`);
  assert.equal(endpoints.length, 11);
});
