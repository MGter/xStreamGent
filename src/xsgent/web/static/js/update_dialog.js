// 0046 版本与更新中心：右侧抽屉 + 右栏同源细线网格（.ov-box 体系）三渠道选择栏、本地版本切换与折叠网络代理。

import { h, icon } from "./util.js";
import {
  DEV_CHECK_SOURCE_OPTIONS,
  buildDevBranchOptions,
  buildInstallOperationId,
  createInitialUpdateState,
  deriveUpdateButtons,
  formatDevCheckSourceLabel,
  formatInstallModeSummary,
  formatProxySummary,
  formatUpdatePhaseLabel,
  normalizeDevBranch,
  normalizeDevCheckSource,
  reduceUpdateAction,
} from "./update_state.js";

const PROXY_STORAGE_KEY = "xsgent.update.proxyUrl";
const DEV_CHECK_SOURCE_STORAGE_KEY = "xsgent.update.devCheckSource";
const DEV_BRANCH_STORAGE_KEY = "xsgent.update.devBranch";

const CHANNEL_DEFS = Object.freeze([
  {
    id: "stable",
    label: "稳定版",
    caption: "Stable",
    iconName: "shield",
    tagline: "离线 Ed25519 验签 · 默认推荐",
  },
  {
    id: "preview",
    label: "预览版",
    caption: "Preview",
    iconName: "sparkles",
    tagline: "手动签名预发布 · 独立序列",
  },
  {
    id: "source",
    label: "源码版",
    caption: "Source",
    iconName: "branch",
    tagline: "官方 master 提交 · 未经发版验证",
  },
]);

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

function readSavedDevCheckSource() {
  try {
    return typeof localStorage !== "undefined"
      ? normalizeDevCheckSource(localStorage.getItem(DEV_CHECK_SOURCE_STORAGE_KEY))
      : "github_api";
  } catch {
    return "github_api";
  }
}

function saveDevCheckSource(value) {
  try {
    if (typeof localStorage === "undefined") return;
    localStorage.setItem(DEV_CHECK_SOURCE_STORAGE_KEY, normalizeDevCheckSource(value));
  } catch {
    // 忽略私密模式存储限制
  }
}

function readSavedDevBranch() {
  try {
    return typeof localStorage !== "undefined"
      ? normalizeDevBranch(localStorage.getItem(DEV_BRANCH_STORAGE_KEY))
      : "master";
  } catch {
    return "master";
  }
}

function saveDevBranch(value) {
  try {
    if (typeof localStorage === "undefined") return;
    localStorage.setItem(DEV_BRANCH_STORAGE_KEY, normalizeDevBranch(value));
  } catch {
    // 忽略私密模式存储限制
  }
}

function channelLabel(channel) {
  if (channel === "preview") return "预览版";
  if (channel === "dev" || channel === "source") return "源码版";
  return "稳定版";
}

function channelTone(channel) {
  if (channel === "preview") return "preview";
  if (channel === "dev" || channel === "source") return "dev";
  return "stable";
}

function formatTimestamp(raw) {
  if (!raw) return "";
  return String(raw).replace("T", " ").replace(/\.000Z$/, " UTC").replace(/Z$/, " UTC");
}

function kvRow(label, value, { mono = false, tone = "" } = {}) {
  const valCls = ["upd-kv-val", mono ? "is-mono" : "", tone ? `is-${tone}` : ""].filter(Boolean).join(".");
  return h(
    "div.upd-kv-row",
    {},
    h("span.upd-kv-key", {}, label),
    h(`span.${valCls}`, {}, value),
  );
}

export function createUpdateView({ rpc, toast, getHello, onClose = null } = {}) {
  let state = createInitialUpdateState(getHello?.());
  let activeChannel = "stable"; // "stable" | "preview" | "source"
  let devOptIn = false; // 源码渠道默认关闭
  let proxyInput = readSavedProxyUrl();
  let proxyExpanded = Boolean(proxyInput);
  let devCheckSource = readSavedDevCheckSource();
  let selectedDevBranch = readSavedDevBranch();
  let pendingSwitch = null; // { dir, version, tag, switchSafe, allowIncompatible }
  let pollTimer = null;
  let polling = false;

  const root = h("div.update-view", { "aria-label": "版本与更新中心" });

  function currentProxyUrl() {
    return String(proxyInput || "").trim();
  }

  function renderStatusStrip() {
    const modeInfo = formatInstallModeSummary(state.installMode, state.gitDev);
    const verPrimary = state.currentVersion ? `v${state.currentVersion}` : "未知";
    const verSub = [
      channelLabel(state.currentChannel),
      state.currentBranch || "",
      state.currentCommit ? `@${state.currentCommit.slice(0, 7)}` : "",
    ]
      .filter(Boolean)
      .join(" · ");

    const phaseLabel = formatUpdatePhaseLabel(state.state);
    const phaseSub = state.cancelRequested
      ? "已请求取消，等待安全停止"
      : state.maintenanceActive
      ? "维护只读模式"
      : state.updateAvailable && state.candidate?.version
        ? `可升至 v${state.candidate.version}`
        : state.previewUpdateAvailable && state.previewCandidate?.tag
          ? `预览可用 ${state.previewCandidate.tag}`
          : state.loading
            ? "同步状态中…"
            : "状态已就绪";

    return h(
      "div.upd-box.upd-status-grid",
      {},
      h(
        "div.upd-status-cell",
        {},
        h("span.upd-status-label", {}, "当前版本"),
        h("strong.upd-status-value.is-mono", {}, verPrimary),
        h("span.upd-status-sub", {}, verSub),
      ),
      h(
        "div.upd-status-cell",
        {},
        h("span.upd-status-label", {}, "安装模式"),
        h("strong.upd-status-value", {}, modeInfo.title),
        h("span.upd-status-sub", {}, modeInfo.sub),
      ),
      h(
        "div.upd-status-cell",
        {},
        h("span.upd-status-label", {}, "更新状态"),
        h(
          "strong.upd-status-value" + (state.updateAvailable ? ".is-accent" : ""),
          {},
          phaseLabel,
        ),
        h("span.upd-status-sub", {}, phaseSub),
      ),
    );
  }

  function renderNotices() {
    const notices = [];
    if (state.maintenanceActive) {
      notices.push(
        h("div.upd-notice.is-info", {}, "服务当前处于更新维护/只读健康模式，探活通过后将自动恢复可写。"),
      );
    }
    if (!state.canMutate && state.mutationBlockedReason && activeChannel !== "source") {
      notices.push(h("div.upd-notice.is-info", {}, state.mutationBlockedReason));
    }
    if (state.hasPrevious && !state.rollbackSafe) {
      notices.push(
        h("div.upd-notice.is-warn", {}, "上一版本未声明数据兼容，需在本地版本列表中确认风险后切换。"),
      );
    }
    if (state.error) {
      notices.push(h("div.upd-notice.is-error", {}, state.error));
    } else if (state.lastError?.message) {
      notices.push(h("div.upd-notice.is-error", {}, state.lastError.message));
    }
    return notices;
  }

  function renderChannelBar() {
    const tabs = CHANNEL_DEFS.map((ch, index) => {
      const isActive = activeChannel === ch.id;
      const isCurrentRunning =
        (ch.id === "stable" && state.currentChannel === "stable") ||
        (ch.id === "preview" && state.currentChannel === "preview") ||
        (ch.id === "source" && (state.currentChannel === "dev" || state.currentChannel === "source"));

      return h(
        "button.upd-channel-option" + (isActive ? ".is-active" : ""),
        {
          type: "button",
          role: "tab",
          id: `upd-tab-${ch.id}`,
          tabIndex: isActive ? 0 : -1,
          "aria-selected": isActive ? "true" : "false",
          "aria-controls": "upd-channel-panel",
          onclick: () => {
            if (activeChannel === ch.id) return;
            activeChannel = ch.id;
            render();
          },
          onkeydown: (ev) => {
            let nextIdx = -1;
            if (ev.key === "ArrowRight") nextIdx = (index + 1) % CHANNEL_DEFS.length;
            else if (ev.key === "ArrowLeft") nextIdx = (index - 1 + CHANNEL_DEFS.length) % CHANNEL_DEFS.length;
            else if (ev.key === "Home") nextIdx = 0;
            else if (ev.key === "End") nextIdx = CHANNEL_DEFS.length - 1;
            if (nextIdx === -1) return;
            ev.preventDefault();
            activeChannel = CHANNEL_DEFS[nextIdx].id;
            render();
            root.querySelector(`#upd-tab-${activeChannel}`)?.focus();
          },
        },
        h(
          "span.upd-channel-top",
          {},
          icon(ch.iconName),
          h("span.upd-channel-name", {}, ch.label),
        ),
        h(
          "span.upd-channel-meta",
          {},
          isCurrentRunning ? `${ch.caption} · 当前` : ch.caption,
        ),
      );
    });

    return h("div.upd-channel-bar", { role: "tablist", "aria-label": "更新渠道" }, ...tabs);
  }

  function renderStableDetail(buttons) {
    const rows = [];
    if (state.candidate?.version) {
      rows.push(
        kvRow(
          "候选正式版",
          `v${state.candidate.version}${state.candidate.tag ? ` (${state.candidate.tag})` : ""}`,
          { mono: true, tone: "accent" },
        ),
      );
      rows.push(
        kvRow(
          "签章状态",
          state.candidate.verified ? "已通过离线 Ed25519 验签" : "仅查询发布元数据，尚未验签",
          { tone: state.candidate.verified ? "ok" : "" },
        ),
      );
      if (state.candidate.publishedAt) {
        rows.push(kvRow("发布时间", formatTimestamp(state.candidate.publishedAt), { mono: true }));
      }
    } else if (state.releaseFound === false) {
      rows.push(kvRow("正式版状态", "尚未找到正式 GitHub Release"));
    } else {
      rows.push(kvRow("正式版状态", "尚未检查，点击下方按钮查询最新签名 Release"));
    }

    const actions = h(
      "div.upd-box-actions",
      {},
      h(
        "button.upd-btn",
        {
          type: "button",
          disabled: !buttons.canCheck,
          onclick: () => void runCheck("stable"),
        },
        icon("refresh"),
        h("span", {}, state.loading ? "检查中…" : "检查正式版"),
      ),
      h(
        "button.upd-btn.primary",
        {
          type: "button",
          disabled: !buttons.canInstall,
          onclick: () => void runInstall("stable"),
        },
        icon("download"),
        h("span", {}, state.busy ? "提交中…" : "安装更新并重启"),
      ),
      buttons.canRollback || state.hasPrevious
        ? h(
            "button.upd-btn",
            {
              type: "button",
              disabled: !buttons.canRollback,
              onclick: () => void runRollback(),
            },
            h("span", {}, "回滚上一版本"),
          )
        : null,
    );

    return h("div.upd-channel-body", {}, h("div.upd-kv-list", {}, ...rows), actions);
  }

  function renderPreviewDetail(buttons) {
    const pCand = state.previewCandidate;
    const rows = [
      kvRow(
        "监督器支持",
        state.supportsChannels ? "支持三渠道原子切换" : "需先按正式签名发行说明刷新固定 bootstrap",
      ),
      kvRow("发布规则", "CI 通过的手动签名预览包，支持离线验签与事务回滚"),
    ];
    if (pCand?.tag) {
      rows.push(
        kvRow("最新预览包", `${pCand.tag}${pCand.shortCommit ? ` (${pCand.shortCommit})` : ""}`, {
          mono: true,
          tone: "accent",
        }),
      );
      rows.push(
        kvRow(
          "签章状态",
          pCand.verified ? "已通过离线 Ed25519 验签（channel=preview）" : "仅查询预发布元数据，尚未验签",
          { tone: pCand.verified ? "ok" : "" },
        ),
      );
      if (pCand.publishedAt) {
        rows.push(kvRow("构建时间", formatTimestamp(pCand.publishedAt), { mono: true }));
      }
    } else if (state.previewReleaseFound === false) {
      rows.push(kvRow("预览包状态", "尚未找到已发布的签名预览包"));
    } else {
      rows.push(kvRow("预览包状态", "尚未检查，点击下方按钮查询最新签名 Preview"));
    }

    const actions = h(
      "div.upd-box-actions",
      {},
      h(
        "button.upd-btn",
        {
          type: "button",
          disabled: !buttons.canCheck,
          onclick: () => void runCheck("preview"),
        },
        icon("refresh"),
        h("span", {}, state.loading ? "检查中…" : "检查预览版"),
      ),
      h(
        "button.upd-btn.primary",
        {
          type: "button",
          disabled: !buttons.canPreviewInstall,
          onclick: () => void runInstall("preview"),
        },
        icon("download"),
        h("span", {}, state.busy ? "提交中…" : "安装预览版并重启"),
      ),
    );

    return h("div.upd-channel-body", {}, h("div.upd-kv-list", {}, ...rows), actions);
  }

  function renderSourceDetail(buttons) {
    const isManaged = state.installMode === "managed";
    const gitDev = state.gitDev;
    const devCand = state.devCandidate;

    const optInRow = h(
      "label.upd-switch-row" + (devOptIn ? ".is-enabled" : ""),
      {},
      h(
        "div.upd-switch-copy",
        {},
        h("span.upd-switch-title", {}, "启用源码开发版部署"),
        h(
          "span.upd-switch-desc",
          {},
          "部署所选官方分支提交，未经签名验证，启动后数据可能无法回滚。",
        ),
      ),
      h("input.upd-switch-input", {
        type: "checkbox",
        checked: devOptIn,
        "aria-label": "启用源码开发版部署",
        onchange: (ev) => {
          devOptIn = Boolean(ev.target.checked);
          render();
        },
      }),
      h("span.upd-switch-track", { "aria-hidden": "true" }),
    );

    const blocks = [optInRow];

    const controlsDisabled = Boolean(state.loading || state.busy || buttons.inFlight);

    const sourceSelectRow = h(
      "div.upd-kv-row.upd-kv-control-row",
      {},
      h("span.upd-kv-key", {}, "检查途径"),
      h(
        "div.upd-seg-group",
        { role: "group", "aria-label": "源码分支检查途径" },
        ...DEV_CHECK_SOURCE_OPTIONS.map((opt) => {
          const active = devCheckSource === opt.value;
          const shortLabel = opt.value === "git_ls_remote" ? "git ls-remote" : "GitHub API";
          return h(
            "button.upd-seg-btn" + (active ? ".is-active" : ""),
            {
              type: "button",
              "aria-pressed": active ? "true" : "false",
              title: opt.label,
              disabled: controlsDisabled,
              onclick: () => {
                if (devCheckSource === opt.value) return;
                devCheckSource = normalizeDevCheckSource(opt.value);
                saveDevCheckSource(devCheckSource);
                render();
              },
            },
            shortLabel,
          );
        }),
      ),
    );

    const branchOptions = buildDevBranchOptions(
      state.devBranches,
      selectedDevBranch,
      devCand?.branch || gitDev?.targetBranch || "",
    );
    const branchSelect = h(
      "select.upd-select.upd-branch-select",
      {
        id: "upd-dev-branch",
        "aria-label": "目标分支",
        disabled: controlsDisabled,
        onchange: (ev) => {
          selectedDevBranch = normalizeDevBranch(ev.target.value);
          saveDevBranch(selectedDevBranch);
          render();
        },
      },
      ...branchOptions.map((opt) =>
        h(
          "option",
          { value: opt.name, selected: selectedDevBranch === opt.name },
          opt.shortSha ? `${opt.name} (${opt.shortSha})` : opt.name,
        ),
      ),
    );
    branchSelect.value = selectedDevBranch;

    const branchSelectRow = h(
      "div.upd-kv-row.upd-kv-control-row",
      {},
      h("label.upd-kv-key", { for: "upd-dev-branch" }, "目标分支"),
      h(
        "div.upd-branch-controls",
        {},
        branchSelect,
        h(
          "button.upd-btn.is-compact",
          {
            type: "button",
            disabled: !buttons.canDevBranches,
            onclick: () => void runDevBranches(),
          },
          state.loading ? "查询中…" : "查询分支",
        ),
      ),
    );

    if (isManaged) {
      const candBranch = devCand?.branch || "master";
      const latestText = devCand?.sha
        ? devCand.message
          ? `[${candBranch}] ${devCand.shortSha || devCand.sha.slice(0, 7)} — ${devCand.message}`
          : devCand.source === "git_ls_remote"
            ? `[${candBranch}] ${devCand.shortSha || devCand.sha.slice(0, 7)}（via git ls-remote，无提交说明）`
            : `[${candBranch}] ${devCand.shortSha || devCand.sha.slice(0, 7)} — (无提交信息)`
        : "尚未检查";
      const supervisorSupportText = state.supportsDevBranches
        ? "支持多分支独立目录部署"
        : state.supportsChannels
          ? "支持三渠道部署（其他分支需刷新 bootstrap）"
          : "需先按正式签名发行说明刷新固定 bootstrap";
      const rows = [
        kvRow("监督器支持", supervisorSupportText),
        kvRow("部署目录", "versions/dev-<sha>（锁定依赖，启动失败恢复原程序）", { mono: false }),
        sourceSelectRow,
        branchSelectRow,
        kvRow("已检快照", latestText, { mono: Boolean(devCand?.sha) }),
      ];
      if (devCand?.source) {
        rows.push(kvRow("查询来源", formatDevCheckSourceLabel(devCand.source), { mono: true }));
      }
      if (devCand?.committedAt) {
        rows.push(kvRow("提交时间", formatTimestamp(devCand.committedAt), { mono: true }));
      }
      blocks.push(h("div.upd-kv-list", {}, ...rows));
      if (devCand?.sha && candBranch !== selectedDevBranch) {
        blocks.push(
          h(
            "div.upd-inline-note",
            {},
            `当前已检快照来自 ${candBranch}；请先点击下方「检查提交」获取 ${selectedDevBranch} 最新 SHA 后再部署。`,
          ),
        );
      }
      if (selectedDevBranch !== "master" && !state.supportsDevBranches) {
        blocks.push(
          h(
            "div.upd-inline-note.is-warn",
            {},
            `当前固定 supervisor 仅支持部署 master 分支，暂不支持部署 ${selectedDevBranch}；请先按正式签名版本说明刷新 bootstrap。`,
          ),
        );
      }
    } else if (gitDev?.available) {
      const targetBranch = gitDev.targetBranch || selectedDevBranch;
      const rows = [
        kvRow("同步方式", "源码工作树仅检查；停止服务后手动 git pull --ff-only 与 uv sync --locked"),
        sourceSelectRow,
        branchSelectRow,
        kvRow("当前提交", `${gitDev.branch || "HEAD"} @ ${gitDev.commit || "未知"}`, { mono: true }),
        kvRow(
          `远端 ${targetBranch}`,
          gitDev.remoteCommit ? gitDev.remoteCommit.slice(0, 12) : "尚未检查",
          { mono: true },
        ),
        kvRow("工作区状态", gitDev.dirty ? "存在未提交改动（禁止覆盖）" : "干净（可快进同步）", {
          tone: gitDev.dirty ? "warn" : "ok",
        }),
        kvRow(
          "同步状态",
          typeof gitDev.behindCount === "number"
            ? gitDev.behindCount === 0
              ? "已是最新"
              : `落后 ${gitDev.behindCount} 个提交`
            : "点击下方检查获取",
        ),
      ];
      blocks.push(h("div.upd-kv-list", {}, ...rows));
      if (gitDev.blockedReason) {
        blocks.push(h("div.upd-inline-note.is-warn", {}, gitDev.blockedReason));
      }
      if (Array.isArray(gitDev.recentCommits) && gitDev.recentCommits.length) {
        blocks.push(
          h(
            "div.upd-commits-block",
            {},
            h("div.upd-commits-head", {}, `待同步提交（${gitDev.recentCommits.length}）`),
            h(
              "ul.upd-commits-list",
              {},
              ...gitDev.recentCommits.map((c) =>
                h("li", {}, h("code", {}, c.sha), h("span", {}, c.message || "")),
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
        blocks.push(h("div.upd-inline-note", {}, msg));
      }
    } else {
      blocks.push(
        h(
          "div.upd-inline-note",
          {},
          gitDev?.blockedReason || "当前环境既不是受管安装，也不是 Git 源码仓库，无法使用源码渠道。",
        ),
      );
    }

    const actionButtons = [
      h(
        "button.upd-btn",
        {
          type: "button",
          disabled: !buttons.canDevCheck,
          onclick: () => void runDevCheck(),
        },
        icon("refresh"),
        h("span", {}, state.loading ? "检查中…" : `检查 ${selectedDevBranch} 提交`),
      ),
    ];

    if (isManaged) {
      actionButtons.push(
        h(
          "button.upd-btn.primary",
          {
            type: "button",
            disabled: !devOptIn || !buttons.canDevInstall,
            onclick: () => void runDevInstall(),
          },
          icon("download"),
          h("span", {}, state.busy ? "提交中…" : "部署源码版并重启"),
        ),
      );
    }

    blocks.push(h("div.upd-box-actions", {}, ...actionButtons));
    return h("div.upd-channel-body", {}, ...blocks);
  }

  function renderChannelSection(buttons) {
    const activeDef = CHANNEL_DEFS.find((item) => item.id === activeChannel) || CHANNEL_DEFS[0];
    const panelBody =
      activeChannel === "stable"
        ? renderStableDetail(buttons)
        : activeChannel === "preview"
          ? renderPreviewDetail(buttons)
          : renderSourceDetail(buttons);

    return h(
      "section.upd-group",
      { "aria-label": "更新渠道" },
      h(
        "div.upd-heading",
        {},
        h("span.upd-heading-title", {}, icon("layers"), h("span", {}, "更新渠道")),
        h("span.upd-heading-meta", {}, activeDef.tagline),
      ),
      h(
        "div.upd-box.upd-channel-box",
        {},
        renderChannelBar(),
        h(
          "div.upd-channel-panel",
          {
            id: "upd-channel-panel",
            role: "tabpanel",
            "aria-labelledby": `upd-tab-${activeChannel}`,
          },
          panelBody,
        ),
      ),
    );
  }

  function renderLocalVersionsSection(buttons) {
    const versions = Array.isArray(state.installedVersions) ? state.installedVersions : [];
    const rows = versions.length
      ? versions.map((item) => {
          const metaParts = [];
          if (item.isCurrent) metaParts.push({ text: "当前运行", tone: "primary" });
          if (item.isPrevious) metaParts.push({ text: "上一版本", tone: "" });
          metaParts.push({ text: channelLabel(item.channel), tone: channelTone(item.channel) });
          if (!item.isCurrent && item.switchSafe === false) {
            metaParts.push({ text: "降级需确认", tone: "warn" });
          }

          const metaNodes = [];
          metaParts.forEach((part, idx) => {
            if (idx > 0) metaNodes.push(h("span.upd-meta-sep", { "aria-hidden": "true" }, "·"));
            metaNodes.push(
              h("span.upd-ver-tag" + (part.tone ? `.is-${part.tone}` : ""), {}, part.text),
            );
          });

          const subParts = [item.dir];
          if (item.branch) subParts.push(item.branch);
          if (item.commit) subParts.push(item.commit);
          if (item.installedAt) subParts.push(formatTimestamp(item.installedAt));

          const actionEl = item.isCurrent
            ? h("span.upd-ver-running", {}, "运行中")
            : h(
                "button.upd-btn.is-compact",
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
            "div.upd-ver-row" + (item.isCurrent ? ".is-current" : ""),
            {},
            h(
              "div.upd-ver-info",
              {},
              h(
                "div.upd-ver-head",
                {},
                h("strong.upd-ver-name", {}, item.tag || `v${item.version}`),
                h("span.upd-ver-meta", {}, ...metaNodes),
              ),
              h("div.upd-ver-sub", {}, subParts.join(" · ")),
            ),
            actionEl,
          );
        })
      : [
          h(
            "div.upd-empty",
            {},
            state.installMode === "managed"
              ? "受管目录下暂无可切换的本地版本记录。"
              : "当前不是受管安装模式，仅受管安装支持本地多版本原子切换。",
          ),
        ];

    const confirmBlock = pendingSwitch
      ? (() => {
          const needsRiskCheck = !pendingSwitch.switchSafe;
          return h(
            "div.upd-confirm-bar",
            {},
            h(
              "p.upd-confirm-copy",
              {},
              `确认切换到 ${pendingSwitch.tag || `v${pendingSwitch.version}`}（${pendingSwitch.dir}）并重启服务？切换前会排空活跃任务，探活失败将自动回滚。`,
            ),
            needsRiskCheck
              ? h(
                  "label.upd-check-row",
                  {},
                  h("input", {
                    type: "checkbox",
                    checked: pendingSwitch.allowIncompatible,
                    onchange: (ev) => {
                      pendingSwitch = {
                        ...pendingSwitch,
                        allowIncompatible: Boolean(ev.target.checked),
                      };
                      render();
                    },
                  }),
                  h("span", {}, "我了解降级到未声明数据兼容的版本可能存在风险，仍要切换"),
                )
              : null,
            h(
              "div.upd-confirm-actions",
              {},
              h(
                "button.upd-btn.is-compact",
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
                "button.upd-btn.primary.is-compact",
                {
                  type: "button",
                  disabled: !buttons.canSwitch || (needsRiskCheck && !pendingSwitch.allowIncompatible),
                  onclick: () => void runSwitch(pendingSwitch),
                },
                state.busy ? "提交中…" : "确认切换并重启",
              ),
            ),
          );
        })()
      : null;

    return h(
      "section.upd-group",
      { "aria-label": "本地已安装版本" },
      h(
        "div.upd-heading",
        {},
        h("span.upd-heading-title", {}, icon("archive"), h("span", {}, "本地已安装版本")),
        h("span.upd-heading-count", {}, String(versions.length)),
      ),
      h("div.upd-box.upd-versions-box", {}, ...rows, confirmBlock),
    );
  }

  function renderProxySection(busyOrLocked) {
    const proxySummary = formatProxySummary(proxyInput);
    const toggleBtn = h(
      "button.upd-heading-toggle",
      {
        type: "button",
        "aria-expanded": proxyExpanded ? "true" : "false",
        onclick: () => {
          proxyExpanded = !proxyExpanded;
          render();
        },
      },
      h("span.upd-heading-chevron", { "aria-hidden": "true" }, icon("chevron")),
      h("span", {}, "网络代理"),
    );

    const proxyBox = proxyExpanded
      ? h(
          "div.upd-box.upd-proxy-box",
          {},
          h(
            "div.upd-proxy-row",
            {},
            h("input.upd-proxy-input", {
              type: "url",
              value: proxyInput,
              disabled: busyOrLocked,
              placeholder: "http://127.0.0.1:7890",
              "aria-label": "更新代理 URL",
              oninput: (ev) => {
                proxyInput = ev.target.value;
                saveProxyUrl(proxyInput);
                const clearBtn = root.querySelector(".upd-proxy-clear");
                if (clearBtn) clearBtn.disabled = busyOrLocked || !proxyInput;
                const summaryEl = root.querySelector(".upd-proxy-summary");
                if (summaryEl) summaryEl.textContent = formatProxySummary(proxyInput);
              },
            }),
            h(
              "button.upd-btn.upd-proxy-clear",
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
            "div.upd-proxy-hint",
            {},
            "仅支持无凭据回环地址（127.0.0.1 或 [::1]），用于手动检查、下载和依赖安装；留空使用宿主默认网络。",
          ),
        )
      : null;

    return h(
      "section.upd-group" + (proxyExpanded ? "" : ".is-collapsed"),
      { "aria-label": "网络代理" },
      h(
        "div.upd-heading.is-collapsible",
        {},
        toggleBtn,
        h("span.upd-heading-meta.upd-proxy-summary" + (proxyInput ? ".is-mono" : ""), {}, proxySummary),
      ),
      proxyBox,
    );
  }

  function renderFooter() {
    const updatedHint = state.updatedAt
      ? `同步于 ${formatTimestamp(state.updatedAt)}`
      : state.loading
        ? "正在查询更新状态…"
        : "点击刷新可重新检测状态";

    const actions = [
      h(
        "button.upd-btn.is-compact",
        {
          type: "button",
          disabled: state.loading || state.busy,
          onclick: () => void refresh(),
        },
        icon("refresh"),
        h("span", {}, state.loading ? "刷新中…" : "刷新状态"),
      ),
    ];
    if (deriveUpdateButtons(state).canCancel || state.cancelRequested) {
      actions.unshift(h("button.upd-btn.is-compact", {
        type: "button",
        disabled: !deriveUpdateButtons(state).canCancel,
        onclick: () => void runCancel(),
      }, state.cancelRequested ? "取消处理中…" : "取消更新"));
    }
    if (onClose) {
      actions.push(
        h(
          "button.upd-btn.is-compact",
          {
            type: "button",
            onclick: () => onClose(),
          },
          "关闭",
        ),
      );
    }

    return h(
      "div.upd-drawer-footer",
      {},
      h("span.upd-footer-meta", {}, updatedHint),
      h("div.upd-footer-actions", {}, ...actions),
    );
  }

  function render() {
    const buttons = deriveUpdateButtons(state, selectedDevBranch);
    const busyOrLocked = Boolean(state.loading || state.busy || buttons.inFlight);

    const scrollBody = h(
      "div.upd-scroll",
      {},
      renderStatusStrip(),
      ...renderNotices(),
      renderChannelSection(buttons),
      renderLocalVersionsSection(buttons),
      renderProxySection(busyOrLocked),
    );

    root.replaceChildren(scrollBody, renderFooter());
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
        proxyExpanded = true;
      }
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runCancel() {
    if (!deriveUpdateButtons(state).canCancel) return;
    const args = { expectedRevision: state.stateRevision, operationId: state.operationId };
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.cancel", args);
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.("已提交取消请求，请等待安全停止", "info");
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

  async function runDevBranches() {
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.dev_branches", {
        proxyUrl: currentProxyUrl(),
        source: devCheckSource,
      });
      state = reduceUpdateAction(state, { type: "dev_branches", payload: data });
      const names = state.devBranches.map((item) => item.name);
      if (names.length && !names.includes(selectedDevBranch)) {
        selectedDevBranch = normalizeDevBranch(data?.defaultBranch || names[0]);
        saveDevBranch(selectedDevBranch);
      }
      toast?.(
        names.length
          ? `已查询到 ${names.length} 个远端分支（${formatDevCheckSourceLabel(data?.source || devCheckSource)}）`
          : "未查询到可用远端分支",
        "info",
      );
    } catch (err) {
      state = reduceUpdateAction(state, { type: "error", message: err?.message || String(err) });
    }
    render();
  }

  async function runDevCheck() {
    const targetBranch = normalizeDevBranch(selectedDevBranch);
    state = reduceUpdateAction(state, { type: "begin_loading" });
    render();
    try {
      const data = await rpc("update.dev_check", {
        branch: targetBranch,
        proxyUrl: currentProxyUrl(),
        source: devCheckSource,
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      if (state.installMode === "managed" && state.devCandidate?.shortSha) {
        toast?.(
          `${state.devCandidate.branch || targetBranch} 最新提交：${state.devCandidate.shortSha}`,
          "info",
        );
      } else if (typeof state.gitDev?.behindCount === "number") {
        toast?.(
          state.gitDev.behindCount > 0
            ? `发现 ${state.gitDev.behindCount} 个新提交`
            : `当前 ${targetBranch} 已是最新`,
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
    const targetBranch = normalizeDevBranch(state.devCandidate.branch || selectedDevBranch);
    state = reduceUpdateAction(state, { type: "begin_busy" });
    render();
    try {
      const data = await rpc("update.dev_install", {
        targetSha: state.devCandidate.sha,
        branch: targetBranch,
        expectedRevision: state.stateRevision,
        operationId: buildInstallOperationId(),
        allowUnverifiedDev: true,
        proxyUrl: currentProxyUrl(),
      });
      state = reduceUpdateAction(state, { type: "status", payload: data });
      toast?.(
        `已提交源码版 ${targetBranch} @ ${state.devCandidate.shortSha || ""} 独立目录部署，排空后将重启`,
        "info",
      );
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
    const box = modal("版本与更新", [view.root], {
      className: "update-center-dialog update-drawer",
      dismiss: true,
      draggable: false,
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
