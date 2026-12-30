import crypto from "node:crypto";

function parseTrustedOriginHost(raw) {
  if (typeof raw !== "string" || !raw.trim()) return "";
  try {
    const parsed = new URL(raw.trim());
    if (parsed.protocol !== "https:" || parsed.username || parsed.password) return "";
    return parsed.host.toLowerCase();
  } catch {
    return "";
  }
}

export function createPreviewAccess(host, token = "", options = {}) {
  const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);
  const trustedHost = parseTrustedOriginHost(options?.trustedOrigin);
  const managedOrigin = Boolean(trustedHost && !token);
  if (((!LOCAL_HOSTS.has(host) && !managedOrigin) || token) && !/^[A-Za-z0-9_-]{32,256}$/.test(token)) {
    throw new Error("Non-loopback preview requires XSGENT_PREVIEW_TOKEN (32+ URL-safe characters).");
  }
  function previewOriginAllowed(req, websocket = false) {
    try {
      const host = new URL("http://" + req.headers.host);
      const hostAllowed = LOCAL_HOSTS.has(host.hostname) || (Boolean(trustedHost) && host.host.toLowerCase() === trustedHost);
      if (!token && !hostAllowed) return false;
      const origin = req.headers.origin;
      if (!origin) return !websocket;
      const parsed = new URL(origin);
      if (!["http:", "https:"].includes(parsed.protocol)) return false;
      const originHost = parsed.host.toLowerCase();
      return originHost === host.host.toLowerCase()
        || (Boolean(trustedHost) && parsed.protocol === "https:" && originHost === trustedHost);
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
