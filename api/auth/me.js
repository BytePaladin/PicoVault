import { requireAuth, sendJson } from "../_lib/auth.js";

export default async function handler(req, res) {
  if (req.method !== "GET") {
    return sendJson(res, 405, { error: "Method not allowed." });
  }
  const user = await requireAuth(req, res);
  if (!user) return;
  return sendJson(res, 200, { ok: true, user });
}
