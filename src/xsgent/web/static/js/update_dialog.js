// 0046 版本与更新中心独立界面：支持更新前代理 URL、三渠道（Stable / Preview / Source）与本地版本切换并重启。

import { h } from "./util.js";
import {
  buildInstallOperationId,
  createInitialUpdateState,
  deriveUpdateButtons,
  formatUpdatePhaseLabel,
  reduceUpdateAction,
} from "./update_state.js";

const PROXY_STORAGE_KEY = "xsgent.update.proxyUrl";

function readSavedProxyUrl() {
  try {
    return typeof localStorage !== "undefined" ? String(localStorage.getItem(PROXY_STORAGE_KEY) || "") : "";
  } catch {
    return "";
  }
}

function saveProxyUrl(value) {
  try {
    if (typeof localStorage === "undefined") return;
    const trimmed = String(value || "").trim();
    // Persist only an already safe loopback URL. Never keep a typed credential.
    if (/^https?:\/\/(?:127(?:\.\d{1,3}){3}|\[::1\]):[1-9]\d{0,4}\/?$/.test(trimmed)) localStorage.setItem(PROXY_STORAGE_KEY, trimmed);
    else localStorage.removeItem(PROXY_STORAGE_KEY);
  } catch {
    // 忽略私密模式存储限制
  }
}

function channelBadgeInfo(channel) {
  if (channel === "preview") return { cls: ".preview", text: "预览版" };
  if (channel === "dev") return { cls: ".dev", text: "源码版" };
  return { cls: "", text: "稳定版" };
}

export function createUpdateView({ rpc, toast, getHello, onClose = null } = {}) {
  let state = createInitialUpdateState(getHello?.());
  let activeChannel = "stable"; // "stable" | "preview" | "source"
  let devOptIn = false; // 源码渠道默认关闭
  let proxyInput = readSavedProxyUrl();
  let pendingSwitch = null; // { dir, version, tag, switchSafe, allowIncompatible }
  let pollTimer = null;
  let polling = false;

  const root = h("div.update-view", { "aria-label": "版本与更新中心" });

  function currentProxyUrl() {
    return String(proxyInput || "").trim();
  }

  function render() {
    const buttons = deriveUpdateButtons(state);
    const busyOrLocked = Boolean(state.loading || state.busy || buttons.inFlight);

    const summaryCards = h(
      "div.update-summary-grid",
      {},
      h(
        "div.update-summary-card",
        {},
        h("span.update-summary-label", {}, "当前版本"),
        h("strong.update-summary-value", {}, state.currentVersion ? `v${state.currentVersion} · ${channelBadgeInfo(state.currentChannel).text}${state.currentCommit ? " @" + state.currentCommit.slice(0, 7) : ""}` : "未知"),
      ),
      h(
        "div.update-summary-card",
        {},
        h("span.update-summary-label", {}, "安装模式"),
        h(
          "strong.update-summary-value",
          {},
          state.installMode === "managed"
            ? "受管安装（支持原子切换）"
            : state.gitDev?.available
              ? "Git 源码工作树"
              : state.installMode || "unknown",
        ),
      ),
      h(
        "div.update-summary-card",
        {},
        h("span.update-summary-label", {}, "更新状态"),
        h("strong.update-summary-value", {}, formatUpdatePhaseLabel(state.state)),
      ),
    );

    const noticeParts = [];
    if (state.maintenanceActive) {
      noticeParts.push(
        h("div.update-banner", {}, "服务当前处于更新维护/只读健康模式，探活通过后将自动恢复可写。"),
      );
    }
    if (!state.canMutate && state.mutationBlockedReason && activeChannel !== "source") {
      noticeParts.push(h("div.update-banner", {}, state.mutationBlockedReason));
    }
    if (state.hasPrevious && !state.rollbackSafe) {
      noticeParts.push(h("div.update-banner.warn", {}, "上一版本未证明数据兼容；需要在本地版本列表明确确认风险后切换。"));
    }
    if (state.error) {
      noticeParts.push(h("div.update-banner.error", {}, state.error));
    } else if (state.lastError?.message) {
      noticeParts.push(h("div.update-banner.error", {}, state.lastError.message));
    }

    // 1. 更新前代理 URL 设置
    const proxyField = h("input.update-proxy-input", {
      type: "url",
      value: proxyInput,
      disabled: busyOrLocked,
      placeholder: "http://127.0.0.1:7890（可选，留空使用宿主默认网络）",
      "aria-label": "更新代理 URL",
      oninput: (ev) => {
        proxyInput = ev.target.value;
        saveProxyUrl(proxyInput);
      },
    });
    const proxySection = h(
      "fieldset.update-section",
      {},
      h("legend", {}, "1. 网络代理（更新前可选）"),
      h(
        "div.update-proxy-row",
        {},
        proxyField,
        h(
          "button.btn",
          {
            type: "button",
            disabled: busyOrLocked || !proxyInput,
            onclick: () => {
              proxyInput = "";
              saveProxyUrl("");
              render();
            },
          },
          "清空",
        ),
      ),
      h(
        "div.update-hint",
        {},
        "仅支持无凭据的数值回环代理（127.0.0.1 或 [::1]），用于手动检查、下载和依赖安装。",
      ),
    );

    // 2. 三渠道切换标签栏：Stable / Preview / Source
    const channelTabs = h(
      "div.update-channel-tabs",
      { role: "tablist", "aria-label": "更新渠道" },
      h(
        "button.update-channel-tab" + (activeChannel === "stable" ? ".active" : ""),
        {
          type: "button",
          role: "tab",
          "aria-selected": activeChannel === "stable" ? "true" : "false",
          onclick: () => {
            activeChannel = "stable";
            render();
          },
        },
        "稳定版（Stable）",
      ),
      h(
        "button.update-channel-tab" + (activeChannel === "preview" ? ".active" : ""),
        {
          type: "button",
          role: "tab",
          "aria-selected": activeChannel === "preview" ? "true" : "false",
          onclick: () => {
            activeChannel = "preview";
            render();
          },
        },
        "预览版（Preview）",
      ),
      h(
        "button.update-channel-tab" + (activeChannel === "source" ? ".active" : ""),
        {
          type: "button",
          role: "tab",
          "aria-selected": activeChannel === "source" ? "true" : "false",
          onclick: () => {
            activeChannel = "source";
            render();
          },
        },
        "源码版（Source）",
      ),
    );

    const channelContent =
      activeChannel === "stable"
        ? renderStableChannel(buttons)
        : activeChannel === "preview"
          ? renderPreviewChannel(buttons)
          : renderSourceChannel(buttons);

    const footerActions = [
      h(
        "button.btn",
        {
          type: "button",
          disabled: state.loading || state.busy,
          onclick: () => void refresh(),
        },
        state.loading ? "刷新中…" : "刷新状态",
      ),
    ];
    if (onClose) {
      footerActions.push(
        h(
          "button.btn",
          {
            type: "button",
            onclick: () => onClose(),
          },
          "关闭",
        ),
      );
    }

    root.replaceChildren(
      summaryCards,
      ...noticeParts,
      proxySection,
      channelTabs,
      channelContent,
      h("div.update-footer", {}, ...footerActions),
    );
  }

  function renderLocalVersionsSection(buttons) {
    const versions = Array.isArray(state.installedVersions) ? state.installedVersions : [];
    const versionRows = versions.length
      ? versions.map((item) => {
          const badges = [];
          if (item.isCurrent) badges.push(h("span.update-version-badge.current", {}, "当前运行"));
          if (item.isPrevious) badges.push(h("span.update-version-badge", {}, "上一版本"));
          const chBadge = channelBadgeInfo(item.channel);
          badges.push(h("span.update-version-badge" + chBadge.cls, {}, chBadge.text));
          if (!item.isCurrent && item.switchSafe === false) {
            badges.push(h("span.update-version-badge.warn", {}, "降级需确认"));
          }

          const subParts = [item.dir];
          if (item.commit) subParts.push(item.commit);
          if (item.installedAt) subParts.push(item.installedAt.replace("T", " ").replace("Z", " UTC"));

          const actionBtn = item.isCurrent
            ? h("span.update-hint", {}, "运行中")
            : h(
                "button.btn",
                {
                  type: "button",
                  disabled: !buttons.canSwitch,
                  onclick: () => {
                    pendingSwitch = {
                      dir: item.dir,
                      version: item.version,
                      tag: item.tag,
                      switchSafe: item.switchSafe !== false,
                      allowIncompatible: false,
                    };
                    render();
                  },
                },
                "切换并重启",
              );

          return h(
            "div.update-version-row" + (item.isCurrent ? ".current" : ""),
            {},
            h(
              "div.update-version-info",
              {},
              h(
                "div.update-version-head",
                {},
                h("strong", {}, item.tag || `v${item.version}`),
                ...badges,
              ),
              h("div.update-version-sub", {}, subParts.join(" · ")),
            ),
            actionBtn,
          );
        })
      : [
          h(
            "div.update-empty",
            {},
            state.installMode === "managed"
              ? "受管目录下暂无可切换的本地版本记录。"
              : "当前不是受管安装模式，仅受管安装支持本地多版本目录原子切换。",
          ),
        ];

    const confirmParts = [];
    if (pendingSwitch) {
      const needsRiskCheck = !pendingSwitch.switchSafe;
      const riskCheckEl = needsRiskCheck
        ? h(
            "label.update-check-row",
            {},
            h("input", {
              type: "checkbox",
              checked: pendingSwitch.allowIncompatible,
              onchange: (ev) => {
                pendingSwitch = { ...pendingSwitch, allowIncompatible: Boolean(ev.target.checked) };
                render();
              },
            }),
            h("span", {}, "我了解降级到未声明数据兼容的版本可能存在风险，仍要切换"),
          )
        : null;

      confirmParts.push(
        h(
          "div.update-switch-confirm",
          {},
          h(
            "div",
            {},
            `确认切换到 ${pendingSwitch.tag || `v${pendingSwitch.version}`}（${pendingSwitch.dir}）并重启服务？切换前会等待活跃任务排空，健康探活失败将自动回滚。`,
          ),
          riskCheckEl,
          h(
            "div.update-switch-confirm-actions",
            {},
            h(
              "button.btn",
              {
                type: "button",
                onclick: () => {
                  pendingSwitch = null;
                  render();
                },
              },
              "取消",
            ),
            h(
              "button.btn.primary",
              {
                type: "button",
                disabled: !buttons.canSwitch || (needsRiskCheck && !pendingSwitch.allowIncompatible),
                onclick: () => void runSwitch(pendingSwitch),
              },
              state.busy ? "提交中…" : "确认切换并重启",
            ),
          ),
        ),
      );
    }

    return h(
      "fieldset.update-section",
      {},
      h("legend", {}, `3. 本地已安装版本（${versions.length} 项）`),
      h("div.update-versions-list", {}, ...versionRows),
      ...confirmParts,
    );
  }

  function renderStableChannel(buttons) {
    const releaseMetaRows = [];
    if (state.candidate?.version) {
      releaseMetaRows.push([
        "候选正式版",
        `v${state.candidate.version}${state.candidate.tag ? ` (${state.candidate.tag})` : ""}`,
      ]);
      releaseMetaRows.push([
        "签章状态",
        state.candidate.verified ? "已通过离线 Ed25519 验签" : "仅查询发布元数据，尚未验签",
      ]);
      if (state.candidate.publishedAt) {
        releaseMetaRows.push(["发布时间", state.candidate.publishedAt]);
      }
    } else if (state.releaseFound === false) {
      releaseMetaRows.push(["正式版状态", "尚未找到正式 GitHub Release"]);
    } else {
      releaseMetaRows.push(["正式版状态", "点击「检查正式版」查询最新签名 Release"]);
    }

    const releaseSection = h(
      "fieldset.update-section",
      {},
      h("legend", {}, "2. 稳定版 Stable（默认 · 人工确认签名 Release）"),
      h(
        "dl.update-meta-grid",
        {},
        ...releaseMetaRows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]),
      ),
      h(
        "div.update-actions-row",
        {},
        h(
          "button.btn",
          {
            type: "button",
            disabled: !buttons.canCheck,
            onclick: () => void runCheck("stable"),
          },
          state.loading ? "检查中…" : "检查正式版",
        ),
        h(
          "button.btn.primary",
          {
            type: "button",
            disabled: !buttons.canInstall,
            onclick: () => void runInstall("stable"),
          },
          state.busy ? "提交中…" : "安装更新并重启",
        ),
        h(
          "button.btn",
          {
            type: "button",
            disabled: !buttons.canRollback,
            onclick: () => void runRollback(),
          },
          "回滚上一版本",
        ),
      ),
    );

    return h("div.update-channel-body", {}, releaseSection, renderLocalVersionsSection(buttons));
  }

  function renderPreviewChannel(buttons) {
    const pCand = state.previewCandidate;
    const rows = [
      ["监督器", state.supportsChannels ? "支持三渠道" : "需先按正式签名发行说明刷新固定 bootstrap"],
      ["渠道规则", "主动触发构建、人工发布的 CI 通过签名预览包；手动检查、离线验签与事务回滚"],
    ];
    if (pCand?.tag) {
      rows.push(["最新预览包", `${pCand.tag}${pCand.shortCommit ? ` (${pCand.shortCommit})` : ""}`]);
      rows.push([
        "签章状态",
        pCand.verified ? "已通过离线 Ed25519 验签（channel=preview）" : "仅查询预发布元数据，尚未验签",
      ]);
      if (pCand.publishedAt) rows.push(["构建时间", pCand.publishedAt]);
    } else if (state.previewReleaseFound === false) {
      rows.push(["预览包状态", "尚未找到已发布的签名预览包"]);
    } else {
      rows.push(["预览包状态", "点击「检查预览版」查询最新签名 Preview"]);
    }

    const previewSection = h(
      "fieldset.update-section",
      {},
      h("legend", {}, "2. 预览版 Preview（手动签名预发布 · 独立序列）"),
      h("dl.update-meta-grid", {}, ...rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
      h(
        "div.update-actions-row",
        {},
        h(
          "button.btn",
          {
            type: "button",
            disabled: !buttons.canCheck,
            onclick: () => void runCheck("preview"),
          },
          state.loading ? "检查中…" : "检查预览版",
        ),
        h(
          "button.btn.primary",
          {
            type: "button",
            disabled: !buttons.canPreviewInstall,
            onclick: () => void runInstall("preview"),
          },
          state.busy ? "提交中…" : "安装预览版并重启",
        ),
      ),
    );

    return h("div.update-channel-body", {}, previewSection, renderLocalVersionsSection(buttons));
  }

  function renderSourceChannel(buttons) {
    const optInRow = h(
      "label.update-dev-optin" + (devOptIn ? ".enabled" : ""),
      {},
      h("input", {
        type: "checkbox",
        checked: devOptIn,
        onchange: (ev) => {
          devOptIn = Boolean(ev.target.checked);
          render();
        },
      }),
      h(
        "div.update-dev-optin-text",
        {},
        h("strong", {}, "开启源码开发版渠道（未经正式发版验证）"),
        h(
          "span.update-hint",
          {},
          "仅部署确认的官方 master 提交。未经签名的程序可以访问本机数据；启动后数据可能无法回滚，默认关闭。",
        ),
      ),
    );

    const isManaged = state.installMode === "managed";
    const gitDev = state.gitDev;
    const devCand = state.devCandidate;

    const detailNodes = [];
    if (isManaged) {
      const rows = [
        ["监督器", state.supportsChannels ? "支持三渠道" : "需先按正式签名发行说明刷新固定 bootstrap"],
        ["部署方式", "独立版本目录（versions/dev-<sha>），锁定依赖；启动失败恢复原程序，数据回滚兼容性未经签名证明"],
        ["目标分支", devCand?.branch || "master"],
        [
          "最新提交",
          devCand?.sha
            ? `${devCand.shortSha || devCand.sha.slice(0, 7)} — ${devCand.message || "(无提交信息)"}`
            : "尚未检查",
        ],
      ];
      if (devCand?.committedAt) {
        rows.push(["提交时间", devCand.committedAt]);
      }
      detailNodes.push(
        h("dl.update-meta-grid", {}, ...rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
      );
    } else if (gitDev?.available) {
      const rows = [
        ["部署方式", "源码工作树仅检查；停止服务后手动 git pull --ff-only origin master 与 uv sync --locked，再重启。"],
        ["当前分支 / 提交", `${gitDev.branch || "HEAD"} @ ${gitDev.commit || "未知"}`],
        ["官方 master", gitDev.remoteCommit ? gitDev.remoteCommit.slice(0, 12) : "尚未检查"],
        ["工作区状态", gitDev.dirty ? "存在未提交改动（禁止直接覆盖）" : "干净（可快进同步）"],
        [
          "落后远端",
          typeof gitDev.behindCount === "number"
            ? gitDev.behindCount === 0
              ? "已是最新"
              : `落后 ${gitDev.behindCount} 个提交`
            : "点击「检查 master 最新提交」获取",
        ],
      ];
      detailNodes.push(
        h("dl.update-meta-grid", {}, ...rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])),
      );
      if (gitDev.blockedReason) {
        detailNodes.push(h("div.update-banner.warn", {}, gitDev.blockedReason));
      }
      if (Array.isArray(gitDev.recentCommits) && gitDev.recentCommits.length) {
        detailNodes.push(
          h(
            "div.update-commits-box",
            {},
            h("div.update-commits-title", {}, "待同步提交摘要"),
            h(
              "ul.update-commits-list",
              {},
              ...gitDev.recentCommits.map((c) =>
                h("li", {}, h("code", {}, c.sha), " ", h("span", {}, c.message || "")),
              ),
            ),
          ),
        );
      }
      if (state.gitSyncResult) {
        const r = state.gitSyncResult;
        const msg = r.updated
          ? `已从 ${r.beforeCommit} 同步至 ${r.afterCommit}${r.uvSynced ? "，并完成 uv sync" : ""}${r.uvNote ? `（${r.uvNote}）` : ""}。请重启服务使新代码生效。`
          : `当前已是最新提交（${r.afterCommit}）${r.uvSynced ? "，已完成 uv sync" : ""}。`;
        detailNodes.push(h("div.update-banner", {}, msg));
      }
    } else {
      detailNodes.push(
        h(
          "div.update-banner",
          {},
          gitDev?.blockedReason || "当前运行环境既不是受管安装，也不是 Git 源码仓库，无法使用源码渠道。",
        ),
      );
    }

    const actionButtons = [
      h(
        "button.btn",
        {
          type: "button",
          disabled: !buttons.canDevCheck,
          onclick: () => void runDevCheck(),
        },
        state.loading ? "检查中…" : "检查 master 最新提交",
      ),
    ];

    if (isManaged) {
      actionButtons.push(
        h(
          "button.btn.primary",
          {
            type: "button",
            disabled: !devOptIn || !buttons.canDevInstall,
            onclick: () => void runDevInstall(),
          },
          state.busy ? "提交中…" : "部署源码版并重启",
        ),
      );
    }

    const devSection = h(
      "fieldset.update-section",
      {},
      h("legend", {}, "2. 源码版 Source（master 最新提交 · 未经正式发版验证）"),
      optInRow,
      ...detailNodes,
      h("div.update-actions-row", {}, ...actionButtons),
    );

    return h("div.update-channel-body", {}, devSection, ...(isManaged ? [renderLocalVersionsSection(buttons)] : []));
  }

  async function pollProgress() {
    if (polling || state.loading || state.busy) return;
    polling = true;
    try {
      const data = await rpc("update.status", {});
      state = reduceUpdateAction(state, { type: "status", payload: data });
      render();
    } catch {
      // 旧 Web 进程在重启切换期间断开属预期行为
    } finally {
      polling = false;
    }
  }

  async function refresh() {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.status", {});
      state = reduceUpdateAction(state, { type: "status", payload: data });
      if (!proxyInput && state.proxyUrl) {
        proxyInput = state.proxyUrl;
      }
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runCheck(channel = "stable") {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.check", { channel, proxyUrl: currentProxyUrl() });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      if (channel === "preview") {
        if (state.previewCandidate?.tag) {
          toast?.(`发现签名预览版 ${state.previewCandidate.tag}`, "info");
        } else {
          toast?.("尚未找到签名预览包", "info");
        }
      } else if (state.updateAvailable && state.candidate?.version) {
        toast?.(`发现新版本 v${state.candidate.version}`, "info");
      } else if (state.releaseFound === false) {
        toast?.("尚未找到正式 GitHub Release", "info");
      } else {
        toast?.("没有发现更高的正式版本", "info");
      }
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runInstall(channel = "stable") {
    const targetTag = channel === "preview" ? state.previewCandidate?.tag : state.candidate?.tag;
    if (!targetTag) return;
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.install", {
        targetTag,
        channel,
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
        proxyUrl: currentProxyUrl(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.(
        channel === "preview"
          ? `已提交预览版 ${targetTag} 更新事务，排空后将重启`
          : "已提交更新事务，更新器将在排空后切换版本",
        "info",
      );
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runRollback() {
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.rollback", {
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.("已提交回滚事务", "info");
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runSwitch(target) {
    if (!target?.dir) return;
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.switch", {
        targetDir: target.dir,
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
        allowIncompatible: Boolean(target.allowIncompatible),
      });
      pendingSwitch = null;
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.(`已提交切换到 ${target.tag || `v${target.version}`}，排空后将重启服务`, "info");
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runDevCheck() {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.dev_check", {
        branch: "master",
        proxyUrl: currentProxyUrl(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      if (state.installMode === "managed" && state.devCandidate?.shortSha) {
        toast?.(`master 最新提交：${state.devCandidate.shortSha}`, "info");
      } else if (typeof state.gitDev?.behindCount === "number") {
        toast?.(
          state.gitDev.behindCount > 0
            ? `发现 ${state.gitDev.behindCount} 个新提交`
            : "当前 master 已是最新",
          "info",
        );
      }
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runDevInstall() {
    if (!devOptIn || !state.devCandidate?.sha) return;
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.dev_install", {
        targetSha: state.devCandidate.sha,
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
        allowUnverifiedDev: true,
        proxyUrl: currentProxyUrl(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.(`已提交源码版 ${state.devCandidate.shortSha || ""} 独立目录部署，排空后将重启`, "info");
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  function start() {
    stop();
    pollTimer = setInterval(() => {
      if (state.pendingAction || deriveUpdateButtons(state).inFlight) void pollProgress();
    }, 1000);
    render();
    void refresh();
  }

  function stop() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  return { root, refresh, start, stop };
}

export function createUpdateDialog({ rpc, toast, getHello, modal }) {
  let overlay = null;
  let activeView = null;

  function close() {
    if (activeView) {
      activeView.stop();
      activeView = null;
    }
    if (overlay) {
      const box = overlay;
      overlay = null;
      box.close();
    }
  }

  function open() {
    close();
    const view = createUpdateView({ rpc, toast, getHello, onClose: () => close() });
    activeView = view;
    const box = modal("版本与更新中心", [view.root], {
      className: "wide update-center-dialog",
      onclose: () => {
        if (overlay === box) {
          overlay = null;
          view.stop();
          activeView = null;
        }
      },
    });
    overlay = box;
    view.start();
  }

  function refresh() {
    return activeView?.refresh();
  }

  return { open, close, refresh };
}
