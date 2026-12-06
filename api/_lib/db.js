import crypto from "node:crypto";
import { neon } from "@neondatabase/serverless";
import { hashPassword } from "./auth.js";

let cachedSql = null;
let schemaPromise = null;

export function getSql() {
  if (!cachedSql) {
    const dbUrl = process.env.DATABASE_URL;
    if (!dbUrl) {
      throw new Error("DATABASE_URL environment variable is not configured.");
    }
    cachedSql = neon(dbUrl);
  }
  return cachedSql;
}

export function getKioskId() {
  return (process.env.KIOSK_ID || "kiosk-01").trim() || "kiosk-01";
}

export async function ensureSchema() {
  if (!schemaPromise) {
    schemaPromise = runMigrationsAndSeed().catch((err) => {
      schemaPromise = null;
      throw err;
    });
  }
  return schemaPromise;
}

async function runMigrationsAndSeed() {
  const sql = getSql();

  await sql`
    CREATE TABLE IF NOT EXISTS users (
      id TEXT PRIMARY KEY,
      account_number TEXT UNIQUE NOT NULL,
      flat_no TEXT NOT NULL,
      role TEXT NOT NULL CHECK (role IN ('resident', 'admin')),
      username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL,
      is_active BOOLEAN NOT NULL DEFAULT TRUE,
      must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;

  await sql`
    CREATE TABLE IF NOT EXISTS login_rate_limits (
      rate_key TEXT PRIMARY KEY,
      attempts INTEGER NOT NULL DEFAULT 0,
      locked_until TIMESTAMPTZ NULL,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;

  await sql`
    CREATE TABLE IF NOT EXISTS kiosk_state (
      kiosk_id TEXT PRIMARY KEY,
      lwt_status TEXT NOT NULL DEFAULT 'unknown',
      temp_c DOUBLE PRECISION NULL,
      overheat_alert BOOLEAN NOT NULL DEFAULT FALSE,
      keypad_locked BOOLEAN NOT NULL DEFAULT FALSE,
      keypad_lockout_remaining_s INTEGER NOT NULL DEFAULT 0,
      bad_pin_attempts INTEGER NOT NULL DEFAULT 0,
      boxes_json JSONB NOT NULL DEFAULT '{}'::jsonb,
      raw_state JSONB NOT NULL DEFAULT '{}'::jsonb,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;

  await sql`
    CREATE TABLE IF NOT EXISTS bookings (
      booking_id TEXT PRIMARY KEY,
      kiosk_id TEXT NOT NULL,
      box_id INTEGER NOT NULL CHECK (box_id IN (1, 2)),
      user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      account_number TEXT NOT NULL,
      flat_no TEXT NOT NULL,
      perishable BOOLEAN NOT NULL DEFAULT FALSE,
      status TEXT NOT NULL CHECK (status IN ('RESERVED', 'OCCUPIED', 'PICKUP_COMPLETED', 'CANCELLED')),
      internal_passcode TEXT NOT NULL,
      drop_pin TEXT NULL,
      pickup_pin TEXT NULL,
      drop_pin_used BOOLEAN NOT NULL DEFAULT FALSE,
      reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      occupied_at TIMESTAMPTZ NULL,
      completed_at TIMESTAMPTZ NULL
    )
  `;

  // Idempotent column safeguards if upgrading an existing table
  await sql`ALTER TABLE bookings ADD COLUMN IF NOT EXISTS internal_passcode TEXT NOT NULL DEFAULT '0000'`;
  await sql`ALTER TABLE bookings ALTER COLUMN pickup_pin DROP NOT NULL`;

  await sql`
    CREATE TABLE IF NOT EXISTS media_photos (
      id TEXT PRIMARY KEY,
      kiosk_id TEXT NOT NULL,
      box_id INTEGER NOT NULL,
      booking_id TEXT NULL,
      flat_no TEXT NULL,
      kind TEXT NOT NULL,
      url TEXT NOT NULL,
      source TEXT NOT NULL DEFAULT 'cloudinary',
      captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;

  await sql`
    CREATE TABLE IF NOT EXISTS kiosk_events (
      id TEXT PRIMARY KEY,
      kiosk_id TEXT NOT NULL,
      box_id INTEGER NULL,
      flat_no TEXT NULL,
      type TEXT NOT NULL,
      severity TEXT NOT NULL,
      message TEXT NOT NULL,
      extra_json JSONB NOT NULL DEFAULT '{}'::jsonb,
      ts TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;

  await sql`CREATE INDEX IF NOT EXISTS idx_bookings_user_id ON bookings (user_id, reserved_at DESC)`;
  await sql`CREATE INDEX IF NOT EXISTS idx_bookings_box_status ON bookings (kiosk_id, box_id, status)`;
  await sql`CREATE INDEX IF NOT EXISTS idx_media_booking ON media_photos (booking_id, captured_at ASC)`;
  await sql`CREATE INDEX IF NOT EXISTS idx_events_kiosk_ts ON kiosk_events (kiosk_id, ts DESC)`;

  // Seed default kiosk_state row
  const kioskId = getKioskId();
  const defaultBoxes = {
    "1": {
      box_id: 1,
      status: "AVAILABLE",
      servo_angle: 0,
      door_open: false,
      parcel_present: false,
      adc_raw: 58000,
      adc_threshold: 30000,
      tamper_alert: false,
      unlock_session: null,
      flat_no: null,
      perishable: false,
      booking_id: null,
      photo_count: 0,
      pins: { tcrt_gpio: "GP26", reed_gpio: "GP16", servo_gpio: "GP14" },
    },
    "2": {
      box_id: 2,
      status: "AVAILABLE",
      servo_angle: 0,
      door_open: false,
      parcel_present: false,
      adc_raw: 58000,
      adc_threshold: 30000,
      tamper_alert: false,
      unlock_session: null,
      flat_no: null,
      perishable: false,
      booking_id: null,
      photo_count: 0,
      pins: { tcrt_gpio: "GP27", reed_gpio: "GP19", servo_gpio: "GP18" },
    },
  };

  await sql`
    INSERT INTO kiosk_state (kiosk_id, lwt_status, boxes_json)
    VALUES (${kioskId}, 'unknown', ${JSON.stringify(defaultBoxes)}::jsonb)
    ON CONFLICT (kiosk_id) DO NOTHING
  `;

  // Seed initial Admin account if none exists
  const existingAdmins = await sql`SELECT id FROM users WHERE role = 'admin' LIMIT 1`;
  if (existingAdmins.length === 0) {
    const adminUsername = (process.env.ADMIN_USERNAME || "admin").trim().toLowerCase();
    const adminPassword = process.env.ADMIN_PASSWORD;
    if (!adminPassword || adminPassword.length < 8) {
      throw new Error(
        "ADMIN_PASSWORD environment variable (min 8 chars) is required to seed initial admin account."
      );
    }
    const adminAccount = (process.env.ADMIN_ACCOUNT_NUMBER || "ADMIN-001").trim().toUpperCase();
    const adminFlat = (process.env.ADMIN_FLAT_NO || "ADMIN").trim().toUpperCase();
    const passwordHash = hashPassword(adminPassword);

    await sql`
      INSERT INTO users (id, account_number, flat_no, role, username, password_hash, is_active, must_change_password)
      VALUES (${crypto.randomUUID()}, ${adminAccount}, ${adminFlat}, 'admin', ${adminUsername}, ${passwordHash}, TRUE, FALSE)
      ON CONFLICT (account_number) DO NOTHING
    `;
  }
}
