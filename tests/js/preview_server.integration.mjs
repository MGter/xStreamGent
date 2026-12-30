import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { WebSocket } from "ws";

test("actual preview HTTP and WebSocket entrypoints enforce the same access gate", { timeout: 15000 }, async () => {
  const token = "example-token-".repeat(3);
  const env = {
    PATH: process.env.PATH,
    HOME: process.env.HOME,
    HOST: "127.0.0.1",
    PORT: "0",
    XSGENT_PREVIEW_TOKEN: token,
  };
  const child = spawn(process.execPath, ["server.mjs"], { env, stdio: ["ignore", "pipe", "pipe"] });
  const exited = once(child, "exit");
  let ws;
  try {
    const [chunk] = await Promise.race([
      once(child.stdout, "data"),
      exited.then(([code]) => { throw new Error("preview exited: " + code); }),
    ]);
    const base = String(chunk).match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    assert.ok(base, "preview server publishes its bound port");
    assert.equal((await fetch(base + "/api/file?path=README.md")).status, 401);
    assert.equal((await fetch(base + "/health", { headers: { Authorization: "Bearer " + token } })).status, 200);
    assert.equal((await fetch(base + "/health", {
      headers: { Authorization: "Bearer " + token, Origin: "https://foreign.example" },
    })).status, 403);
    const login = await fetch(base + "/?token=" + token, { redirect: "manual" });
    assert.equal(login.status, 303);
    const cookie = login.headers.get("set-cookie").split(";")[0];
    assert.equal((await fetch(base + "/health", { headers: { Cookie: cookie } })).status, 200);
    ws = new WebSocket(base.replace(/^http/, "ws") + "/ws/terminal", {
      origin: "https://foreign.example", headers: { Cookie: cookie },
    });
    const status = await new Promise((resolve, reject) => {
      ws.once("unexpected-response", (_, res) => { res.resume(); resolve(res.statusCode); });
      ws.once("open", () => reject(new Error("cross-site terminal opened")));
      ws.on("error", () => {});
    });
    assert.equal(status, 403);
  } finally {
    ws?.terminate();
    child.kill();
    await exited;
  }
});
