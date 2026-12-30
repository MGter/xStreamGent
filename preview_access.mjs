import crypto from "node:crypto";

export function createPreviewAccess(host, token = "") {
  const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);
  if ((!LOCAL_HOSTS.has(host) || token) && !/^[A-Za-z0-9_-]{32,256}$/.test(token)) {
    throw new Error("Non-loopback preview requires XSGENT_PREVIEW_TOKEN (32+ URL-safe characters).");
  }
  function previewOriginAllowed(req, websocket = false) {
    try {
      const host = new URL("http://" + req.headers.host);
      if (!token && !LOCAL_HOSTS.has(host.hostname)) return false;
      const origin = req.headers.origin;
      if (!origin) return !websocket;
      const parsed = new URL(origin);
      return ["http:", "https:"].includes(parsed.protocol) && parsed.host === host.host;
    } catch {
      return false;
    }
  }
  function previewTokenMatches(value) {
    if (!token) return true;
    if (typeof value !== "string" || value.length !== token.length) return false;
    const a = Buffer.from(value);
    const b = Buffer.from(token);
    return a.length === b.length && crypto.timingSafeEqual(a, b);
  }
  function previewAuthorized(req) {
    if (!token) return true;
    const bearer = req.headers.authorization;
    if (typeof bearer === "string" && bearer.startsWith("Bearer ") && previewTokenMatches(bearer.slice(7))) return true;
    const cookie = String(req.headers.cookie || "").split(";").map(v => v.trim()).find(v => v.startsWith("xsgent_preview="));
    return previewTokenMatches(cookie?.slice("xsgent_preview=".length));
  }
  return { previewOriginAllowed, previewTokenMatches, previewAuthorized };
}
