// 手机窄屏下从左右边缘滑出侧栏；已打开的抽屉上反向滑动可收起。
const EDGE_ZONE = 24;
const MIN_DISTANCE = 56;
const DIRECTION_RATIO = 1.5;
const SUPPRESS_CLICK_MS = 350;
const IGNORE_SELECTOR = [
  "input",
  "textarea",
  "select",
  "option",
  "[contenteditable='true']",
  "[contenteditable='']",
  "[data-no-swipe]",
  ".xterm",
  ".term",
  "dialog",
  ".st-scroll",
  ".viewer-image-stage",
  ".archive-scroll",
  ".pane-tab-strip",
].join(", ");

/** 根据起点/终点与当前抽屉状态返回动作；不满足阈值或方向冲突返回空串。 */
export function swipeAction(start, end, { width, leftOpen = false, rightOpen = false, side = "" }) {
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  if (Math.abs(dx) < MIN_DISTANCE || Math.abs(dx) < Math.abs(dy) * DIRECTION_RATIO) return "";
  if (side === "left" && leftOpen && dx < 0) return "left-close";
  if (side === "right" && rightOpen && dx > 0) return "right-close";
  if (!leftOpen && start.x <= EDGE_ZONE && dx > 0) return "left-open";
  if (!rightOpen && start.x >= width - EDGE_ZONE && dx < 0) return "right-open";
  return "";
}

/** 输入框、终端、横向可滚动区域等不抢手势。 */
export function shouldIgnoreSwipeTarget(target) {
  if (!target || typeof target.closest !== "function") return true;
  return Boolean(target.closest(IGNORE_SELECTOR));
}

/** 绑定轻量触摸手势，返回解绑函数。 */
export function bindMobileSwipe({
  narrow,
  leftSidebar,
  rightSidebar,
  getState,
  onAction,
  doc = document,
  win = window,
}) {
  let start = null;
  let suppressClickUntil = 0;
  const now = () => win.performance?.now?.() ?? Date.now();

  const onStart = (event) => {
    if (!narrow.matches || event.touches?.length !== 1) {
      start = null;
      return;
    }
    const touch = event.touches[0];
    const target = event.target;
    if (shouldIgnoreSwipeTarget(target)) {
      start = null;
      return;
    }
    const side = leftSidebar.contains(target) ? "left" : rightSidebar.contains(target) ? "right" : "";
    start = { x: touch.clientX, y: touch.clientY, side, width: win.innerWidth };
  };
  const onEnd = (event) => {
    const gesture = start;
    start = null;
    if (!gesture || !narrow.matches) return;
    const touch = event.changedTouches?.[0];
    if (!touch) return;
    const action = swipeAction(
      gesture,
      { x: touch.clientX, y: touch.clientY },
      { width: gesture.width, side: gesture.side, ...getState() }
    );
    if (!action) return;
    onAction(action);
    suppressClickUntil = now() + SUPPRESS_CLICK_MS;
  };
  const onCancel = () => { start = null; };
  const onClick = (event) => {
    if (now() > suppressClickUntil) return;
    suppressClickUntil = 0;
    event.preventDefault();
    event.stopPropagation();
  };
  const touchOptions = { passive: true, capture: true };
  doc.addEventListener("touchstart", onStart, touchOptions);
  doc.addEventListener("touchend", onEnd, touchOptions);
  doc.addEventListener("touchcancel", onCancel, touchOptions);
  doc.addEventListener("click", onClick, { capture: true });
  return () => {
    doc.removeEventListener("touchstart", onStart, touchOptions);
    doc.removeEventListener("touchend", onEnd, touchOptions);
    doc.removeEventListener("touchcancel", onCancel, touchOptions);
    doc.removeEventListener("click", onClick, { capture: true });
  };
}
