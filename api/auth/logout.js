import { clearAuthCookie, sendJson } from "../_lib/auth.js";

export default async function handler(req, res) {
  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }
  clearAuthCookie(req, res);
  return sendJson(res, 200, { ok: true });
}
