import test from "node:test";
import assert from "node:assert/strict";
import { DEFAULT_SIDE_WIDTH, dockedLayout, MIN_CHAT_WIDTH } from "../../src/xsgent/web/static/js/ui_layout_state.js";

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
      if (width < 1048) {
        assert.equal(layout[prefer + "Open"], true);
        assert.equal(layout[prefer === "left" ? "rightOpen" : "leftOpen"], false);
      } else {
        assert.ok(layout.leftOpen && layout.rightOpen);
        assert.equal(layout.leftWidth, layout.rightWidth);
      }
    }
  }
  assert.equal(pref.leftWidth, 380);
  assert.equal(pref.rightWidth, 380);
});
test("invalid preferences and one dock do not overflow viewport", () => {
  assert.equal(dockedLayout(901, { leftOpen: false, rightOpen: true, rightWidth: 5000 }).rightWidth, 413);
  assert.deepEqual(dockedLayout(1440, { leftOpen: true, rightOpen: false, leftWidth: NaN }), {
    leftOpen: true, rightOpen: false, leftWidth: DEFAULT_SIDE_WIDTH, rightWidth: 0,
  });
  assert.deepEqual(dockedLayout(1440, { leftOpen: true, rightOpen: true, leftWidth: NaN, rightWidth: NaN }), {
    leftOpen: true, rightOpen: true, leftWidth: DEFAULT_SIDE_WIDTH, rightWidth: DEFAULT_SIDE_WIDTH,
  });
});

test("equal defaults remain equal at every feasible desktop width", () => {
  for (let width = 901; width <= 1600; width++) {
    for (const prefer of ["left", "right"]) {
      const layout = dockedLayout(width, {
        leftOpen: true, rightOpen: true,
        leftWidth: DEFAULT_SIDE_WIDTH, rightWidth: DEFAULT_SIDE_WIDTH, prefer,
      });
      assert.ok(width - layout.leftWidth - layout.rightWidth >= MIN_CHAT_WIDTH);
      if (width >= 1048) {
        assert.ok(layout.leftOpen && layout.rightOpen);
        assert.equal(layout.leftWidth, Math.min(DEFAULT_SIDE_WIDTH, Math.floor((width - MIN_CHAT_WIDTH - 8) / 2)));
        assert.equal(layout.leftWidth, layout.rightWidth);
      } else {
        assert.equal(layout[prefer + "Open"], true);
        assert.ok(!(layout.leftOpen && layout.rightOpen));
      }
    }
  }
});

test("deliberate unequal preferences remain independent", () => {
  assert.deepEqual(dockedLayout(1440, {
    leftOpen: true, rightOpen: true, leftWidth: 360, rightWidth: 340,
  }), { leftOpen: true, rightOpen: true, leftWidth: 360, rightWidth: 340 });
  const compact = dockedLayout(1024, {
    leftOpen: true, rightOpen: true, leftWidth: 360, rightWidth: 340,
  });
  assert.ok(compact.leftOpen && compact.rightOpen);
  assert.ok(1024 - compact.leftWidth - compact.rightWidth >= MIN_CHAT_WIDTH);
});
