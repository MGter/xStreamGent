# ruff: noqa: E501
"""手机端触摸感知与全画布左右滑手势单测（直接跑 Node，无需浏览器）。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SWIPE_JS = (
    Path(__file__).resolve().parents[1] / "src/xsgent/web/static/js/mobile_swipe.js"
)


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")
def test_mobile_swipe_gesture_rules() -> None:
    script = f"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
const src = fs.readFileSync({str(_SWIPE_JS)!r}, 'utf8');
const {{
  swipeAction,
  shouldIgnoreSwipeTarget,
  canScrollHorizontally,
  detectMobileTouch,
  syncDeviceDataset,
  bindMobileSwipe,
}} = await import('data:text/javascript;base64,' + Buffer.from(src).toString('base64'));

const base = {{ width: 390, leftOpen: false, rightOpen: false, side: '' }};

// 1) 全画布左右滑（不再强制 24px 边缘，避开 Android / Edge 侧边返回区）
assert.equal(swipeAction({{ x: 120, y: 200 }}, {{ x: 180, y: 208 }}, base), 'left-open');
assert.equal(swipeAction({{ x: 260, y: 200 }}, {{ x: 195, y: 206 }}, base), 'right-open');
// 边缘起滑（若浏览器未拦截）依然可用
assert.equal(swipeAction({{ x: 10, y: 200 }}, {{ x: 75, y: 205 }}, base), 'left-open');
assert.equal(swipeAction({{ x: 380, y: 200 }}, {{ x: 310, y: 208 }}, base), 'right-open');

// 2) 快速轻拂（durationMs <= 260 且距离 >= 28）也能灵敏触发，慢速短距离不误触
assert.equal(swipeAction({{ x: 150, y: 200 }}, {{ x: 182, y: 204 }}, {{ ...base, durationMs: 140 }}), 'left-open');
assert.equal(swipeAction({{ x: 150, y: 200 }}, {{ x: 182, y: 204 }}, {{ ...base, durationMs: 500 }}), '');
assert.equal(swipeAction({{ x: 150, y: 200 }}, {{ x: 170, y: 202 }}, {{ ...base, durationMs: 100 }}), '');

// 3) 纵向滚动优先，自然斜向拇指弧线允许 1.25 倍比例
assert.equal(swipeAction({{ x: 120, y: 200 }}, {{ x: 170, y: 250 }}, base), '');
assert.equal(swipeAction({{ x: 120, y: 200 }}, {{ x: 175, y: 235 }}, base), 'left-open');

// 4) 已打开抽屉时，抽屉内或遮罩层任意位置反向滑动均可收起，不会误开另一侧
assert.equal(swipeAction({{ x: 220, y: 200 }}, {{ x: 150, y: 205 }}, {{ ...base, leftOpen: true, side: 'left' }}), 'left-close');
assert.equal(swipeAction({{ x: 340, y: 200 }}, {{ x: 260, y: 205 }}, {{ ...base, leftOpen: true, side: '' }}), 'left-close');
assert.equal(swipeAction({{ x: 120, y: 200 }}, {{ x: 200, y: 205 }}, {{ ...base, leftOpen: true, side: '' }}), '');
assert.equal(swipeAction({{ x: 220, y: 200 }}, {{ x: 290, y: 205 }}, {{ ...base, rightOpen: true, side: 'right' }}), 'right-close');
assert.equal(swipeAction({{ x: 60, y: 200 }}, {{ x: 140, y: 205 }}, {{ ...base, rightOpen: true, side: '' }}), 'right-close');
assert.equal(swipeAction({{ x: 260, y: 200 }}, {{ x: 180, y: 205 }}, {{ ...base, rightOpen: true, side: '' }}), '');

// 5) 忽略目标：输入框、终端、弹窗、标签栏不抢手势
const makeTarget = (matched) => ({{ closest: (sel) => (matched && sel.includes(matched) ? {{}} : null) }});
assert.equal(shouldIgnoreSwipeTarget(makeTarget('input')), true);
assert.equal(shouldIgnoreSwipeTarget(makeTarget('.xterm')), true);
assert.equal(shouldIgnoreSwipeTarget(makeTarget('dialog')), true);
assert.equal(shouldIgnoreSwipeTarget(makeTarget('.pane-tab-strip')), true);
assert.equal(shouldIgnoreSwipeTarget(makeTarget('.st-scroll')), false);
assert.equal(shouldIgnoreSwipeTarget(makeTarget('.archive-scroll')), false);
assert.equal(shouldIgnoreSwipeTarget(makeTarget(null)), false);
assert.equal(shouldIgnoreSwipeTarget(null), true);

// 6) 横向可滚动容器（代码块/宽表格）优先滚动，滑到边缘时才交还抽屉手势
const scrollablePre = {{
  nodeType: 1,
  scrollWidth: 600,
  clientWidth: 300,
  scrollLeft: 100,
  style: {{ overflowX: 'auto' }},
  parentElement: null,
}};
assert.equal(canScrollHorizontally(scrollablePre, 60, {{}}), true);
assert.equal(canScrollHorizontally(scrollablePre, -60, {{}}), true);
scrollablePre.scrollLeft = 0;
assert.equal(canScrollHorizontally(scrollablePre, 60, {{}}), false);
assert.equal(canScrollHorizontally(scrollablePre, -60, {{}}), true);

// 7) 移动端触摸与竖屏检测 + <html data-mobile/data-touch/data-portrait>
const mobileWin = {{
  innerWidth: 390,
  innerHeight: 844,
  navigator: {{ maxTouchPoints: 5, userAgent: 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Mobile EdgA/130' }},
  matchMedia: (q) => ({{ matches: q.includes('coarse') || q.includes('portrait') || q.includes('900px') }}),
}};
const info = detectMobileTouch(mobileWin);
assert.deepEqual(info, {{ isTouch: true, isMobile: true, isPortrait: true, isNarrow: true }});
const fakeDocForDevice = {{ documentElement: {{ dataset: {{}} }} }};
syncDeviceDataset(fakeDocForDevice, mobileWin);
assert.equal(fakeDocForDevice.documentElement.dataset.mobile, '1');
assert.equal(fakeDocForDevice.documentElement.dataset.touch, '1');
assert.equal(fakeDocForDevice.documentElement.dataset.portrait, '1');

// 8) 端到端 bindMobileSwipe：全画布右滑打开、选中文字时不触发、触发后吞掉穿透 click
const listeners = new Map();
const fakeDoc = {{
  documentElement: {{ dataset: {{}} }},
  addEventListener: (type, fn) => listeners.set(type, fn),
  removeEventListener: (type) => listeners.delete(type),
}};
let nowMs = 1000;
let selectionText = '';
const fakeWin = {{
  innerWidth: 390,
  innerHeight: 844,
  navigator: {{ maxTouchPoints: 5, userAgent: 'Android Mobile' }},
  matchMedia: () => ({{ matches: true }}),
  performance: {{ now: () => nowMs }},
  getSelection: () => ({{ toString: () => selectionText }}),
  addEventListener: () => {{}},
  removeEventListener: () => {{}},
}};
const actions = [];
const state = {{ leftOpen: false, rightOpen: false }};
const normalTarget = {{ nodeType: 1, scrollWidth: 300, clientWidth: 300, scrollLeft: 0, parentElement: null, closest: () => null }};
const leftEl = {{ contains: () => false }};
const rightEl = {{ contains: () => false }};
const unbind = bindMobileSwipe({{
  narrow: {{ matches: true }},
  leftSidebar: leftEl,
  rightSidebar: rightEl,
  getState: () => state,
  onAction: (action) => actions.push(action),
  doc: fakeDoc,
  win: fakeWin,
}});

// 画布中部右滑 -> left-open
listeners.get('touchstart')({{ touches: [{{ clientX: 120, clientY: 220 }}], target: normalTarget }});
nowMs = 1120;
listeners.get('touchend')({{ changedTouches: [{{ clientX: 175, clientY: 225 }}] }});
assert.deepEqual(actions, ['left-open']);

// 刚刚触发手势后的幽灵 click 会被拦下
let prevented = false;
let stopped = false;
nowMs = 1200;
listeners.get('click')({{ preventDefault: () => {{ prevented = true; }}, stopPropagation: () => {{ stopped = true; }} }});
assert.equal(prevented, true);
assert.equal(stopped, true);

// 正在选中文本时不触发抽屉手势
selectionText = '已选中的文字';
listeners.get('touchstart')({{ touches: [{{ clientX: 250, clientY: 220 }}], target: normalTarget }});
nowMs = 1700;
listeners.get('touchend')({{ changedTouches: [{{ clientX: 150, clientY: 222 }}] }});
assert.deepEqual(actions, ['left-open']);

unbind();
assert.equal(listeners.size, 0);
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node 校验失败：\n{proc.stdout}\n{proc.stderr}"
