import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const dialogsPath = path.join(root, "src/xsgent/web/static/js/dialogs.js");
const providersPyPath = path.join(root, "src/xsgent/app/providers.py");

test("DEFAULT_PROVIDER_PRESETS in dialogs.js matches backend PROVIDER_PRESETS", () => {
  const dialogsSrc = fs.readFileSync(dialogsPath, "utf8");
  const providersSrc = fs.readFileSync(providersPyPath, "utf8");

  const expected = [
    ["google-ai-studio", "https://generativelanguage.googleapis.com/v1beta"],
    ["deepseek", "https://api.deepseek.com"],
    ["kimi", "https://api.moonshot.cn/v1"],
    ["glm", "https://open.bigmodel.cn/api/paas/v4"],
    ["opencode-go", "https://opencode.ai/inference/go/openai/v1"],
    ["command-code", "https://api.commandcode.ai/provider/v1"],
    ["openrouter", "https://openrouter.ai/api/v1"],
  ];

  for (const [id, url] of expected) {
    assert.ok(dialogsSrc.includes(`id: "${id}"`), `dialogs.js missing preset id=${id}`);
    assert.ok(dialogsSrc.includes(url), `dialogs.js missing preset url=${url}`);
    assert.ok(providersSrc.includes(`"id": "${id}"`), `providers.py missing preset id=${id}`);
    assert.ok(providersSrc.includes(url), `providers.py missing preset url=${url}`);
  }
  assert.ok(!dialogsSrc.includes('proxyMode: "direct"'), "presets should default to inherit proxy");
});

test("providerEditor card carries pre-save proxy and footer controls", () => {
  const dialogsSrc = fs.readFileSync(dialogsPath, "utf8");
  assert.ok(dialogsSrc.includes("globalProxy: data.proxy"), "formPayload must forward globalProxy");
  assert.ok(dialogsSrc.includes("div.provider-form-footer"), "expanded card must render footer");
  assert.ok(dialogsSrc.includes("provider-preset-select"), "expanded card must render preset dropdown");
});
