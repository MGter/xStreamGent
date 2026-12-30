import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const stateSrc = fs.readFileSync(
  fileURLToPath(new URL("../../src/xsgent/web/static/js/redact_preview_state.js", import.meta.url)),
  "utf8"
);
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
    label: "凭据（不可逆）",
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
