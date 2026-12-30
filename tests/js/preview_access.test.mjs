import test from "node:test";
import assert from "node:assert/strict";
import { createPreviewAccess } from "../../preview_access.mjs";

test("preview defaults to loopback and rejects foreign host and websocket origin", () => {
  const access = createPreviewAccess("127.0.0.1");
  const req = (host, origin) => ({ headers: { host, origin } });
  assert.equal(access.previewOriginAllowed(req("127.0.0.1:3000")), true);
  assert.equal(access.previewOriginAllowed(req("evil.example:3000")), false);
  assert.equal(access.previewOriginAllowed(req("127.0.0.1:3000", "https://evil.example"), true), false);
  assert.equal(access.previewOriginAllowed(req("127.0.0.1:3000"), true), false);
  assert.equal(access.previewOriginAllowed(req("127.0.0.1:3000", "http://127.0.0.1:3000"), true), true);
});

test("external preview must have a sufficiently long token and every route checks it", () => {
  assert.throws(() => createPreviewAccess("0.0.0.0"));
  const token = "example-".repeat(5);
  const access = createPreviewAccess("0.0.0.0", token);
  assert.equal(access.previewAuthorized({ headers: {} }), false);
  assert.equal(access.previewAuthorized({ headers: { cookie: "xsgent_preview=wrong" } }), false);
  assert.equal(access.previewAuthorized({ headers: { cookie: "xsgent_preview=" + token } }), true);
  assert.equal(access.previewAuthorized({ headers: { authorization: "Bearer " + token } }), true);
  assert.equal(access.previewOriginAllowed({ headers: { host: "preview.example", origin: "https://evil.example" } }, true), false);
});
