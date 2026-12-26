"""手机窄屏抽屉滑动：纯逻辑、手势绑定与入口接线。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[1] / "src/xsgent/web/static/js"


def test_mobile_swipe_helper() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js")
    script = r"""
import assert from 'node:assert/strict';
const { swipeAction, shouldIgnoreSwipeTarget, bindMobileSwipe } = await import('./mobile_swipe.js');
const base = { width: 390, leftOpen: false, rightOpen: false, side: '' };
assert.equal(swipeAction({ x: 8, y: 100 }, { x: 120, y: 108 }, base), 'left-open');
assert.equal(swipeAction({ x: 382, y: 100 }, { x: 260, y: 95 }, base), 'right-open');
assert.equal(swipeAction({ x: 100, y: 100 }, { x: 260, y: 105 }, base), '');
assert.equal(swipeAction({ x: 8, y: 100 }, { x: 40, y: 105 }, base), '');
assert.equal(swipeAction({ x: 8, y: 100 }, { x: 120, y: 300 }, base), '');
assert.equal(swipeAction({ x: 120, y: 100 }, { x: 20, y: 105 },
  { width: 390, leftOpen: true, rightOpen: false, side: 'left' }), 'left-close');
assert.equal(swipeAction({ x: 260, y: 100 }, { x: 380, y: 105 },
  { width: 390, leftOpen: false, rightOpen: true, side: 'right' }), 'right-close');
assert.equal(swipeAction({ x: 120, y: 100 }, { x: 20, y: 105 },
  { width: 390, leftOpen: false, rightOpen: false, side: 'left' }), '');
assert.equal(swipeAction({ x: 382, y: 100 }, { x: 260, y: 95 },
  { width: 390, leftOpen: true, rightOpen: false, side: '' }), 'right-open');
assert.equal(swipeAction({ x: 8, y: 100 }, { x: 120, y: 108 },
  { width: 390, leftOpen: false, rightOpen: true, side: '' }), 'left-open');
assert.equal(shouldIgnoreSwipeTarget(null), true);
assert.equal(shouldIgnoreSwipeTarget({ closest: () => ({}) }), true);
assert.equal(shouldIgnoreSwipeTarget({ closest: () => null }), false);

const listeners = {};
const doc = {
  addEventListener: (name, fn) => { (listeners[name] ??= []).push(fn); },
  removeEventListener: (name, fn) => {
    listeners[name] = (listeners[name] ?? []).filter((f) => f !== fn);
  },
};
const win = { innerWidth: 390, performance: { now: () => 1000 } };
const leftTarget = { closest: () => null };
const rightTarget = { closest: () => null };
const left = { contains: (target) => target === leftTarget };
const right = { contains: (target) => target === rightTarget };
const body = { closest: () => null };
let state = { leftOpen: false, rightOpen: false };
const actions = [];
const unbind = bindMobileSwipe({
  narrow: { matches: true },
  leftSidebar: left, rightSidebar: right,
  getState: () => state, onAction: (action) => { actions.push(action); state = {
    leftOpen: action === 'left-open' || (state.leftOpen && action !== 'left-close'),
    rightOpen: action === 'right-open' || (state.rightOpen && action !== 'right-close'),
  }; },
  doc, win,
});
const fire = (name, event) => (listeners[name] ?? []).forEach((fn) => fn(event));
fire('touchstart', { touches: [{ clientX: 8, clientY: 100 }], target: body });
fire('touchend', { changedTouches: [{ clientX: 120, clientY: 105 }], target: body });
assert.deepEqual(actions, ['left-open']);
fire('touchstart', { touches: [{ clientX: 200, clientY: 100 }], target: leftTarget });
fire('touchend', { changedTouches: [{ clientX: 80, clientY: 105 }] });
assert.deepEqual(actions, ['left-open', 'left-close']);
fire('touchstart', { touches: [{ clientX: 382, clientY: 100 }], target: body });
fire('touchend', { changedTouches: [{ clientX: 260, clientY: 95 }] });
assert.deepEqual(actions, ['left-open', 'left-close', 'right-open']);
let prevented = 0, stopped = 0;
fire('click', { preventDefault: () => prevented++, stopPropagation: () => stopped++ });
assert.equal(prevented, 1); assert.equal(stopped, 1);
win.performance.now = () => 2000;
fire('click', { preventDefault: () => prevented++, stopPropagation: () => stopped++ });
assert.equal(prevented, 1);
const terminalTarget = { closest: (sel) => sel.includes('.xterm') ? {} : null };
fire('touchstart', { touches: [{ clientX: 382, clientY: 100 }], target: terminalTarget });
fire('touchend', { changedTouches: [{ clientX: 260, clientY: 95 }] });
assert.equal(actions.length, 3);
unbind();
assert.equal((listeners.touchstart ?? []).length, 0);
"""
    subprocess.run(
        [node, "--input-type=module"],
        input=script,
        text=True,
        cwd=JS,
        check=True,
    )


def test_app_wires_bind_mobile_swipe() -> None:
    src = (JS / "app.js").read_text(encoding="utf-8")
    for snippet in (
        'import { bindMobileSwipe } from "./mobile_swipe.js"',
        "bindMobileSwipe({",
        'action === "left-open"',
        'action === "right-close"',
    ):
        assert snippet in src, f"app.js 缺少 {snippet}"
