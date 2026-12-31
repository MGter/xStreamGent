// 工作台布局只计算展示尺寸，不改写用户保留的栏宽或开关。
export const MIN_CHAT_WIDTH = 480;
export const DEFAULT_SIDE_WIDTH = 300;

export function dockedLayout(width, { leftOpen, rightOpen, leftWidth, rightWidth, prefer = "left" }) {
  const safeWidth = Math.max(0, Math.floor(Number(width) || 0));
  const clamp = (value, min, max, fallback) =>
    Math.max(min, Math.min(max, Number.isFinite(value) ? Math.round(value) : fallback));
  const left = clamp(leftWidth, 210, 480, DEFAULT_SIDE_WIDTH);
  const right = clamp(rightWidth, 280, Math.max(420, Math.floor(safeWidth * .72)), DEFAULT_SIDE_WIDTH);
  // 两条分隔线留一点余量，防止小数像素与边框挤出中央工作区。
  const budget = Math.max(0, safeWidth - MIN_CHAT_WIDTH - 8);
  let l = Boolean(leftOpen), r = Boolean(rightOpen);
  if (l && r && budget < 210 + 280) {
    l = prefer !== "right";
    r = !l;
  }
  let lw = l ? left : 0, rw = r ? right : 0;
  if (l && r && lw + rw > budget) {
    // 优先保留最后显式打开的一侧，其余压到各自合法最小尺寸。
    if (prefer === "right") {
      rw = Math.min(rw, budget - 210);
      lw = Math.min(lw, budget - rw);
    } else {
      lw = Math.min(lw, budget - 280);
      rw = Math.min(rw, budget - lw);
    }
  } else if (l) {
    lw = Math.min(lw, budget);
    if (lw < 210) { l = false; lw = 0; }
  } else if (r) {
    rw = Math.min(rw, budget);
    if (rw < 280) { r = false; rw = 0; }
  }
  return { leftOpen: l, rightOpen: r, leftWidth: lw, rightWidth: rw };
}
