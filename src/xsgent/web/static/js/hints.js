// 字母标签跳转（同 Vimium）：Esc 离开输入框后按 f，给看得见的按钮、列表项和输入框贴上字母，按字母即触发。
import { h } from "./util.js";

// 与 TUI 的 tui/hints.py 保持一致：先用好按的键
const ALPHABET = "fdklrueiowncmvbxyqtghsajzp";
const TARGETS = "button, a[href], input, textarea, select, summary, .term .screen";
const EDITABLE = 'textarea, select, input:not([type="checkbox"]):not([type="radio"]), [contenteditable=""], [contenteditable="true"]';

export const isEditable = (el) => Boolean(el?.matches?.(EDITABLE));

/** 固定字母优先；其余够用时单字母，不够时一律两个字母，所以没有标签是另一个的开头。 */
export function hintLabels(letters) {
  const used = new Set();
  const labels = letters.map((letter) => (letter && !used.has(letter) ? (used.add(letter), letter) : null));
  const rest = [...ALPHABET].filter((char) => !used.has(char));
  const count = labels.filter((label) => label === null).length;
  const pool = (count <= rest.length ? rest : rest.flatMap((a) => [...ALPHABET].map((b) => a + b)))[Symbol.iterator]();
  return labels.map((label) => label ?? pool.next().value ?? "");
}

function visible(el) {
  if (el.disabled || !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return null;
  const box = el.getBoundingClientRect();
  const x = Math.max(box.left, 0) + Math.min(box.width / 2, 12), y = box.top + Math.min(box.height / 2, 12);
  if (!box.width || !box.height || x > innerWidth || y < 0 || y > innerHeight) return null;
  const top = document.elementFromPoint(x, y); // 被滚动区裁掉或被别的东西盖住的不贴
  return top && (el.contains(top) || top.contains(el) && top.closest("label")) ? box : null;
}

let close = null;

/** letterOf(el) → 固定字母；activate(el) 返回 true 表示已处理，否则输入框聚焦、其余点击。 */
export function showHints({ letterOf, activate }) {
  close?.();
  const scope = document.querySelector("dialog[open]:last-of-type") ?? document.body;
  const found = [...scope.querySelectorAll(TARGETS)].map((el) => ({ el, box: visible(el) })).filter(({ box }) => box);
  if (!found.length) return;
  const labels = hintLabels(found.map(({ el }) => letterOf(el)));
  const layer = h("div.hints", { ariaHidden: "true" });
  const hints = found.map(({ el, box }, index) => {
    const tag = h("kbd", {}, labels[index].toUpperCase());
    tag.style.left = `${Math.max(2, Math.min(box.left, innerWidth - 24))}px`;
    tag.style.top = `${Math.max(2, box.top)}px`;
    layer.append(tag);
    return { el, tag, label: labels[index] };
  }).filter(({ label, tag }) => label || tag.remove());
  scope.append(layer);
  let typed = "";
  const onKey = (event) => {
    if (typeof event.key !== "string" || !event.key) return;
    if (["Shift", "Control", "Alt", "Meta"].includes(event.key)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    typed += event.key.toLowerCase();
    const hit = hints.find(({ label }) => label === typed);
    if (!hit && hints.some(({ label }) => label.startsWith(typed))) {
      for (const { tag, label } of hints) tag.hidden = !label.startsWith(typed);
      return;
    }
    close();
    if (!hit || !hit.el.isConnected || activate(hit.el)) return;
    if (isEditable(hit.el)) hit.el.focus();
    else { hit.el.focus(); hit.el.click(); }
  };
  const away = (event) => { if (event.type !== "blur" || event.target === window) close?.(); };
  close = () => {
    close = null;
    layer.remove();
    removeEventListener("keydown", onKey, true);
    for (const type of ["pointerdown", "wheel", "resize", "blur"]) removeEventListener(type, away, true);
  };
  document.activeElement?.blur?.();
  addEventListener("keydown", onKey, true);
  for (const type of ["pointerdown", "wheel", "resize", "blur"]) addEventListener(type, away, true);
}

export const hintsOpen = () => close !== null;
