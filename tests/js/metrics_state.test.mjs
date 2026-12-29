import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";

const src = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/metrics_state.js", import.meta.url)),
  "utf8",
);
const { formatCachePrefixLabel, formatRequestCountLabel } = await import(
  `data:text/javascript;base64,${Buffer.from(src).toString("base64")}`
);

test("formatCachePrefixLabel distinguishes main evidence, missing data, and prefix breaks", () => {
  const zeroHit = { breakCount: 0, mainCachedTokens: 0, mainPromptTokens: 100,
    mainObservedPromptTokens: 100 };
  assert.deepEqual(formatCachePrefixLabel(zeroHit, { mainRequestCount: 1 }),
    { text: "首轮待复用", warning: false });
  assert.deepEqual(formatCachePrefixLabel(zeroHit, { mainRequestCount: 2 }),
    { text: "主链尚未命中", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ ...zeroHit, mainCachedTokens: 12 }, { mainRequestCount: 1 }),
    { text: "已观测到主链命中", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ ...zeroHit, cachedTokens: 50, mainObservedPromptTokens: 0 }, { mainRequestCount: 2 }),
    { text: "主链缓存未上报", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ ...zeroHit, mainObservedPromptTokens: 20 }, { mainRequestCount: 2 }),
    { text: "主链缓存观测不完整", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ breakCount: 0, cachedTokens: 50 }, { requestCount: 2 }),
    { text: "主链缓存状态未知", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ breakCount: 0, cachedTokens: 50 }, { mainRequestCount: 0 }),
    { text: "暂无主链采样", warning: false });
  assert.deepEqual(formatCachePrefixLabel({ ...zeroHit, breakCount: 2 }, { mainRequestCount: 3 }),
    { text: "前缀变动 2 次", warning: true });
});

test("formatRequestCountLabel splits main and aux counts when aux requests exist", () => {
  assert.equal(
    formatRequestCountLabel({ mainRequestCount: 1, auxRequestCount: 2, requestCount: 3 }, 0),
    "1 次主请求 · 2 次辅助",
  );
  assert.equal(
    formatRequestCountLabel({ mainRequestCount: 2, auxRequestCount: 1, requestCount: 3 }, 1),
    "2 次主请求 · 1 次辅助 · 压缩 1 次",
  );
  assert.equal(
    formatRequestCountLabel({ mainRequestCount: 4, auxRequestCount: 0, requestCount: 4 }, 0),
    "4 次请求",
  );
  assert.equal(formatRequestCountLabel({ mainRequestCount: 2, auxRequestCount: 1, requestCount: 5 }),
    "5 次请求 · 已采样 2 主 / 1 辅");
});
