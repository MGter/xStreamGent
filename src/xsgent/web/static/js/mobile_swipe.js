// 移动端触摸感知 + 窄屏全画布左右滑手势：
// 不再强制从屏幕最外侧 24px 边缘起滑，避免在 Android / Edge 等浏览器触发系统「返回」手势。
const MIN_DISTANCE = 42;
const FLICK_MIN_DISTANCE = 28;
const FLICK_MAX_MS = 260;
const DIRECTION_RATIO = 1.25;
const SUPPRESS_CLICK_MS = 350;
const MOBILE_UA_RE = /Android|iPhone|iPad|iPod|Mobile|HarmonyOS|Mobi/i;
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

/** 检测当前是否为移动端触摸环境及竖屏形态。 */
export function detectMobileTouch(win = globalThis) {
  const match = typeof win?.matchMedia === "function" ? (q) => Boolean(win.matchMedia(q)?.matches) : () => false;
  const coarse = match("(pointer: coarse)") || match("(hover: none)");
  const touchPoints = Number(win?.navigator?.maxTouchPoints ?? 0) > 0;
  const ua = String(win?.navigator?.userAgent ?? "");
  const mobileUA = MOBILE_UA_RE.test(ua);
  const width = Number(win?.innerWidth ?? 0);
  const height = Number(win?.innerHeight ?? 0);
  const isNarrow = width > 0 ? width <= 900 : match("(max-width: 900px)");
  const isPortrait = height > 0 && width > 0 ? height >= width : match("(orientation: portrait)");
  const isTouch = Boolean(coarse || touchPoints || mobileUA);
  const isMobile = Boolean((isTouch && (isNarrow || mobileUA)) || (mobileUA && isNarrow));
  return { isTouch, isMobile, isPortrait, isNarrow };
}

/** 将移动端 / 触摸 / 竖屏状态同步到 <html data-mobile data-touch data-portrait>。 */
export function syncDeviceDataset(doc = globalThis.document, win = globalThis) {
  const info = detectMobileTouch(win);
  const root = doc?.documentElement;
  if (root?.dataset) {
    root.dataset.mobile = info.isMobile ? "1" : "0";
    root.dataset.touch = info.isTouch ? "1" : "0";
    root.dataset.portrait = info.isPortrait ? "1" : "0";
  }
  return info;
}

/**
 * 根据起点/终点、耗时与当前抽屉状态返回动作；不满足阈值或方向冲突返回空串。
 *
 * - 双抽屉关闭时：画布任意位置右滑打开左侧栏，左滑打开右侧栏（避开 Android 边缘返回区）。
 * - 任意抽屉打开时：抽屉内或遮罩层上反向滑动即可收起。
 * - 支持短距离快速轻拂（durationMs <= 260 && |dx| >= 28），提高手机操作灵敏度。
 */
export function swipeAction(
  start,
  end,
  { leftOpen = false, rightOpen = false, durationMs = null } = {},
) {
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  const absX = Math.abs(dx);
  const absY = Math.abs(dy);
  const isFastFlick = typeof durationMs === "number" && durationMs > 0 && durationMs <= FLICK_MAX_MS;
  const minDist = isFastFlick ? FLICK_MIN_DISTANCE : MIN_DISTANCE;
  if (absX < minDist || absX < absY * DIRECTION_RATIO) return "";

  if (leftOpen) {
    return dx < 0 ? "left-close" : "";
  }
  if (rightOpen) {
    return dx > 0 ? "right-close" : "";
  }
  if (dx > 0) return "left-open";
  if (dx < 0) return "right-open";
  return "";
}

/** 输入框、终端、弹窗、明确禁滑区域等不抢手势。 */
export function shouldIgnoreSwipeTarget(target) {
  if (!target || typeof target.closest !== "function") return true;
  return Boolean(target.closest(IGNORE_SELECTOR));
}

/** 若起点位于仍可在滑动方向上横向滚动的容器（如代码块、宽表格）内，则优先交给容器滚动。 */
export function canScrollHorizontally(target, dx, win = globalThis) {
  let el = target;
  const getStyle = typeof win?.getComputedStyle === "function" ? (node) => win.getComputedStyle(node) : null;
  while (el && el.nodeType === 1) {
    const scrollW = Number(el.scrollWidth ?? 0);
    const clientW = Number(el.clientWidth ?? 0);
    if (scrollW > clientW + 4) {
      const overflowX = getStyle ? getStyle(el)?.overflowX : el.style?.overflowX;
      if (!overflowX || overflowX === "auto" || overflowX === "scroll" || overflowX === "overlay") {
        const scrollLeft = Number(el.scrollLeft ?? 0);
        // 手指向右滑（dx > 0）会让内容向右回滚（要求 scrollLeft > 1）
        if (dx > 0 && scrollLeft > 1) return true;
        // 手指向左滑（dx < 0）会让内容继续向左滚（要求右侧还有剩余内容）
        if (dx < 0 && scrollLeft + clientW < scrollW - 1) return true;
      }
    }
    el = el.parentElement;
  }
  return false;
}

/** 绑定轻量触摸手势与设备形态监听，返回解绑函数。 */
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
  const syncDevice = () => syncDeviceDataset(doc, win);
  syncDevice();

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
    start = {
      x: touch.clientX,
      y: touch.clientY,
      t: now(),
      side,
      target,
      width: win.innerWidth,
    };
  };
  const onEnd = (event) => {
    const gesture = start;
    start = null;
    if (!gesture || !narrow.matches) return;
    // 用户正在拖选文字时不抢手势
    const selectedText = win.getSelection?.()?.toString?.() ?? "";
    if (selectedText.trim()) return;
    const touch = event.changedTouches?.[0];
    if (!touch) return;
    const dx = touch.clientX - gesture.x;
    if (canScrollHorizontally(gesture.target, dx, win)) return;
    const durationMs = Math.max(1, now() - gesture.t);
    const action = swipeAction(
      gesture,
      { x: touch.clientX, y: touch.clientY },
      { width: gesture.width, side: gesture.side, durationMs, ...getState() },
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
  win.addEventListener?.("resize", syncDevice);
  win.addEventListener?.("orientationchange", syncDevice);
  return () => {
    doc.removeEventListener("touchstart", onStart, touchOptions);
    doc.removeEventListener("touchend", onEnd, touchOptions);
    doc.removeEventListener("touchcancel", onCancel, touchOptions);
    doc.removeEventListener("click", onClick, { capture: true });
    win.removeEventListener?.("resize", syncDevice);
    win.removeEventListener?.("orientationchange", syncDevice);
  };
}
