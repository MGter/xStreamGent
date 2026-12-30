import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const categoriesUrl = "data:text/javascript;base64," + Buffer.from(fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/redaction_categories.js", import.meta.url)),
  "utf8"
)).toString("base64");
const stateSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/redact_preview_state.js", import.meta.url)),
  "utf8"
).replace("./redaction_categories.js", categoriesUrl);
const previewSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/redact_preview.js", import.meta.url)),
  "utf8"
);
const {
  createPreviewState,
  reducePreviewState,
  formatCardBadge,
  activeHighlightCardId,
} = await import("data:text/javascript;base64," + Buffer.from(stateSrc).toString("base64"));

test("R17: side-by-side preview collapses long unchanged runs and toggles expand/collapse", () => {
  const longLiteral = "line1 unchanged content\n".repeat(8);
  const orig = `${longLiteral}title=OrchidDemo`;
  const state = createPreviewState({
    originalText: orig,
    redactedText: `${longLiteral}title={{Project_abcdefghijkl}}`,
    segments: [
      {
        kind: "literal",
        text: longLiteral,
        orig_start: 0,
        orig_end: longLiteral.length,
        red_start: 0,
        red_end: longLiteral.length,
        card_id: null,
      },
      {
        kind: "literal",
        text: "title=",
        orig_start: longLiteral.length,
        orig_end: longLiteral.length + 6,
        red_start: longLiteral.length,
        red_end: longLiteral.length + 6,
        card_id: null,
      },
      {
        kind: "alias",
        text: "{{Project_abcdefghijkl}}",
        category: "project",
        source: "project_title",
        orig_start: longLiteral.length + 6,
        orig_end: orig.length,
        red_start: longLiteral.length + 6,
        red_end: longLiteral.length + 30,
        card_id: "alias:{{Project_abcdefghijkl}}",
      },
    ],
    cards: [
      {
        id: "alias:{{Project_abcdefghijkl}}",
        kind: "alias",
        alias: "{{Project_abcdefghijkl}}",
        category: "project",
        source: "project_title",
        count: 1,
        masked_hint: "O••••••••",
      },
    ],
    projectCount: 1,
    collapseLiteralMinChars: 64,
  });

  assert.equal(state.blocks[0].type, "collapsed");
  assert.equal(state.expandedGroupIds.length, 0);

  const expanded = reducePreviewState(state, { type: "TOGGLE_GROUP", groupId: state.blocks[0].id });
  assert.deepEqual(expanded.expandedGroupIds, [state.blocks[0].id]);

  const collapsedAgain = reducePreviewState(expanded, {
    type: "TOGGLE_GROUP",
    groupId: state.blocks[0].id,
  });
  assert.deepEqual(collapsedAgain.expandedGroupIds, []);
});

test("R18: bidirectional highlight syncs selection and hover between spans and cards", () => {
  const init = createPreviewState({
    originalText: "hello OrchidDemo",
    redactedText: "hello {{Project_abcdefghijkl}}",
    segments: [],
    cards: [{ id: "alias:{{Project_abcdefghijkl}}", kind: "alias", category: "project", count: 1 }],
  });

  const hovered = reducePreviewState(init, {
    type: "HOVER_CARD",
    cardId: "alias:{{Project_abcdefghijkl}}",
  });
  assert.equal(activeHighlightCardId(hovered), "alias:{{Project_abcdefghijkl}}");

  const selected = reducePreviewState(hovered, {
    type: "SELECT_CARD",
    cardId: "alias:{{Project_abcdefghijkl}}",
  });
  assert.equal(activeHighlightCardId(selected), "alias:{{Project_abcdefghijkl}}");

  // Re-clicking selected card toggles it off
  const deselected = reducePreviewState(selected, {
    type: "SELECT_CARD",
    cardId: "alias:{{Project_abcdefghijkl}}",
  });
  assert.equal(deselected.selectedCardId, null);
});

test("R19: formatCardBadge marks Project titles and irreversible L1 secrets distinctly", () => {
  assert.deepEqual(formatCardBadge({ kind: "alias", category: "project" }), {
    label: "Project",
    tone: "project",
    irreversible: false,
  });
  assert.deepEqual(formatCardBadge({ kind: "alias", category: "custom_term" }), {
    label: "你的词",
    tone: "term",
    irreversible: false,
  });
  assert.deepEqual(formatCardBadge({ kind: "irreversible", category: "api_key_sk" }), {
    label: "API Key（不可逆）",
    tone: "secret",
    irreversible: true,
  });
});

test("R20: preview renderer strictly uses textContent and never innerHTML for XSS safety", () => {
  const codeOnly = previewSrc.replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, "");
  assert.equal(/\binnerHTML\b/.test(codeOnly), false);
  assert.equal(/\bouterHTML\b/.test(codeOnly), false);
  assert.equal(/\binsertAdjacentHTML\b/.test(codeOnly), false);
  assert.equal(/\btextContent\b/.test(codeOnly), true);

  // Raw XSS payload stays verbatim literal in state without being interpreted
  const xss = '<img src=x onerror="alert(1)">';
  const st = createPreviewState({
    originalText: xss,
    redactedText: xss,
    segments: [{ kind: "literal", text: xss, orig_start: 0, orig_end: xss.length }],
  });
  assert.equal(st.blocks[0].origText, xss);
});

test("Unicode code point offsets preserve alignment and irreversible data never enters the rendered state", () => {
  const secret = "synthetic-secret";
  const suffix = " 后续文本";
  const st = createPreviewState({
    originalText: "😀 " + secret + suffix,
    redactedText: "😀 <REDACTED:secret>" + suffix,
    segments: [
      { kind: "literal", orig_start: 0, orig_end: 2, text: "😀 " },
      { kind: "irreversible", orig_start: 2, orig_end: 2 + secret.length, text: "<REDACTED:secret>" },
      { kind: "literal", orig_start: 2 + secret.length, orig_end: 2 + secret.length + suffix.length, text: suffix },
    ],
    cards: [{ kind: "irreversible", category: "secret", id: "secret:secret", count: 1, masked_hint: secret, raw: secret }],
  });
  assert.equal(st.blocks[0].origText, "😀 ");
  assert.equal(st.blocks[1].origText, "[不可逆内容已隐藏]");
  assert.equal(st.blocks[2].origText, suffix);
  assert.equal(JSON.stringify(st).includes(secret), false);
  assert.throws(() => createPreviewState({
    originalText: "😀 " + secret,
    redactedText: "<REDACTED:secret>",
    segments: [{ kind: "irreversible", orig_start: 1, orig_end: 2, text: "<REDACTED:secret>" }],
  }));
});

test("canonical badges label engine categories, normalize old names, and hide arbitrary keys", () => {
  const expected = {
    aws_key: "AWS Key（不可逆）", url_secret_query: "URL 查询凭据（不可逆）",
    private_ip: "私网 IPv4 / CIDR", public_ip: "公网 IPv4 / CIDR",
    username: "用户名", path: "路径", home: "主目录", internal_host: "内部主机名",
    custom_keyword: "你的词", custom_pattern: "自定义规则", custom_regex_9: "自定义规则",
  };
  for (const [category, label] of Object.entries(expected)) {
    const kind = category === "aws_key" || category === "url_secret_query" ? "irreversible" : "alias";
    assert.equal(formatCardBadge({ kind, category }).label, label);
  }
  assert.equal(formatCardBadge({ kind: "irreversible", category: "custom_regex_9" }).label, "自定义规则（不可逆）");
  assert.equal(formatCardBadge({ kind: "alias", category: "unknown secret string" }).label, "内置规则");
  const st = createPreviewState({
    cards: [{ kind: "alias", category: "unknown secret string", id: "fake", count: 1 }],
    counts: { private_ip: 1, custom_regex_8: 1, "unknown secret string": 99 },
  });
  assert.equal(st.cards[0].category, "");
  assert.deepEqual(st.counts, { private_ip: 1, custom_pattern: 1 });
  assert.equal(JSON.stringify(st).includes("unknown secret string"), false);
});

test("malformed secret category cannot turn into an alias and arbitrary card IDs are not preserved", () => {
  const secret = "synthetic-secret";
  assert.throws(() => createPreviewState({
    originalText: secret,
    redactedText: "{{TERM_abcdefghijkl}}",
    segments: [{ kind: "alias", category: "aws_key", text: "{{TERM_abcdefghijkl}}", orig_start: 0, orig_end: secret.length }],
  }));
  const state = createPreviewState({
    originalText: secret,
    redactedText: "<REDACTED:secret>",
    segments: [{ kind: "irreversible", category: "unknown secret label", source: "unknown", card_id: "secret:unknown secret label", text: "<REDACTED:secret>", orig_start: 0, orig_end: secret.length }],
    cards: [{ kind: "irreversible", category: "unknown secret label", id: "secret:unknown secret label", count: 1 }],
  });
  assert.equal(state.cards[0].id, "secret:other");
  assert.equal(state.blocks[0].cardId, "secret:other");
  assert.equal(state.blocks[0].origText, "[不可逆内容已隐藏]");
  assert.equal(JSON.stringify(state).includes(secret), false);
  assert.equal(JSON.stringify(state).includes("unknown secret label"), false);
});
