import test from "node:test";
import assert from "node:assert/strict";
import { dockedLayout, MIN_CHAT_WIDTH } from "../../src/xsgent/web/static/js/ui_layout_state.js";

test("wide workspace retains preferred widths", () => {
  assert.deepEqual(dockedLayout(1440, { leftOpen: true, rightOpen: true, leftWidth: 380, rightWidth: 380 }), {
    leftOpen: true, rightOpen: true, leftWidth: 380, rightWidth: 380,
  });
});
test("compact workspace preserves minimum chat width and preferred side", () => {
  const pref = { leftOpen: true, rightOpen: true, leftWidth: 380, rightWidth: 380 };
  for (const width of [901, 1024, 1100, 1440]) {
    for (const prefer of ["left", "right"]) {
      const layout = dockedLayout(width, { ...pref, prefer });
      assert.ok(width - layout.leftWidth - layout.rightWidth >= MIN_CHAT_WIDTH);
      if (width === 901) assert.equal(layout[prefer + "Open"], true);
      if (width >= 1024) assert.ok(layout.leftOpen && layout.rightOpen);
    }
  }
  assert.equal(pref.leftWidth, 380);
  assert.equal(pref.rightWidth, 380);
});
test("invalid preferences and one dock do not overflow viewport", () => {
  assert.equal(dockedLayout(901, { leftOpen: false, rightOpen: true, rightWidth: 5000 }).rightWidth, 413);
  assert.deepEqual(dockedLayout(1440, { leftOpen: true, rightOpen: false, leftWidth: NaN }), {
    leftOpen: true, rightOpen: false, leftWidth: 300, rightWidth: 0,
  });
  assert.deepEqual(dockedLayout(1440, { leftOpen: true, rightOpen: true, leftWidth: NaN, rightWidth: NaN }), {
    leftOpen: true, rightOpen: true, leftWidth: 300, rightWidth: 300,
  });
});
