import crypto from "node:crypto";
import mqtt from "mqtt";
import { getKioskId } from "./db.js";

export async function sendKioskCommand(action, payload = {}, timeoutMs = 9000) {
  const host = (process.env.EMQX_HOST || "").trim();
  const port = Number(process.env.EMQX_PORT || 8883);
  const username = (process.env.EMQX_USERNAME || "").trim();
  const password = process.env.EMQX_PASSWORD || "";
  const kioskId = getKioskId();

  if (!host) {
    throw new Error("EMQX_HOST is not configured on the server.");
  }

  const clientId = `pv-api-${crypto.randomUUID().slice(0, 8)}`;
  const cmdId = `cmd-${crypto.randomUUID().slice(0, 10)}`;
  const prefix = `smartlocker/${kioskId}`;
  const respTopic = `${prefix}/resp/${clientId}`;
  const cmdTopic = `${prefix}/cmd`;

  return new Promise((resolve, reject) => {
    let settled = false;
    const client = mqtt.connect(`mqtts://${host}:${port}`, {
      clientId,
      username: username || undefined,
      password: password || undefined,
      clean: true,
      connectTimeout: 7000,
      reconnectPeriod: 0,
      rejectUnauthorized: true,
    });

    const cleanup = () => {
      try {
        client.end(true);
      } catch {
        // ignore
      }
    };

    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(`Pico W timed out responding to ${action} (device may be offline).`));
    }, timeoutMs);

    client.on("error", (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      cleanup();
      reject(new Error(`EMQX connection error: ${err?.message || "unknown"}`));
    });

    client.on("connect", () => {
      client.subscribe(respTopic, { qos: 1 }, (subErr) => {
        if (subErr) {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          cleanup();
          reject(new Error(`EMQX subscribe error: ${subErr.message}`));
          return;
        }

        const msg = JSON.stringify({
          cmd_id: cmdId,
          client_id: clientId,
          action,
          ...payload,
        });
        client.publish(cmdTopic, msg, { qos: 1 }, (pubErr) => {
          if (pubErr && !settled) {
            settled = true;
            clearTimeout(timer);
            cleanup();
            reject(new Error(`EMQX publish error: ${pubErr.message}`));
          }
        });
      });
    });

    client.on("message", (topic, buf) => {
      if (topic !== respTopic || settled) return;
      try {
        const data = JSON.parse(buf.toString("utf8"));
        if (data.cmd_id !== cmdId) return;
        settled = true;
        clearTimeout(timer);
        cleanup();
        resolve(data);
      } catch {
        // ignore malformed payload
      }
    });
  });
}
