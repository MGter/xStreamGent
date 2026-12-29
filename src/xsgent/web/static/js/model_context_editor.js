// Per-route context profile editor. The model input owns selection; each rendered
// field captures a stable route key so a switching/late event cannot write another model.
import { h } from "./util.js";
import {
  DEFAULT_CONTEXT_RATIOS,
  editContextProfile,
  editContextRatio,
  effectiveContextProfile,
  parseProfilePercentage,
  parseProfileWindow,
  resolveContextProfileRoute,
  restoreBaseContextProfile,
  validateModelContextProfiles,
} from "./settings_state.js";

const label = (caption, node) => h("label", {}, h("span", {}, caption), node);
const button = (caption, action, disabled = false) =>
  h("button", { type: "button", onclick: action, disabled }, caption);

export function modelContextEditor(data, confirm) {
  const root = h("section.provider-card.model-context-profile-box", {});
  const supported = data.modelContextProfilesVersion === undefined || data.modelContextProfilesVersion === 1;
  const mapValid = data.modelContextProfiles && typeof data.modelContextProfiles === "object"
    && !Array.isArray(data.modelContextProfiles);
  const baseKnown = data.modelContextBaseProfiles && typeof data.modelContextBaseProfiles === "object"
    && !Array.isArray(data.modelContextBaseProfiles);
  const providers = () => Array.isArray(data.providers) ? data.providers : [];
  const readRoute = () => resolveContextProfileRoute(data.model, providers());
  const globalRatios = () => ({ ...DEFAULT_CONTEXT_RATIOS, ...(data.modelContextGlobalRatios || {}) });

  if (!supported || !mapValid) {
    root.replaceChildren(h("p.warning", {}, "当前上下文画像格式不受此客户端支持，已禁止覆盖。"));
    return { element: root, refresh: () => {} };
  }

  const render = () => {
    const route = readRoute();
    if (!route) {
      root.replaceChildren(h("p.dim", {}, "请先填写模型名，再设置该模型路由的上下文画像。"));
      return;
    }
    const bound = route.key;
    const stillBound = () => readRoute()?.key === bound;
    let profile = effectiveContextProfile(data.modelContextProfiles, route);
    const errors = h("p.warning", { role: "status" });
    const syncErrors = () => {
      const problem = validateModelContextProfiles(data.modelContextProfiles);
      errors.hidden = !problem;
      errors.textContent = problem || "";
    };
    const write = (next) => {
      if (!stillBound()) return false;
      const normalized = next && (
        next.window_tokens !== null && next.window_tokens !== undefined ||
        next.ratios !== null && next.ratios !== undefined
      ) ? next : null;
      data.modelContextProfiles = editContextProfile(
        data.modelContextProfiles, route, normalized, providers()
      );
      profile = normalized;
      syncErrors();
      return true;
    };
    const windowInput = h("input", {
      type: "text", inputmode: "numeric", autocomplete: "off",
      "data-field": "modelContextProfileWindow",
      value: profile?.window_tokens ?? "",
      placeholder: "留空 = 继承全局窗口",
      oninput: () => write({
        window_tokens: parseProfileWindow(windowInput.value),
        ratios: profile?.ratios ?? null,
      }),
    });

    const custom = profile?.ratios != null;
    const mode = h("select", {
      "data-field": "modelContextProfileRatioMode",
      onchange: () => {
        if (!stillBound()) return;
        write({
          window_tokens: profile?.window_tokens ?? null,
          ratios: mode.value === "custom" ? globalRatios() : null,
        });
        render();
      },
    },
      h("option", { value: "inherit" }, "继承全局 / 兼容旧压缩策略"),
      h("option", { value: "custom" }, "自定义该路由的比例组"),
    );
    mode.value = custom ? "custom" : "inherit";
    const fields = h("div.fields", {});
    if (custom) {
      const ratios = () => ({ ...DEFAULT_CONTEXT_RATIOS, ...(profile?.ratios || {}) });
      const controls = new Map();
      const descriptions = [
        ["auto_compact_pct", "自动压缩触发比例（auto_compact_pct，%）", "modelContextProfileAutoCompactPct"],
        ["warning_pct", "上下文预警比例（warning_pct，%）", "modelContextProfileWarningPct"],
        ["phase_early_pct", "阶段提前压缩（phase_early_pct，%）", "modelContextProfilePhaseEarlyPct"],
        ["ordinary_early_pct", "普通提前压缩（ordinary_early_pct，%）", "modelContextProfileOrdinaryEarlyPct"],
        ["keep_recent_pct", "压缩后最近内容保留比例（keep_recent_pct，%）", "modelContextProfileKeepRecentPct"],
        ["max_keep_recent_pct", "保留比例上限（max_keep_recent_pct，安全上限 25%）", "modelContextProfileMaxKeepRecentPct"],
      ];
      const syncFields = edited => {
        const current = ratios();
        for (const [key, node] of controls) {
          if (key !== edited) node.value = current[key] === null || current[key] === false ? "" : String(current[key]);
        }
      };
      const changeRatio = (key, value) => {
        if (!stillBound()) return;
        const next = editContextRatio(ratios(), key, value);
        write({ window_tokens: profile?.window_tokens ?? null, ratios: next });
        syncFields(key);
      };
      for (const [key, caption, fieldName] of descriptions) {
        const optional = key === "phase_early_pct" || key === "ordinary_early_pct";
        const current = ratios()[key];
        const enabled = !optional || (current !== null && current !== false);
        const input = h("input", {
          type: "text", inputmode: "decimal", autocomplete: "off",
          "data-field": fieldName,
          value: enabled ? String(current) : "", disabled: !enabled,
          oninput: () => changeRatio(key, parseProfilePercentage(input.value)),
        });
        controls.set(key, input);
        if (optional) {
          const toggle = h("input", {
            type: "checkbox", checked: enabled,
            "data-field": fieldName + "Enabled",
            onchange: () => {
              if (!stillBound()) return;
              const now = ratios();
              let value = null;
              if (toggle.checked) {
                const ceiling = typeof now.auto_compact_pct === "number" ? now.auto_compact_pct : 80;
                value = Math.min(DEFAULT_CONTEXT_RATIOS[key], ceiling);
                if (key === "phase_early_pct" && typeof now.ordinary_early_pct === "number") {
                  value = Math.min(value, now.ordinary_early_pct);
                }
              }
              changeRatio(key, value);
              input.disabled = !toggle.checked;
              input.value = value === null ? "" : String(value);
            },
          });
          fields.append(h("label.check", {}, toggle, h("span", {}, "启用" + caption)));
        }
        fields.append(label(caption, input));
      }
      fields.append(h("p.dim", {}, "降低自动压缩比例会同步压低超过它的预警及已启用提前压缩比例；不会重新启用已关闭的阶段。小数允许，非法值会保留并阻止保存。"));
    }

    const inheritedWindow = Number.isFinite(data.modelContextGlobalWindow)
      ? String(data.modelContextGlobalWindow) : "256000";
    root.replaceChildren(
      h("b", {}, "模型上下文画像"),
      h("p.dim", {}, "编辑跟随上方默认模型；切换模型会保留之前的草稿，保存时统一按稳定来源 ID/模型名写入。"),
      h("p", { "data-field": "modelContextProfileRoute" }, route.key),
      label("上下文窗口上限（window_tokens，整数 ≥ 4096）", windowInput),
      h("p.dim", {}, `留空继承全局窗口 ${inheritedWindow} Tokens；实际窗口仍受已知模型目录上限及输出预留约束。`),
      label("上下文比例模式", mode),
      fields,
      errors,
      h("div.provider-form-footer", {},
        button("清除本路由画像（继承全局）", () => { if (stillBound()) { write(null); render(); } }),
        button("恢复本路由 TOML 基准", () => {
          if (!stillBound() || !baseKnown) return;
          data.modelContextProfiles = restoreBaseContextProfile(
            data.modelContextProfiles, data.modelContextBaseProfiles, route, providers()
          );
          render();
        }, !baseKnown),
        button("恢复全部 TOML 画像", async () => {
          if (!baseKnown || !stillBound()) return;
          if (!await confirm("恢复全部模型画像到当前 TOML 基准？所有界面画像草稿将被覆盖，仍须保存才生效。", "恢复全部")) return;
          if (!stillBound()) return;
          data.modelContextProfiles = structuredClone(data.modelContextBaseProfiles);
          render();
        }, !baseKnown),
      ),
      h("p.dim", {}, "界面保存的是完整画像表。清除路由即使 TOML 有同名项也改用全局；恢复基准会恢复 TOML 项。"),
    );
    syncErrors();
  };
  render();
  return { element: root, refresh: render };
}
