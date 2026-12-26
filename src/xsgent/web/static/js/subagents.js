// 子代理实时可视化面板：融合（拓扑 + 卡片，默认）、卡片流（Swarm）、指挥台（DSH）、分支树（Tree）。
// 支持就地增量更新、实时计时、工具轨迹、内联展开内部调用轮询及放大弹窗查看。
import { api, state } from "./api.js";
import { itemNode } from "./chat.js";
import { modal } from "./dialogs.js";
import { $, formatElapsed, h, icon, iconButton, store } from "./util.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const MODES = [
  ["hybrid", "融合"],
  ["swarm", "卡片"],
  ["dsh", "指挥台"],
  ["tree", "分支树"],
];
const VALID_MODES = new Set(MODES.map(([id]) => id));
const STORE_MODE_KEY = "subagent-view-mode";
const TRACE_POLL_MS = 700;
const MODAL_POLL_MS = 500;
const MAX_RECENT_TOOLS = 6;
const TREE_DEBOUNCE_MS = 300;
const TREE_SHOW_CLOSED_KEY = "subagent-tree-show-closed";

export const TREE_ROW_H = 28;
export const TREE_LANE_W = 20;
const TREE_PAD_X = 14;
const TREE_PAD_Y = 10;
const TREE_LOOP_OFFSET = 4;

const TREE_REASON_TEXT = {
  not_git_repo: "当前工作区不是 git 仓库，无法显示分支树",
  git_unavailable: "未找到 git 命令，无法显示分支树",
  remote_unsupported: "远程工作区暂不支持 worktree 分支树",
  empty_repo: "当前仓库尚无提交，无法显示分支树",
  rpc_failed: "分支树加载失败",
  invalid_response: "分支树数据无效",
};

const BRANCH_STATE_LABELS = {
  active: "运行中",
  committed: "待应用",
  merging: "合并中",
  conflict: "冲突",
  broken: "异常",
  merged: "已汇入",
  discarded: "已丢弃",
  creating: "创建中",
};

const BRANCH_STATE_COLORS = {
  active: "var(--primary)",
  committed: "var(--yellow)",
  merging: "var(--accent)",
  merged: "var(--green)",
  conflict: "var(--red)",
  broken: "var(--red)",
  discarded: "var(--dim)",
};

const STATUS_LABELS = {
  running: "运行中",
  completed: "已完成",
  failed: "失败",
  timeout: "超时",
  cancelled: "已取消",
};

const PHASE_LABELS = {
  thinking: "思考中",
  responding: "输出中",
  reading: "读取中",
  searching: "检索中",
  editing: "编辑中",
  executing: "执行中",
  verifying: "校验中",
  delegating: "委派中",
  compacting: "压缩中",
  waiting: "等待中",
  awaiting_approval: "待审批",
  awaiting_user: "等待回答",
  done: "已完成",
  error: "异常",
};

const KNOWN_PHASE_KINDS = new Set(Object.keys(PHASE_LABELS));

/** 每个容器实例独立维护状态，容器被回收时自动释放。 */
const controllers = new WeakMap();

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(key, String(value));
  }
  return node;
}

/** token 数格式化成紧凑短文本：356 → 356，8200 → 8.2k（与 chat.js / status.py 一致）。 */
function formatTokens(count) {
  const value = Math.max(0, Number(count) || 0);
  if (value < 1000) return String(Math.round(value));
  let scaled = value;
  for (const unit of ["k", "m", "b", "t"]) {
    scaled /= 1000;
    const rounded = Math.round(scaled * 10) / 10;
    if (rounded < 1000 || unit === "t") return `${String(rounded).replace(/\.0$/, "")}${unit}`;
  }
  return String(value);
}

function finiteOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

function countOrZero(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0;
}

function inferPhaseKind(raw, status, phase, stateText, detail) {
  if (raw && KNOWN_PHASE_KINDS.has(raw)) return raw;
  if (status === "completed") return "done";
  if (status === "failed" || status === "timeout" || status === "cancelled") return "error";
  if (stateText.includes("审批")) return "awaiting_approval";
  if (stateText.includes("回答")) return "awaiting_user";
  if (phase === "thinking" || stateText.includes("思考")) return "thinking";
  if (phase === "responding" || stateText.includes("输出") || stateText.includes("回复")) return "responding";
  if (phase === "tool_running" || status === "running") {
    const probe = `${detail} ${stateText}`.toLowerCase();
    if (/\b(read_file|read|cat|view)\b/.test(probe)) return "reading";
    if (/\b(grep|glob|search|find|list|rg)\b/.test(probe)) return "searching";
    if (/\b(edit|write|patch|replace)\b/.test(probe)) return "editing";
    if (/\b(subagent|swarm|delegate)\b/.test(probe)) return "delegating";
    if (/\bsleep\b/.test(probe)) return "waiting";
    if (/\b(test|pytest|ruff|pyright|lint|check|verify)\b/.test(probe)) return "verifying";
    return "executing";
  }
  return "done";
}

function normalizeStatus(raw) {
  const val = String(raw ?? "").toLowerCase();
  return STATUS_LABELS[val] ? val : "";
}

function normalizeRecentTools(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const name = String(item.name ?? "").trim();
    if (!name) continue;
    const st = String(item.status ?? "success").toLowerCase();
    out.push({
      name,
      args: String(item.args ?? ""),
      status: st === "running" || st === "error" ? st : "success",
    });
  }
  return out.slice(-MAX_RECENT_TOOLS);
}

/** 防御性规整后端 _subagent_rows，兼容旧快照或缺省字段。 */
function normalizeRow(raw) {
  const id = String(raw?.id ?? "");
  const status = normalizeStatus(raw?.status);
  const stateText = String(raw?.state ?? "") || STATUS_LABELS[status] || "";
  const phase = String(raw?.phase ?? "");
  const detail = String(raw?.detail ?? "");
  const elapsed = finiteOrNull(raw?.elapsed);
  const duration = finiteOrNull(raw?.duration);
  const tokens = countOrZero(raw?.tokens);
  const label = String(raw?.label ?? "").trim() || (id ? id.slice(-8) : "subagent");
  return {
    id,
    parentId: String(raw?.parentId ?? ""),
    depth: countOrZero(raw?.depth),
    status,
    state: stateText,
    label,
    description: String(raw?.description ?? ""),
    role: String(raw?.role ?? ""),
    phase,
    phaseKind: inferPhaseKind(String(raw?.phaseKind ?? ""), status, phase, stateText, detail),
    detail,
    model: String(raw?.model ?? ""),
    effort: String(raw?.effort ?? ""),
    worktree_id: String(raw?.worktree_id ?? ""),
    worktree_state: String(raw?.worktree_state ?? ""),
    task_id: String(raw?.task_id ?? ""),
    stale: Boolean(raw?.stale),
    staleReason: String(raw?.stale_reason ?? ""),
    signalsEmitted: countOrZero(raw?.signals_emitted),
    signalsReceived: countOrZero(raw?.signals_received),
    contextMode: String(raw?.context_mode ?? ""),
    elapsed,
    duration,
    tokens,
    turnCount: countOrZero(raw?.turnCount),
    toolCount: countOrZero(raw?.toolCount),
    recentTools: normalizeRecentTools(raw?.recentTools),
    lastOutput: String(raw?.lastOutput ?? ""),
    isSwarm: Boolean(raw?.isSwarm),
    error: String(raw?.error ?? ""),
  };
}

function getSavedMode() {
  const saved = store(STORE_MODE_KEY);
  return VALID_MODES.has(saved) ? saved : "hybrid";
}

function shortWorktree(wtId) {
  if (!wtId) return "";
  const clean = wtId.replace(/^wt[-:]/i, "");
  return clean.length > 8 ? clean.slice(0, 8) : clean;
}

function branchColor(state) {
  return BRANCH_STATE_COLORS[String(state ?? "")] ?? "var(--dim)";
}

function treeShortSha(sha) {
  const text = String(sha ?? "");
  return text.length > 7 ? text.slice(0, 7) : text;
}

/**
 * 关联 worktree 与子代理行：主键 row.worktree_id === branch.worktreeId（支持 1 对多），
 * 辅键仅在行没有 worktree_id 时用 branch.childId 兜底。
 */
export function associateBranchRows(rows, branches) {
  const rowList = Array.isArray(rows) ? rows : [];
  const branchList = Array.isArray(branches) ? branches : [];
  const byWorktree = new Map();
  for (const row of rowList) {
    const wtId = String(row?.worktree_id ?? "").trim();
    if (!wtId) continue;
    if (!byWorktree.has(wtId)) byWorktree.set(wtId, []);
    byWorktree.get(wtId).push(row);
  }
  const out = new Map();
  for (const branch of branchList) {
    if (!branch) continue;
    const wtId = String(branch.worktreeId ?? "");
    if (!wtId) continue;
    const matches = [...(byWorktree.get(wtId) ?? [])];
    const childId = String(branch.childId ?? "");
    if (childId) {
      for (const row of rowList) {
        if (!row) continue;
        if (String(row.worktree_id ?? "").trim()) continue;
        if (String(row.id ?? "") !== childId) continue;
        if (!matches.includes(row)) matches.push(row);
      }
    }
    if (matches.length) {
      if (out.has(wtId)) {
        for (const row of matches) {
          if (!out.get(wtId).includes(row)) out.get(wtId).push(row);
        }
      } else {
        out.set(wtId, matches);
      }
    }
  }
  return out;
}

/** 当前位置在外的 worktree 按当前会话/关联行分为 current 与 others，保持输入顺序。 */
export function groupTreeBranches(branches, { associatedIds } = {}) {
  const list = Array.isArray(branches) ? branches : [];
  const hasAssoc = typeof associatedIds?.has === "function"
    ? (id) => associatedIds.has(id)
    : (id) => Array.isArray(associatedIds) && associatedIds.includes(id);
  const current = [];
  const others = [];
  for (const branch of list) {
    if (!branch) continue;
    const wtId = String(branch.worktreeId ?? "");
    if (branch.inCurrentSession || (wtId && hasAssoc(wtId))) current.push(branch);
    else others.push(branch);
  }
  return { current, others };
}

function treeChainForBranch(branch, state, forkPoint, commitsUnavailable) {
  const chain = [];
  const commits = Array.isArray(branch.commits)
    ? branch.commits.filter((commit) => commit && commit.sha)
    : [];
  const baseCommit = branch.baseCommit ? String(branch.baseCommit) : "";
  if (branch.baseIsSynthetic && baseCommit && baseCommit !== forkPoint) {
    chain.push({
      type: "baseline",
      sha: baseCommit,
      short: treeShortSha(baseCommit),
      label: "快照基线",
    });
  }
  const omitted = Math.max(0, Number(branch.omittedCommits) || 0);
  if (omitted > 0) {
    chain.push({
      type: "omitted",
      count: omitted,
      label: `+${omitted}`,
      title: `另有 ${omitted} 条更早提交未展开`,
    });
  }
  for (const commit of [...commits].reverse()) {
    const sha = String(commit.sha ?? "");
    chain.push({
      type: "commit",
      sha,
      short: String(commit.short ?? treeShortSha(sha)),
      subject: String(commit.subject ?? ""),
      ts: Number(commit.ts) || 0,
      isMerge: Boolean(commit.isMerge),
    });
  }
  const dirtyFiles = Array.isArray(branch.dirtyFiles)
    ? branch.dirtyFiles.map((file) => String(file ?? "")).filter(Boolean)
    : [];
  if (state === "active" && branch.dirty) {
    const count = dirtyFiles.length || Math.max(0, Number(branch.changedFiles) || 0);
    chain.push({
      type: "dirty",
      count,
      files: dirtyFiles,
      label: count > 0 ? `未提交（${count} 文件）` : "未提交",
    });
  } else if (state === "active" && commits.length === 0 && !commitsUnavailable) {
    chain.push({ type: "empty", label: "暂无改动" });
  }
  return chain;
}

function treeNum(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "0";
  return Math.abs(num - Math.round(num)) < 0.05 ? String(Math.round(num)) : num.toFixed(1);
}

/**
 * 计算分支树画布几何坐标（纯函数，无 DOM 依赖）：
 * 主干行高 28px、泳道列宽 20px，主干 col 0，worktree 泳道 col 1..k。
 * 返回的 lanes 里包含每个分支的节点（上新下旧）、分叉线、汇入线（含同节点回环）、
 * off-window / 对象已回收标记等。
 */
export function computeTreeLayout(treeData, options = {}) {
  const rowHeight = Number(options.rowHeight) > 0 ? Number(options.rowHeight) : TREE_ROW_H;
  const laneWidth = Number(options.laneWidth) > 0 ? Number(options.laneWidth) : TREE_LANE_W;
  const padX = Number.isFinite(Number(options.padX)) ? Number(options.padX) : TREE_PAD_X;
  const padY = Number.isFinite(Number(options.padY)) ? Number(options.padY) : TREE_PAD_Y;
  const loopOffset = Number.isFinite(Number(options.loopOffset))
    ? Number(options.loopOffset)
    : TREE_LOOP_OFFSET;

  const mainCommits = Array.isArray(treeData?.main?.commits) ? treeData.main.commits : [];
  const mainHead = String(treeData?.main?.head ?? "");
  const mainShaToIndex = new Map();
  mainCommits.forEach((commit, index) => {
    const sha = String(commit?.sha ?? "");
    if (sha && !mainShaToIndex.has(sha)) mainShaToIndex.set(sha, index);
  });
  const branches = Array.isArray(treeData?.branches) ? treeData.branches.filter(Boolean) : [];

  const drafts = branches.map((branch, index) => {
    const state = String(branch.state ?? "");
    const forkPoint = branch.forkPoint ? String(branch.forkPoint) : null;
    const forkIndexRaw = forkPoint !== null && mainShaToIndex.has(forkPoint)
      ? mainShaToIndex.get(forkPoint)
      : -1;
    const commitsUnavailable = Boolean(branch.commitsUnavailable);
    const aligned = !commitsUnavailable && Boolean(branch.forkInWindow) && forkIndexRaw >= 0;
    const chain = treeChainForBranch(branch, state, forkPoint, commitsUnavailable);
    return {
      branch,
      index,
      col: index + 1,
      x: padX + (index + 1) * laneWidth,
      state,
      forkPoint,
      forkIndexRaw,
      aligned,
      commitsUnavailable,
      chain,
    };
  });

  // 顶部预留 1 行给关联子代理 pill；对齐分支的节点尽量放在分叉点上方，确保早于主干 HEAD 的分支也有空间。
  let maxNeed = 0;
  let maxNonAlignedRows = 0;
  for (const draft of drafts) {
    if (draft.aligned) maxNeed = Math.max(maxNeed, draft.chain.length - draft.forkIndexRaw);
    else maxNonAlignedRows = Math.max(maxNonAlignedRows, draft.chain.length);
  }
  const topShift = 1 + Math.max(0, maxNeed);
  const totalRows = Math.max(1, topShift + Math.max(mainCommits.length, maxNonAlignedRows, 1));
  const mainX = padX;
  const gridY = (grid) => padY + (grid + 0.5) * rowHeight;
  const bottomY = padY + totalRows * rowHeight;

  const mainRows = mainCommits.map((commit, index) => {
    const sha = String(commit?.sha ?? "");
    return {
      sha,
      short: String(commit?.short ?? treeShortSha(sha)),
      subject: String(commit?.subject ?? ""),
      ts: Number(commit?.ts) || 0,
      isMerge: Boolean(commit?.isMerge),
      isHead: mainHead ? sha === mainHead : index === 0,
      row: index,
      grid: topShift + index,
      x: mainX,
      y: gridY(topShift + index),
    };
  });

  const lanes = drafts.map((draft) => {
    const {
      branch, col, x, state, forkPoint, forkIndexRaw, aligned, commitsUnavailable, chain,
    } = draft;
    const forkGrid = aligned ? topShift + forkIndexRaw : 0;
    const forkY = aligned ? gridY(forkGrid) : bottomY;
    const nodes = chain.map((item, i) => {
      const grid = aligned ? forkGrid - 1 - i : topShift + (chain.length - 1 - i);
      return { ...item, index: i, grid, x, y: gridY(grid) };
    });
    const topNode = nodes.length ? nodes[nodes.length - 1] : null;
    if (state === "active" && topNode) topNode.pulse = true;
    const topY = topNode ? topNode.y : (aligned ? forkY : gridY(topShift));
    const headNode = [...nodes].reverse().find((node) => node.type === "commit" || node.type === "dirty")
      ?? topNode;
    const headY = headNode ? headNode.y : (aligned ? forkY : gridY(topShift));
    const pillY = Math.max(padY + rowHeight / 2, topNode ? topNode.y - rowHeight : padY + rowHeight / 2);

    let fork;
    if (aligned) {
      const midX = (x + mainX) / 2;
      fork = {
        aligned: true,
        offWindow: false,
        unavailable: false,
        x,
        y: forkY,
        targetX: mainX,
        targetY: forkY,
        forkPoint,
        rowIndex: forkIndexRaw,
        path: `M ${treeNum(x)} ${treeNum(forkY)} C ${treeNum(midX)} ${treeNum(forkY)} ${treeNum(midX)} ${treeNum(forkY)} ${treeNum(mainX)} ${treeNum(forkY)}`,
      };
    } else if (commitsUnavailable || !forkPoint) {
      fork = {
        aligned: false,
        offWindow: false,
        unavailable: true,
        x,
        y: bottomY,
        targetX: mainX,
        targetY: bottomY,
        forkPoint,
        rowIndex: -1,
        path: null,
        label: "提交对象已回收",
      };
    } else {
      fork = {
        aligned: false,
        offWindow: true,
        unavailable: false,
        x,
        y: bottomY,
        targetX: mainX,
        targetY: bottomY,
        forkPoint,
        rowIndex: -1,
        path: null,
        label: `基于 ${treeShortSha(forkPoint)}（更早）`,
      };
    }

    let merge = null;
    const appliedMainHead = branch.appliedMainHead ? String(branch.appliedMainHead) : null;
    if (state === "merged") {
      const appliedIndex = appliedMainHead !== null && mainShaToIndex.has(appliedMainHead)
        ? mainShaToIndex.get(appliedMainHead)
        : -1;
      if (appliedIndex >= 0) {
        const targetY = gridY(topShift + appliedIndex);
        const loop = Boolean(aligned && forkPoint && appliedMainHead === forkPoint);
        const label = `已应用到主工作区（当时主干位于 ${treeShortSha(appliedMainHead)}）`;
        if (loop) {
          const loopY = forkY - loopOffset;
          merge = {
            drawn: true,
            inWindow: true,
            loop: true,
            loopY,
            startY: loopY,
            targetY: forkY,
            y: loopY,
            appliedMainHead,
            appliedMainHeadInferred: Boolean(branch.appliedMainHeadInferred),
            label,
            path: `M ${treeNum(x)} ${treeNum(loopY)} C ${treeNum(x - laneWidth * 0.35)} ${treeNum(loopY)} ${treeNum(mainX + laneWidth * 0.35)} ${treeNum(forkY)} ${treeNum(mainX)} ${treeNum(forkY)}`,
          };
        } else {
          merge = {
            drawn: true,
            inWindow: true,
            loop: false,
            loopY: null,
            startY: headY,
            targetY,
            y: targetY,
            appliedMainHead,
            appliedMainHeadInferred: Boolean(branch.appliedMainHeadInferred),
            label,
            path: `M ${treeNum(x)} ${treeNum(headY)} C ${treeNum(x)} ${treeNum(targetY)} ${treeNum(mainX)} ${treeNum(headY)} ${treeNum(mainX)} ${treeNum(targetY)}`,
          };
        }
      } else {
        merge = {
          drawn: false,
          inWindow: false,
          loop: false,
          loopY: null,
          startY: headY,
          targetY: null,
          y: null,
          appliedMainHead,
          appliedMainHeadInferred: Boolean(branch.appliedMainHeadInferred),
          label: "已汇入",
          path: null,
        };
      }
    }

    const railBottom = aligned ? forkY : bottomY;
    return {
      worktreeId: String(branch.worktreeId ?? ""),
      branch,
      col,
      x,
      state,
      color: branchColor(state),
      topY,
      bottomY: railBottom,
      pillY,
      rail: { x, topY, bottomY: railBottom },
      nodes,
      headY,
      fork,
      merge,
      pulse: state === "active",
      offWindow: fork.offWindow,
      commitsUnavailable: fork.unavailable,
      label: String(branch.label ?? branch.worktreeId ?? ""),
    };
  });

  return {
    rowHeight,
    laneWidth,
    padX,
    padY,
    loopOffset,
    mainX,
    width: padX * 2 + (1 + branches.length) * laneWidth,
    height: padY * 2 + totalRows * rowHeight,
    topShift,
    totalRows,
    bottomY,
    mainRows,
    lanes,
  };
}

function normalizeTreeCommit(raw) {
  const sha = String(raw?.sha ?? "");
  return {
    sha,
    short: String(raw?.short ?? treeShortSha(sha)),
    subject: String(raw?.subject ?? ""),
    ts: Number(raw?.ts) || 0,
    isMerge: Boolean(raw?.isMerge),
  };
}

function stringList(value) {
  return Array.isArray(value)
    ? value.map((item) => String(item ?? "")).filter(Boolean)
    : [];
}

function normalizeTreeBranch(raw) {
  const worktreeId = String(raw?.worktreeId ?? "");
  return {
    worktreeId,
    branch: String(raw?.branch ?? ""),
    state: String(raw?.state ?? ""),
    baseCommit: raw?.baseCommit ? String(raw.baseCommit) : "",
    headCommit: raw?.headCommit ? String(raw.headCommit) : null,
    baseSource: String(raw?.baseSource ?? ""),
    baseIsSynthetic: Boolean(raw?.baseIsSynthetic),
    forkPoint: raw?.forkPoint ? String(raw.forkPoint) : null,
    forkInWindow: Boolean(raw?.forkInWindow),
    dirty: Boolean(raw?.dirty),
    dirtyFiles: stringList(raw?.dirtyFiles),
    commitsUnavailable: Boolean(raw?.commitsUnavailable),
    omittedCommits: countOrZero(raw?.omittedCommits),
    commits: Array.isArray(raw?.commits) ? raw.commits.map(normalizeTreeCommit) : [],
    sessionId: raw?.sessionId ? String(raw.sessionId) : null,
    inCurrentSession: Boolean(raw?.inCurrentSession),
    childId: raw?.childId ? String(raw.childId) : null,
    taskId: raw?.taskId ? String(raw.taskId) : null,
    label: String(raw?.label ?? worktreeId),
    writeScopes: stringList(raw?.writeScopes),
    appliedMainHead: raw?.appliedMainHead ? String(raw.appliedMainHead) : null,
    appliedMainHeadInferred: Boolean(raw?.appliedMainHeadInferred),
    appliedCheckpoint: raw?.appliedCheckpoint && typeof raw.appliedCheckpoint === "object"
      ? raw.appliedCheckpoint
      : null,
    changedFiles: countOrZero(raw?.changedFiles),
    linesAdded: countOrZero(raw?.linesAdded),
    linesDeleted: countOrZero(raw?.linesDeleted),
    overlaps: Boolean(raw?.overlaps),
    dirtyOverlaps: stringList(raw?.dirtyOverlaps),
    siblingOverlaps: stringList(raw?.siblingOverlaps),
    createdAt: String(raw?.createdAt ?? ""),
  };
}

function normalizeTreeData(raw) {
  if (!raw || typeof raw !== "object") {
    return {
      available: false,
      reason: "invalid_response",
      message: "分支树数据无效",
      main: null,
      hiddenCount: 0,
      branches: [],
    };
  }
  const mainRaw = raw.main && typeof raw.main === "object" ? raw.main : null;
  return {
    available: Boolean(raw.available),
    reason: raw.reason ? String(raw.reason) : null,
    message: raw.message ? String(raw.message) : null,
    main: mainRaw
      ? {
        ref: String(mainRaw.ref ?? "HEAD"),
        head: String(mainRaw.head ?? ""),
        detached: Boolean(mainRaw.detached),
        commits: Array.isArray(mainRaw.commits) ? mainRaw.commits.map(normalizeTreeCommit) : [],
      }
      : null,
    hiddenCount: countOrZero(raw.hiddenCount),
    branches: Array.isArray(raw.branches) ? raw.branches.map(normalizeTreeBranch) : [],
  };
}

function treeStatusText(data) {
  if (data?.message) return data.message;
  if (data?.reason && TREE_REASON_TEXT[data.reason]) return TREE_REASON_TEXT[data.reason];
  return "分支树暂不可用";
}

function prefersReducedMotion() {
  return typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function statusGroup(status) {
  if (status === "running") return "running";
  if (status === "completed") return "completed";
  if (status === "failed" || status === "timeout" || status === "cancelled") return "error";
  return "idle";
}

function statusGlyph(status) {
  const grp = statusGroup(status);
  if (grp === "running") return h("span.sa-pulse.running", { ariaHidden: "true" });
  if (grp === "completed") return h("span.sa-status-mark.completed", { ariaHidden: "true" }, "✓");
  if (status === "cancelled") return h("span.sa-status-mark.cancelled", { ariaHidden: "true" }, "–");
  if (grp === "error") return h("span.sa-status-mark.error", { ariaHidden: "true" }, "✕");
  return h("span.sa-status-mark.idle", { ariaHidden: "true" }, "·");
}

export function phaseTextOf(row) {
  if (row.status === "running") {
    return PHASE_LABELS[row.phaseKind] ?? (row.state || STATUS_LABELS.running);
  }
  return row.state || PHASE_LABELS[row.phaseKind] || STATUS_LABELS[row.status] || "";
}

function phaseGlyph(kind) {
  switch (kind) {
    case "thinking":
    case "compacting":
      return h("span.sa-think-dots", { ariaHidden: "true" }, h("span"), h("span"), h("span"));
    case "responding":
      return h("span.sa-cursor", { ariaHidden: "true" });
    case "reading":
      return h("span.sa-mini-scan", { ariaHidden: "true" }, h("span"));
    case "searching":
      return h("span.sa-search-glyph", { ariaHidden: "true" }, icon("search"));
    case "editing":
      return h("span.sa-edit-glyph", { ariaHidden: "true" }, "✎");
    case "executing":
    case "verifying":
      return h("span.sa-spin", { ariaHidden: "true" });
    case "delegating":
      return h("span.sa-delegate-glyph", { ariaHidden: "true" }, "⇢");
    case "waiting":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "◷");
    case "awaiting_approval":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "⏸");
    case "awaiting_user":
      return h("span.sa-wait-glyph", { ariaHidden: "true" }, "❓");
    case "done":
      return h("span.sa-done-glyph", { ariaHidden: "true" }, "✓");
    case "error":
      return h("span.sa-err-glyph", { ariaHidden: "true" }, "✕");
    default:
      return h("span.sa-spin", { ariaHidden: "true" });
  }
}

function liveLineInfo(row) {
  if (row.error && statusGroup(row.status) === "error") {
    return { text: row.error, isError: true, prefix: "!" };
  }
  if (row.status === "running") {
    if (row.detail) return { text: row.detail, isError: false, prefix: "›" };
    if (row.lastOutput) return { text: row.lastOutput, isError: false, prefix: "·" };
    return { text: row.state || "运行中…", isError: false, prefix: "·" };
  }
  if (row.lastOutput) return { text: row.lastOutput, isError: false, prefix: "·" };
  if (row.detail) return { text: row.detail, isError: false, prefix: "›" };
  if (row.error) return { text: row.error, isError: true, prefix: "!" };
  return { text: row.state || STATUS_LABELS[row.status] || "—", isError: false, prefix: "·" };
}

function computeDisplayElapsed(ctrl, row) {
  if (row.status === "running") {
    const base = ctrl.elapsedBase.get(row.id);
    if (base) {
      return Math.max(0, base.serverElapsed + (performance.now() - base.syncedAt) / 1000);
    }
    return row.elapsed;
  }
  return row.duration ?? row.elapsed;
}

function ensureController(container) {
  let ctrl = controllers.get(container);
  if (ctrl) return ctrl;
  ctrl = {
    container,
    session: "",
    rows: [],
    mode: getSavedMode(),
    expandedIds: new Set(),
    selectedId: "",
    pendingFocus: null, // { id, label, session } — 支持数据到达前登记待定位目标
    traces: new Map(), // childId -> TraceRunner
    cardRefs: new Map(), // childId -> card/lane DOM refs
    elapsedBase: new Map(), // childId -> { serverElapsed, syncedAt }
    elapsedTimer: 0,
    rootEl: null,
    headerEl: null,
    topoEl: null,
    topoSvg: null,
    topoMaster: null,
    topoNodesEl: null,
    topoObserver: null,
    topoRaf: 0,
    treeEl: null,
    treeData: null,
    treeLayout: null,
    treeLoading: false,
    treeTimer: 0,
    treeSeq: 0,
    showClosed: Boolean(store(TREE_SHOW_CLOSED_KEY)),
    treeShowOthers: false,
    treeSelected: "",
    treeScrollLeft: 0,
    treeVisible: false,
    progressEl: null,
    bodyEl: null,
    emptyEl: null,
    renderedMode: "",
    renderedEmpty: null,
  };
  controllers.set(container, ctrl);
  return ctrl;
}

function stopElapsedTimer(ctrl) {
  if (ctrl.elapsedTimer) {
    clearInterval(ctrl.elapsedTimer);
    ctrl.elapsedTimer = 0;
  }
}

function syncElapsedTimer(ctrl) {
  const hasRunning = ctrl.rows.some((r) => r.status === "running");
  if (!hasRunning || !ctrl.container.isConnected) {
    stopElapsedTimer(ctrl);
    return;
  }
  if (ctrl.elapsedTimer) return;
  ctrl.elapsedTimer = setInterval(() => {
    if (!ctrl.container.isConnected || !ctrl.rows.some((r) => r.status === "running")) {
      stopElapsedTimer(ctrl);
      return;
    }
    const now = performance.now();
    for (const node of ctrl.container.querySelectorAll("[data-sa-elapsed]")) {
      const id = node.dataset.saId;
      const base = ctrl.elapsedBase.get(id);
      if (!base) continue;
      const sec = Math.max(0, base.serverElapsed + (now - base.syncedAt) / 1000);
      node.textContent = formatElapsed(sec);
    }
  }, 1000);
}

/** 内联调用追踪器：展开期间每 700ms 串行轮询一次，收起/卸载/切会话/完成后自动停。 */
function stopTrace(ctrl, childId, { remove = false } = {}) {
  const runner = ctrl.traces.get(childId);
  if (!runner) return;
  runner.active = false;
  if (runner.timer) {
    clearTimeout(runner.timer);
    runner.timer = 0;
  }
  if (remove) {
    runner.el.remove();
    ctrl.traces.delete(childId);
  }
}

function stopAllTraces(ctrl, { remove = true } = {}) {
  for (const id of [...ctrl.traces.keys()]) {
    stopTrace(ctrl, id, { remove });
  }
}

function stopTopoObserver(ctrl) {
  if (ctrl.topoObserver) {
    ctrl.topoObserver.disconnect();
    ctrl.topoObserver = null;
  }
  if (ctrl.topoRaf) {
    cancelAnimationFrame(ctrl.topoRaf);
    ctrl.topoRaf = 0;
  }
}

function createTraceRunner(ctrl, row) {
  const titleEl = h("span.sa-trace-title", {}, row.status === "running" ? "正在同步内部调用…" : "内部调用记录");
  const liveDot = h("span.sa-pulse.running.sa-trace-dot", { hidden: row.status !== "running", ariaHidden: "true" });
  const errorEl = h("div.sa-trace-error", { hidden: true });
  const logEl = h("div.sa-trace-log", {}, h("p.dim.sa-trace-empty", {}, "加载中…"));
  const zoomBtn = iconButton("maximize", "放大查看内部调用", (event) => {
    event.stopPropagation();
    openSubagentModal(row.id, ctrl.session);
  }, "sa-trace-btn");
  const closeBtn = iconButton("close", "收起详情", (event) => {
    event.stopPropagation();
    toggleExpand(ctrl, row.id, false);
  }, "sa-trace-btn");
  const el = h("div.sa-trace", { onclick: (event) => event.stopPropagation() },
    h("div.sa-trace-head", {}, liveDot, titleEl, h("span.spacer"), zoomBtn, closeBtn),
    errorEl,
    logEl);

  const runner = {
    child: row.id,
    session: ctrl.session,
    active: true,
    polling: false,
    timer: 0,
    seen: "",
    loadedOnce: false,
    running: row.status === "running",
    el,
    liveDot,
    titleEl,
    errorEl,
    logEl,
  };
  ctrl.traces.set(row.id, runner);
  pollTrace(ctrl, runner);
  return runner;
}

function ensureTracePolling(ctrl, row) {
  let runner = ctrl.traces.get(row.id);
  if (!runner || runner.session !== ctrl.session) {
    if (runner) stopTrace(ctrl, row.id, { remove: true });
    runner = createTraceRunner(ctrl, row);
    return runner;
  }
  runner.running = row.status === "running";
  runner.liveDot.hidden = !runner.running;
  if (!runner.active) {
    runner.active = true;
    pollTrace(ctrl, runner);
  } else if (runner.running && !runner.polling && !runner.timer) {
    pollTrace(ctrl, runner);
  }
  return runner;
}

async function pollTrace(ctrl, runner) {
  if (!runner.active || runner.polling) return;
  if (runner.session !== ctrl.session || runner.session !== (state.meta?.id ?? "")) {
    stopTrace(ctrl, runner.child);
    return;
  }
  if (!ctrl.container.isConnected) {
    stopTrace(ctrl, runner.child);
    return;
  }
  runner.polling = true;
  let keepPolling = runner.running;
  try {
    const result = await api.call("subagent", {
      session: runner.session,
      child: runner.child,
      seen: runner.seen,
    });
    if (!runner.active || runner.session !== ctrl.session || !ctrl.container.isConnected) return;
    runner.errorEl.hidden = true;
    runner.errorEl.textContent = "";
    if (result?.items) {
      const log = runner.logEl;
      const stick = !runner.seen || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      runner.seen = result.version ?? runner.seen;
      runner.loadedOnce = true;
      runner.titleEl.textContent = result.header || result.title || "内部调用";
      const load = (itemId) => api.call("item", { session: runner.session, child: runner.child, item: itemId });
      const opened = new Map(
        [...log.children]
          .filter((node) => $(".tool-details", node) && node.dataset?.item)
          .map((node) => [node.dataset.item, $(".tool-details", node)]),
      );
      if (result.items.length) {
        log.replaceChildren(...result.items.map((item) => {
          const node = itemNode(item, { load });
          node.dataset.item = item.id;
          if (opened.has(item.id) && !$(".tool-details", node)) node.append(opened.get(item.id));
          return node;
        }));
      } else {
        log.replaceChildren(h("p.dim.sa-trace-empty", {}, "暂无内部调用记录"));
      }
      if (stick) log.scrollTop = log.scrollHeight;
    } else if (!runner.loadedOnce) {
      runner.loadedOnce = true;
    }
    const serverRunning = Boolean(result?.running);
    runner.running = serverRunning || Boolean(ctrl.rows.find((r) => r.id === runner.child)?.status === "running");
    runner.liveDot.hidden = !runner.running;
    keepPolling = runner.running || !runner.loadedOnce;
  } catch (error) {
    if (!runner.active) return;
    runner.errorEl.hidden = false;
    runner.errorEl.textContent = error?.message || "读取内部调用失败";
    if (!runner.loadedOnce) {
      runner.logEl.replaceChildren(h("p.dim.sa-trace-empty", {}, "无法加载内部调用"));
    }
    keepPolling = runner.running;
  } finally {
    runner.polling = false;
  }
  if (runner.active && keepPolling && ctrl.container.isConnected && runner.session === ctrl.session) {
    runner.timer = setTimeout(() => {
      runner.timer = 0;
      pollTrace(ctrl, runner);
    }, TRACE_POLL_MS);
  }
}

/** 放大弹窗：宽屏查看完整子代理内部调用。 */
async function openSubagentModal(child, sessionOverride = "") {
  const session = sessionOverride || state.meta?.id || "";
  if (!session || !child) return;
  const header = h("p.dim.sa-modal-head", {}, "加载中…");
  const log = h("div.child-log");
  const box = modal("子代理内部调用", [header, log], { className: "wide", dismiss: true });
  let seen = "";
  let loadedOnce = false;
  while (box.open) {
    const result = await api.call("subagent", { session, child, seen }).catch((error) => ({ failed: error.message }));
    if (!box.open) break;
    if (result.failed) {
      header.textContent = result.failed;
    } else if (result.items) {
      const stick = !seen || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      seen = result.version ?? seen;
      loadedOnce = true;
      header.textContent = [result.title, result.header].filter(Boolean).join(" · ");
      const load = (item) => api.call("item", { session, child, item });
      const opened = new Map(
        [...log.children]
          .filter((node) => $(".tool-details", node) && node.dataset?.item)
          .map((node) => [node.dataset.item, $(".tool-details", node)]),
      );
      log.replaceChildren(...result.items.map((item) => {
        const node = itemNode(item, { load });
        node.dataset.item = item.id;
        if (opened.has(item.id) && !$(".tool-details", node)) node.append(opened.get(item.id));
        return node;
      }));
      if (stick) log.scrollTop = log.scrollHeight;
    }
    if (loadedOnce && !result.running && !result.failed) break;
    await new Promise((resolve) => setTimeout(resolve, MODAL_POLL_MS));
  }
}

function toggleExpand(ctrl, childId, force = null, { scroll = false } = {}) {
  const next = force === null ? !ctrl.expandedIds.has(childId) : Boolean(force);
  ctrl.selectedId = childId;
  if (next) {
    ctrl.expandedIds.add(childId);
  } else {
    ctrl.expandedIds.delete(childId);
    stopTrace(ctrl, childId, { remove: true });
  }
  const refs = ctrl.cardRefs.get(childId);
  const row = ctrl.rows.find((r) => r.id === childId);
  if (refs && row) {
    applyExpandState(ctrl, refs, row);
    if (scroll) {
      refs.root.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }
  updateTopoSelection(ctrl);
}

function applyExpandState(ctrl, refs, row) {
  const expanded = ctrl.expandedIds.has(row.id);
  const selected = ctrl.selectedId === row.id;
  refs.root.classList.toggle("is-expanded", expanded);
  refs.root.classList.toggle("is-selected", selected);
  refs.hit.setAttribute("aria-expanded", String(expanded));
  if (expanded) {
    const runner = ensureTracePolling(ctrl, row);
    if (runner.el.parentElement !== refs.root) {
      refs.root.append(runner.el);
    }
  } else {
    const runner = ctrl.traces.get(row.id);
    if (runner && runner.el.parentElement === refs.root) {
      runner.el.remove();
    }
  }
}

function buildStepsRow(row) {
  const trail = h("div.sa-steps-trail");
  if (row.recentTools.length) {
    row.recentTools.forEach((tool, idx) => {
      if (idx > 0) trail.append(h("span.sa-step-arrow", { ariaHidden: "true" }, "→"));
      const mark = tool.status === "running"
        ? h("span.sa-step-spin", { ariaHidden: "true" }, "⟳")
        : tool.status === "error" ? "✕" : "✓";
      const tip = tool.args ? `${tool.name} ${tool.args}` : tool.name;
      trail.append(h("span.sa-step." + tool.status, { title: tip }, mark, h("span.sa-step-name", {}, tool.name)));
    });
  }
  const metaParts = [];
  if (row.turnCount > 0) metaParts.push(`${row.turnCount} 轮`);
  if (row.toolCount > 0) metaParts.push(`${row.toolCount} 次工具`);
  if (row.model) metaParts.push(row.model);
  if (row.effort) metaParts.push(row.effort);
  const meta = h("div.sa-meta", {}, metaParts.join(" · "));
  const show = row.recentTools.length > 0 || metaParts.length > 0;
  return { el: h("div.sa-steps", { hidden: !show }, trail, meta), trail, meta };
}

function updateStepsRow(steps, row) {
  steps.trail.replaceChildren();
  if (row.recentTools.length) {
    row.recentTools.forEach((tool, idx) => {
      if (idx > 0) steps.trail.append(h("span.sa-step-arrow", { ariaHidden: "true" }, "→"));
      const mark = tool.status === "running"
        ? h("span.sa-step-spin", { ariaHidden: "true" }, "⟳")
        : tool.status === "error" ? "✕" : "✓";
      const tip = tool.args ? `${tool.name} ${tool.args}` : tool.name;
      steps.trail.append(h("span.sa-step." + tool.status, { title: tip }, mark, h("span.sa-step-name", {}, tool.name)));
    });
  }
  const metaParts = [];
  if (row.turnCount > 0) metaParts.push(`${row.turnCount} 轮`);
  if (row.toolCount > 0) metaParts.push(`${row.toolCount} 次工具`);
  if (row.model) metaParts.push(row.model);
  if (row.effort) metaParts.push(row.effort);
  steps.meta.textContent = metaParts.join(" · ");
  steps.el.hidden = row.recentTools.length === 0 && metaParts.length === 0;
}

function createCard(ctrl, row) {
  const statusEl = h("span.sa-card-status");
  const labelEl = h("span.sa-label");
  const roleEl = h("span.sa-pill.sa-role", { hidden: true });
  const wtEl = h("span.sa-pill.sa-wt", { hidden: true });
  const staleEl = h("span.sa-pill.sa-stale", { hidden: true }, "stale");
  const sigEl = h("span.sa-pill.sa-sig", { hidden: true });
  const swarmEl = h("span.sa-pill.sa-swarm-tag", { hidden: true }, "蜂群");
  const phaseEl = h("span.sa-phase");
  const elapsedEl = h("span.sa-elapsed");
  const tokensEl = h("span.sa-tokens", { hidden: true });
  const descEl = h("div.sa-desc", { hidden: true });
  const livePrefix = h("span.sa-live-prefix", { ariaHidden: "true" });
  const liveText = h("span.sa-live-text");
  const scanTrack = h("div.sa-scan-track", { hidden: true, ariaHidden: "true" }, h("span.sa-scan-beam"));
  const liveBar = h("div.sa-live-bar", {}, h("div.sa-live-line", {}, livePrefix, liveText), scanTrack);
  const steps = buildStepsRow(row);

  const hit = h("button.sa-card-hit", {
    type: "button",
    ariaExpanded: "false",
    onclick: () => toggleExpand(ctrl, row.id),
  },
  h("div.sa-card-top", {},
    h("div.sa-card-id", {}, statusEl, labelEl, roleEl, swarmEl, wtEl, staleEl, sigEl),
    h("div.sa-card-metrics", {}, phaseEl, elapsedEl, tokensEl)),
  descEl,
  liveBar,
  steps.el);

  const root = h("div.sa-card", { "data-sa-id": row.id }, hit);
  const refs = {
    kind: "card",
    root,
    hit,
    statusEl,
    labelEl,
    roleEl,
    wtEl,
    staleEl,
    sigEl,
    swarmEl,
    phaseEl,
    phaseKey: "",
    statusKey: "",
    elapsedEl,
    tokensEl,
    descEl,
    liveBar,
    livePrefix,
    liveText,
    scanTrack,
    steps,
  };
  updateCard(ctrl, refs, row);
  return refs;
}

function updateCard(ctrl, refs, row) {
  const grp = statusGroup(row.status);
  refs.root.className = `sa-card is-${row.status || "idle"}`;
  if (ctrl.expandedIds.has(row.id)) refs.root.classList.add("is-expanded");
  if (ctrl.selectedId === row.id) refs.root.classList.add("is-selected");

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.labelEl.textContent = row.label;
  refs.roleEl.textContent = row.role;
  refs.roleEl.hidden = !row.role;
  refs.swarmEl.hidden = !(row.isSwarm && !row.label.startsWith("@"));
  if (row.worktree_id) {
    refs.wtEl.textContent = `wt:${shortWorktree(row.worktree_id)}`;
    refs.wtEl.title = row.worktree_state ? `Worktree ${row.worktree_id} (${row.worktree_state})` : `Worktree ${row.worktree_id}`;
    refs.wtEl.hidden = false;
  } else {
    refs.wtEl.hidden = true;
  }
  refs.staleEl.hidden = !row.stale;
  if (row.stale) {
    refs.staleEl.title = row.staleReason ? `假设可能已证伪：${row.staleReason}` : "假设可能已证伪";
  }
  if (row.signalsEmitted > 0 || row.signalsReceived > 0) {
    refs.sigEl.textContent = `↑${row.signalsEmitted} ↓${row.signalsReceived}`;
    refs.sigEl.title = `发射 ${row.signalsEmitted} 条信号，接收 ${row.signalsReceived} 条注入`;
    refs.sigEl.hidden = false;
  } else {
    refs.sigEl.hidden = true;
  }

  const phaseText = phaseTextOf(row);
  const phaseKey = `${row.phaseKind}|${phaseText}`;
  if (refs.phaseKey !== phaseKey) {
    refs.phaseKey = phaseKey;
    refs.phaseEl.className = `sa-phase is-${grp} kind-${row.phaseKind}`;
    refs.phaseEl.replaceChildren(phaseGlyph(row.phaseKind), h("span.sa-phase-text", {}, phaseText));
  }

  const sec = computeDisplayElapsed(ctrl, row);
  if (sec !== null) {
    refs.elapsedEl.hidden = false;
    refs.elapsedEl.textContent = formatElapsed(sec);
    if (row.status === "running") {
      refs.elapsedEl.dataset.saElapsed = "1";
      refs.elapsedEl.dataset.saId = row.id;
    } else {
      delete refs.elapsedEl.dataset.saElapsed;
      delete refs.elapsedEl.dataset.saId;
    }
  } else {
    refs.elapsedEl.hidden = true;
    delete refs.elapsedEl.dataset.saElapsed;
    delete refs.elapsedEl.dataset.saId;
  }

  if (row.tokens > 0) {
    refs.tokensEl.hidden = false;
    refs.tokensEl.textContent = formatTokens(row.tokens);
    refs.tokensEl.title = `${row.tokens} tokens`;
  } else {
    refs.tokensEl.hidden = true;
  }

  if (row.description) {
    refs.descEl.hidden = false;
    refs.descEl.textContent = row.description;
    refs.descEl.title = row.description;
  } else {
    refs.descEl.hidden = true;
  }

  const live = liveLineInfo(row);
  refs.liveBar.classList.toggle("is-error", live.isError);
  refs.liveBar.classList.toggle("is-running", row.status === "running");
  refs.livePrefix.textContent = live.prefix;
  refs.liveText.textContent = live.text;
  refs.liveText.title = live.text;
  refs.scanTrack.hidden = row.status !== "running";

  updateStepsRow(refs.steps, row);
  applyExpandState(ctrl, refs, row);
}

function createLane(ctrl, row) {
  const statusEl = h("span.sa-lane-status");
  const nameEl = h("span.sa-lane-name");
  const tagEl = h("span.sa-lane-tag", { hidden: true });
  const phaseEl = h("span.sa-phase.sa-lane-phase");
  const actionEl = h("span.sa-lane-action");
  const elapsedEl = h("span.sa-elapsed");
  const tokensEl = h("span.sa-tokens", { hidden: true });

  const hit = h("button.sa-lane-btn", {
    type: "button",
    ariaExpanded: "false",
    onclick: () => toggleExpand(ctrl, row.id),
  },
  h("div.sa-lane-cell.sa-col-name", {}, statusEl, nameEl, tagEl),
  h("div.sa-lane-cell.sa-col-phase", {}, phaseEl),
  h("div.sa-lane-cell.sa-col-action", {}, actionEl),
  h("div.sa-lane-cell.sa-col-metrics", {}, elapsedEl, tokensEl));

  const root = h("div.sa-lane", { "data-sa-id": row.id }, hit);
  const refs = {
    kind: "lane",
    root,
    hit,
    statusEl,
    statusKey: "",
    nameEl,
    tagEl,
    phaseEl,
    phaseKey: "",
    actionEl,
    elapsedEl,
    tokensEl,
  };
  updateLane(ctrl, refs, row);
  return refs;
}

function updateLane(ctrl, refs, row) {
  const grp = statusGroup(row.status);
  refs.root.className = `sa-lane is-${row.status || "idle"}`;
  if (ctrl.expandedIds.has(row.id)) refs.root.classList.add("is-expanded");
  if (ctrl.selectedId === row.id) refs.root.classList.add("is-selected");

  const statusKey = row.status || "idle";
  if (refs.statusKey !== statusKey) {
    refs.statusKey = statusKey;
    refs.statusEl.replaceChildren(statusGlyph(row.status));
  }
  refs.nameEl.textContent = row.label;
  refs.nameEl.title = row.description ? `${row.label} — ${row.description}` : row.label;
  const rawTag = row.role && row.role !== row.label ? row.role : (row.worktree_id ? `wt:${shortWorktree(row.worktree_id)}` : "");
  refs.tagEl.textContent = rawTag;
  refs.tagEl.hidden = !rawTag;

  const phaseText = phaseTextOf(row);
  const phaseKey = `${row.phaseKind}|${phaseText}`;
  if (refs.phaseKey !== phaseKey) {
    refs.phaseKey = phaseKey;
    refs.phaseEl.className = `sa-phase sa-lane-phase is-${grp} kind-${row.phaseKind}`;
    refs.phaseEl.replaceChildren(phaseGlyph(row.phaseKind), h("span.sa-phase-text", {}, phaseText));
  }

  const live = liveLineInfo(row);
  refs.actionEl.textContent = live.text;
  refs.actionEl.title = live.text;
  refs.actionEl.classList.toggle("is-error", live.isError);

  const sec = computeDisplayElapsed(ctrl, row);
  if (sec !== null) {
    refs.elapsedEl.hidden = false;
    refs.elapsedEl.textContent = formatElapsed(sec);
    if (row.status === "running") {
      refs.elapsedEl.dataset.saElapsed = "1";
      refs.elapsedEl.dataset.saId = row.id;
    } else {
      delete refs.elapsedEl.dataset.saElapsed;
      delete refs.elapsedEl.dataset.saId;
    }
  } else {
    refs.elapsedEl.hidden = true;
    delete refs.elapsedEl.dataset.saElapsed;
    delete refs.elapsedEl.dataset.saId;
  }

  if (row.tokens > 0) {
    refs.tokensEl.hidden = false;
    refs.tokensEl.textContent = formatTokens(row.tokens);
    refs.tokensEl.title = `${row.tokens} tokens`;
  } else {
    refs.tokensEl.hidden = true;
  }

  applyExpandState(ctrl, refs, row);
}

function renderHeader(ctrl) {
  const rows = ctrl.rows;
  const total = rows.length;
  const running = rows.filter((r) => r.status === "running").length;
  const completed = rows.filter((r) => r.status === "completed").length;
  const failed = rows.filter((r) => r.status === "failed" || r.status === "timeout" || r.status === "cancelled").length;
  const totalTokens = rows.reduce((sum, r) => sum + r.tokens, 0);

  const pillCls = running > 0 ? "is-running" : completed === total && total > 0 ? "is-done" : failed > 0 ? "is-error" : "";
  const summaryText = total === 0
    ? "0 个子代理"
    : running > 0
      ? `${running} 运行中 · 共 ${total}`
      : completed === total
        ? `共 ${total} 个已完成`
        : failed > 0
          ? `共 ${total} · ${failed} 异常`
          : `共 ${total} 个`;

  const summaryPill = h("span.sa-summary-pill" + (pillCls ? "." + pillCls : ""), {},
    running > 0 ? h("span.sa-pulse.running", { ariaHidden: "true" }) : null,
    h("span", {}, summaryText));
  const tokenBadge = totalTokens > 0
    ? h("span.sa-total-tokens", { title: `累计 ${totalTokens} tokens` }, `${formatTokens(totalTokens)} tok`)
    : null;

  const switcher = h("div.sa-mode-switch", { role: "tablist", ariaLabel: "子代理视图模式" },
    ...MODES.map(([id, label]) =>
      h("button.sa-mode-btn" + (ctrl.mode === id ? ".active" : ""), {
        type: "button",
        role: "tab",
        ariaSelected: String(ctrl.mode === id),
        onclick: () => switchMode(ctrl, id),
      }, label)));

  ctrl.headerEl.replaceChildren(
    h("div.sa-summary", {}, summaryPill, tokenBadge),
    switcher);
}

function renderProgress(ctrl) {
  const rows = ctrl.rows;
  const total = rows.length;
  if (!total) {
    ctrl.progressEl.hidden = true;
    return;
  }
  const completed = rows.filter((r) => r.status === "completed").length;
  const running = rows.filter((r) => r.status === "running").length;
  const errored = rows.filter((r) => r.status === "failed" || r.status === "timeout" || r.status === "cancelled").length;
  const pct = Math.round((completed / total) * 100);
  ctrl.progressEl.hidden = false;
  ctrl.progressEl.replaceChildren(
    h("div.sa-progress-head", {},
      h("span.sa-progress-label", {}, `完成进度 ${completed}/${total}`),
      h("span.sa-progress-pct", {}, `${pct}%`)),
    h("div.sa-progress-track", { role: "progressbar", ariaValueNow: String(completed), ariaValueMax: String(total) },
      completed > 0 ? h("span.sa-progress-seg.done", { style: `width:${(completed / total) * 100}%` }) : null,
      running > 0 ? h("span.sa-progress-seg.running", { style: `width:${(running / total) * 100}%` }) : null,
      errored > 0 ? h("span.sa-progress-seg.error", { style: `width:${(errored / total) * 100}%` }) : null));
}

function drawTopoLines(ctrl) {
  const topo = ctrl.topoEl;
  const svg = ctrl.topoSvg;
  const master = ctrl.topoMaster;
  const nodesEl = ctrl.topoNodesEl;
  if (!topo || !svg || !master || !nodesEl || topo.hidden || !topo.isConnected) return;
  const baseRect = topo.getBoundingClientRect();
  if (!baseRect.width || !baseRect.height) return;
  const masterRect = master.getBoundingClientRect();
  const x1 = masterRect.left + masterRect.width / 2 - baseRect.left;
  const y1 = masterRect.bottom - baseRect.top;

  svg.setAttribute("width", String(Math.ceil(baseRect.width)));
  svg.setAttribute("height", String(Math.ceil(baseRect.height)));
  svg.setAttribute("viewBox", `0 0 ${baseRect.width} ${baseRect.height}`);

  const paths = [];
  for (const pill of nodesEl.querySelectorAll(".sa-topo-node")) {
    const pRect = pill.getBoundingClientRect();
    const x2 = pRect.left + pRect.width / 2 - baseRect.left;
    const y2 = pRect.top - baseRect.top;
    if (y2 <= y1 + 2) continue;
    const midY = y1 + (y2 - y1) * 0.55;
    const st = pill.dataset.status || "";
    const cls = st === "running" ? "sa-flow-line active"
      : st === "completed" ? "sa-flow-line done"
      : (st === "failed" || st === "timeout" || st === "cancelled") ? "sa-flow-line error"
      : "sa-flow-line";
    paths.push(svgEl("path", {
      class: cls,
      d: `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${x1.toFixed(1)} ${midY.toFixed(1)}, ${x2.toFixed(1)} ${midY.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`,
    }));
  }
  svg.replaceChildren(...paths);
}

function scheduleTopoLines(ctrl) {
  if (ctrl.topoRaf) cancelAnimationFrame(ctrl.topoRaf);
  ctrl.topoRaf = requestAnimationFrame(() => {
    ctrl.topoRaf = 0;
    drawTopoLines(ctrl);
  });
}

function updateTopoSelection(ctrl) {
  if (!ctrl.topoNodesEl) return;
  for (const pill of ctrl.topoNodesEl.querySelectorAll(".sa-topo-node")) {
    const id = pill.dataset.saId;
    pill.classList.toggle("is-expanded", ctrl.expandedIds.has(id));
    pill.classList.toggle("is-selected", ctrl.selectedId === id);
  }
}

function renderTopo(ctrl) {
  const showTopo = (ctrl.mode === "hybrid" || ctrl.mode === "dsh") && ctrl.rows.length > 0;
  ctrl.topoEl.hidden = !showTopo;
  if (!showTopo) {
    stopTopoObserver(ctrl);
    return;
  }
  const hasRunning = ctrl.rows.some((r) => r.status === "running");
  ctrl.topoMaster.classList.toggle("is-running", hasRunning);
  const countNode = $(".sa-topo-master-count", ctrl.topoMaster);
  if (countNode) countNode.textContent = String(ctrl.rows.length);

  ctrl.topoNodesEl.replaceChildren(...ctrl.rows.map((row) => {
    const pill = h("button.sa-topo-node.is-" + (row.status || "idle"), {
      type: "button",
      "data-sa-id": row.id,
      "data-status": row.status || "",
      title: `${row.label}${row.description ? " · " + row.description : ""}\n点击定位并展开详情`,
      onclick: () => toggleExpand(ctrl, row.id, true, { scroll: true }),
    },
    statusGlyph(row.status),
    h("span.sa-topo-label", {}, row.label));
    if (ctrl.expandedIds.has(row.id)) pill.classList.add("is-expanded");
    if (ctrl.selectedId === row.id) pill.classList.add("is-selected");
    return pill;
  }));

  if (!ctrl.topoObserver && typeof ResizeObserver === "function") {
    ctrl.topoObserver = new ResizeObserver(() => scheduleTopoLines(ctrl));
    ctrl.topoObserver.observe(ctrl.topoEl);
  }
  scheduleTopoLines(ctrl);
}

function treePillStats(branch) {
  if (branch.state === "active" && branch.dirty) {
    const count = branch.dirtyFiles?.length || branch.changedFiles || 0;
    return count > 0 ? `未提交 ${count}` : "未提交";
  }
  if (branch.linesAdded || branch.linesDeleted) {
    return `+${branch.linesAdded}/-${branch.linesDeleted}`;
  }
  if (branch.changedFiles > 0) return `${branch.changedFiles} 文件`;
  return "";
}

function treePillOverlapCount(branch) {
  const count = (branch.dirtyOverlaps?.length || 0) + (branch.siblingOverlaps?.length || 0);
  return count > 0 ? count : branch.overlaps ? 1 : 0;
}

function treePillLabel(branch) {
  const id = shortWorktree(branch.worktreeId) || "worktree";
  return id;
}

function treePillTitle(branch, matches) {
  const lines = [
    `${branch.label || branch.worktreeId}（${branch.branch || "detached"}）`,
    `状态：${BRANCH_STATE_LABELS[branch.state] || branch.state || "未知"}`,
  ];
  if (branch.headCommit) lines.push(`HEAD：${treeShortSha(branch.headCommit)}`);
  if (branch.forkPoint) lines.push(`分叉点：${treeShortSha(branch.forkPoint)}${branch.forkInWindow ? "" : "（窗口外）"}`);
  if (branch.omittedCommits > 0) lines.push(`另有 ${branch.omittedCommits} 条更早提交未展开`);
  if (branch.commitsUnavailable) lines.push("提交对象已回收");
  if (branch.dirty && branch.dirtyFiles?.length) {
    lines.push(`未提交文件：${branch.dirtyFiles.slice(0, 6).join(", ")}${branch.dirtyFiles.length > 6 ? " …" : ""}`);
  }
  const overlaps = treePillOverlapCount(branch);
  if (overlaps > 0) {
    const detail = [...(branch.dirtyOverlaps ?? []), ...(branch.siblingOverlaps ?? [])].slice(0, 6).join(", ");
    lines.push(`重叠告警：${overlaps} 处${detail ? `（${detail}）` : ""}`);
  }
  if (matches?.length) lines.push(`关联子代理：${matches.map((row) => row.label).join(", ")}`);
  return lines.join("\n");
}

function escapeTreeAttr(value) {
  const text = String(value ?? "");
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") return CSS.escape(text);
  return text.replace(/["\\]/g, "\\$&");
}

function highlightLaneDom(ctrl, hoverWorktreeId = "") {
  if (!ctrl.treeEl) return;
  for (const el of ctrl.treeEl.querySelectorAll("[data-tree-lane]")) {
    const laneId = el.dataset?.treeLane ?? "";
    el.classList.toggle("is-hover", Boolean(hoverWorktreeId) && laneId === hoverWorktreeId);
    el.classList.toggle("is-selected", Boolean(ctrl.treeSelected) && laneId === ctrl.treeSelected);
  }
  for (const el of ctrl.treeEl.querySelectorAll(".sa-tree-index-pill")) {
    const laneId = el.dataset?.treeLane ?? "";
    el.classList.toggle("is-hover", Boolean(hoverWorktreeId) && laneId === hoverWorktreeId);
    el.classList.toggle("is-selected", Boolean(ctrl.treeSelected) && laneId === ctrl.treeSelected);
  }
}

function handleTreeBranchSelect(ctrl, branch, matches = []) {
  const wtId = String(branch.worktreeId ?? "");
  ctrl.treeSelected = wtId;
  renderTree(ctrl);
  const lane = ctrl.treeLayout?.lanes?.find((item) => item.worktreeId === wtId);
  const lanesEl = ctrl.treeEl ? $(".sa-tree-lanes", ctrl.treeEl) : null;
  if (lanesEl && lane) {
    const width = Number(lanesEl.clientWidth) || 0;
    const target = Math.max(0, lane.x - width / 2);
    if (typeof lanesEl.scrollTo === "function") {
      lanesEl.scrollTo({ left: target, behavior: prefersReducedMotion() ? "auto" : "smooth" });
    } else {
      lanesEl.scrollLeft = target;
    }
    ctrl.treeScrollLeft = target;
  }
  const laneEl = ctrl.treeEl?.querySelector?.(
    `[data-tree-lane="${escapeTreeAttr(wtId)}"][data-tree-top="1"]`,
  ) ?? ctrl.treeEl?.querySelector?.(`[data-tree-lane="${escapeTreeAttr(wtId)}"]`);
  laneEl?.scrollIntoView?.({
    block: "nearest",
    inline: "nearest",
    behavior: prefersReducedMotion() ? "auto" : "smooth",
  });
  highlightLaneDom(ctrl, "");
  if (matches.length) {
    matches.forEach((row, index) => {
      toggleExpand(ctrl, row.id, true, { scroll: index === 0 });
    });
  }
}

function countSharedWorkspaceRows(ctrl, associated) {
  const linked = new Set();
  for (const matches of associated.values()) {
    for (const row of matches) linked.add(row.id);
  }
  return ctrl.rows.filter((row) => !String(row.worktree_id ?? "").trim() && !linked.has(row.id)).length;
}

function buildTreeToolbar(ctrl, data) {
  const hidden = countOrZero(data?.hiddenCount);
  const toggle = h("button.sa-tree-toggle" + (ctrl.showClosed ? ".active" : ""), {
    type: "button",
    ariaPressed: String(Boolean(ctrl.showClosed)),
    title: "包含已汇入与已丢弃的历史 worktree",
    onclick: () => {
      ctrl.showClosed = Boolean(store(TREE_SHOW_CLOSED_KEY, !ctrl.showClosed));
      renderTree(ctrl);
      fetchSubagentTree(ctrl);
    },
  }, ctrl.showClosed ? "隐藏已汇入/丢弃" : `显示已汇入/丢弃${hidden > 0 ? ` (${hidden})` : ""}`);
  const refreshBtn = iconButton("refresh", "刷新分支树", () => {
    fetchSubagentTree(ctrl);
  }, "sa-tree-refresh");
  return h("div.sa-tree-toolbar", {},
    h("span.sa-tree-title", {}, "分支树"),
    hidden > 0 && !ctrl.showClosed
      ? h("span.sa-tree-hidden-hint", { title: "开启「显示已汇入/丢弃」可查看" }, `已隐藏 ${hidden}`)
      : null,
    h("span.spacer"),
    toggle,
    refreshBtn);
}

function buildTreeIndex(ctrl, { current, others, associated }) {
  const pillFor = (branch) => {
    const wtId = String(branch.worktreeId ?? "");
    const matches = associated.get(wtId) ?? [];
    const state = String(branch.state ?? "");
    const stats = treePillStats(branch);
    const overlaps = treePillOverlapCount(branch);
    const pill = h(`button.sa-tree-index-pill.is-${state || "unknown"}` + (ctrl.treeSelected === wtId ? ".is-selected" : ""), {
      type: "button",
      "data-tree-lane": wtId,
      title: treePillTitle(branch, matches),
      ariaPressed: String(ctrl.treeSelected === wtId),
      onclick: () => handleTreeBranchSelect(ctrl, branch, matches),
      onmouseenter: () => highlightLaneDom(ctrl, wtId),
      onmouseleave: () => highlightLaneDom(ctrl, ""),
    },
    h("span.sa-tree-dot", { ariaHidden: "true" }),
    h("span.sa-tree-pill-id", {}, treePillLabel(branch)),
    h("span.sa-tree-pill-state", {}, BRANCH_STATE_LABELS[state] || state || "未知"),
    stats ? h("span.sa-tree-pill-stats", {}, stats) : null,
    overlaps > 0 ? h("span.sa-tree-pill-warn", { title: "存在路径重叠告警" }, "⚠") : null);
    return pill;
  };
  const wrap = h("div.sa-tree-index", {});
  wrap.append(h("span.sa-tree-index-label", {}, "分支索引"));
  for (const branch of current) wrap.append(pillFor(branch));
  if (others.length) {
    wrap.append(h("button.sa-tree-others-toggle", {
      type: "button",
      ariaExpanded: String(Boolean(ctrl.treeShowOthers)),
      onclick: () => {
        ctrl.treeShowOthers = !ctrl.treeShowOthers;
        renderTree(ctrl);
      },
    }, h("span.sa-tree-others-chevron", { ariaHidden: "true" }, ctrl.treeShowOthers ? "▾" : "▸"),
    ` 其他会话/CLI worktree (${others.length})`));
    if (ctrl.treeShowOthers) {
      for (const branch of others) wrap.append(pillFor(branch));
    }
  }
  return wrap;
}

function buildTreeSvgNode(group, lane, node) {
  const nodeEl = svgEl("g", {
    class: `sa-tree-node type-${node.type}${node.pulse ? " is-active" : ""}${node.type === "commit" && node.isMerge ? " is-merge" : ""}${node.index === lane.nodes.length - 1 ? " is-top" : ""}`,
    "data-tree-lane": lane.worktreeId,
    "data-node-type": node.type,
    ...(node.index === lane.nodes.length - 1 ? { "data-tree-top": "1" } : {}),
  });
  const pulse = () => svgEl("circle", {
    class: "sa-tree-node-pulse", cx: node.x, cy: node.y, r: 6.5,
  });
  const label = (text) => {
    const textEl = svgEl("text", { class: "sa-tree-node-label", x: node.x + 6, y: node.y + 3 });
    textEl.textContent = text;
    return textEl;
  };
  const title = (text) => {
    if (!text) return null;
    const titleEl = svgEl("title");
    titleEl.textContent = text;
    return titleEl;
  };
  if (node.type === "commit") {
    if (node.pulse) nodeEl.append(pulse());
    nodeEl.append(svgEl("circle", {
      class: "sa-tree-node-dot", cx: node.x, cy: node.y, r: node.isMerge ? 3.8 : 3.2,
    }));
    nodeEl.append(title(`${node.short} ${node.subject}`));
  } else if (node.type === "dirty") {
    if (node.pulse) nodeEl.append(pulse());
    nodeEl.append(svgEl("circle", {
      class: "sa-tree-node-dot is-dirty", cx: node.x, cy: node.y, r: 3.6,
    }));
    nodeEl.append(label(node.label));
    const fileText = node.files?.length ? `\n${node.files.slice(0, 6).join("\n")}` : "";
    nodeEl.append(title(`${node.label}${fileText}`));
  } else if (node.type === "omitted") {
    nodeEl.append(svgEl("circle", {
      class: "sa-tree-node-dot is-omitted", cx: node.x, cy: node.y, r: 4.4,
    }));
    nodeEl.append(label(node.label));
    nodeEl.append(title(node.title || `另有 ${node.count} 条更早提交未展开`));
  } else if (node.type === "baseline") {
    nodeEl.append(svgEl("circle", {
      class: "sa-tree-node-dot is-baseline", cx: node.x, cy: node.y, r: 3.4,
    }));
    nodeEl.append(label("快照基线"));
    nodeEl.append(title(`快照基线 ${node.short}`));
  } else if (node.type === "empty") {
    nodeEl.append(svgEl("circle", {
      class: "sa-tree-node-dot is-empty", cx: node.x, cy: node.y, r: 2.8,
    }));
    nodeEl.append(label(node.label));
  }
  group.append(nodeEl);
}

function buildTreeBoard(ctrl, { layout, data, associated }) {
  ctrl.treeLayout = layout;
  const svg = svgEl("svg", {
    class: "sa-tree-svg",
    width: layout.width,
    height: layout.height,
    viewBox: `0 0 ${layout.width} ${layout.height}`,
    "aria-hidden": "true",
  });
  if (layout.mainRows.length >= 2) {
    svg.append(svgEl("line", {
      class: "sa-tree-main-rail",
      x1: layout.mainX, y1: layout.mainRows[0].y,
      x2: layout.mainX, y2: layout.mainRows[layout.mainRows.length - 1].y,
    }));
  }
  for (const row of layout.mainRows) {
    if (row.isHead) {
      svg.append(svgEl("circle", {
        class: "sa-tree-main-ring", cx: row.x, cy: row.y, r: 6,
      }));
    }
    svg.append(svgEl("circle", {
      class: `sa-tree-main-node${row.isMerge ? " is-merge" : ""}${row.isHead ? " is-head" : ""}`,
      cx: row.x, cy: row.y, r: row.isMerge ? 4 : 3.4,
    }));
  }
  for (const lane of layout.lanes) {
    const group = svgEl("g", {
      class: `sa-tree-lane is-${lane.state || "unknown"}${lane.offWindow || lane.commitsUnavailable ? " is-extended" : ""}`,
      "data-tree-lane": lane.worktreeId,
    });
    group.append(svgEl("line", {
      class: `sa-tree-rail${lane.state === "discarded" ? " is-discarded" : ""}${lane.offWindow || lane.commitsUnavailable ? " is-extended" : ""}`,
      x1: lane.x, y1: Math.min(lane.topY, lane.bottomY), x2: lane.x, y2: lane.bottomY,
    }));
    if (lane.fork?.path) {
      group.append(svgEl("path", { class: "sa-tree-fork-path", d: lane.fork.path }));
    } else if (lane.fork?.label) {
      const marker = svgEl("text", {
        class: "sa-tree-marker-text", x: lane.x + 5, y: Math.max(layout.padY + 10, lane.bottomY - 4),
      });
      marker.textContent = lane.fork.label;
      group.append(marker);
    }
    if (lane.merge?.drawn && lane.merge.path) {
      const mergePath = svgEl("path", {
        class: `sa-tree-merge-path${lane.merge.loop ? " is-loop" : ""}`,
        d: lane.merge.path,
      });
      const titleEl = svgEl("title");
      titleEl.textContent = lane.merge.label;
      mergePath.append(titleEl);
      group.append(mergePath);
    }
    for (const node of lane.nodes) buildTreeSvgNode(group, lane, node);
    svg.append(group);
  }

  const canvas = h("div.sa-tree-canvas", {
    style: `width:${layout.width}px;height:${layout.height}px`,
  });
  canvas.append(svg);
  for (const lane of layout.lanes) {
    const matches = associated.get(lane.worktreeId) ?? [];
    if (!matches.length) continue;
    const pills = h("div.sa-tree-pills", {
      style: `left:${lane.x + 4}px;top:${lane.pillY}px`,
    });
    for (const row of matches) {
      pills.append(h(`button.sa-tree-agent-pill.is-${row.status || "idle"}`, {
        type: "button",
        title: `${row.label}${row.description ? " · " + row.description : ""}\n点击展开并定位子代理卡片`,
        onclick: (event) => {
          event?.stopPropagation?.();
          ctrl.treeSelected = lane.worktreeId;
          highlightLaneDom(ctrl, "");
          toggleExpand(ctrl, row.id, true, { scroll: true });
        },
      }, statusGlyph(row.status), h("span.sa-tree-pill-label", {}, row.label)));
    }
    canvas.append(pills);
  }

  const lanesWrap = h("div.sa-tree-lanes", {
    onscroll: (event) => {
      ctrl.treeScrollLeft = event?.currentTarget?.scrollLeft ?? 0;
    },
  }, canvas);
  const mainCol = h("div.sa-tree-main", { style: `height:${layout.height}px` });
  const mainRef = data?.main?.ref || "HEAD";
  mainCol.append(h("div.sa-tree-main-head", {
    title: `主干 ${mainRef}`,
  }, `${mainRef}${data?.main?.detached ? " · detached" : ""}`));
  for (const row of layout.mainRows) {
    mainCol.append(h("div.sa-tree-main-row" + (row.isHead ? ".is-head" : "") + (row.isMerge ? ".is-merge" : ""), {
      style: `top:${row.y - layout.rowHeight / 2}px;height:${layout.rowHeight}px`,
      title: `${row.sha}\n${row.subject}`,
    },
    h("span.sa-tree-main-sha", {}, row.short || treeShortSha(row.sha)),
    h("span.sa-tree-main-subject", {}, row.subject || "(无提交说明)")));
  }
  if (!layout.mainRows.length) {
    mainCol.append(h("div.sa-tree-main-empty", {}, "主干暂无提交"));
  }
  return h("div.sa-tree-body", {}, lanesWrap, mainCol);
}

function renderTree(ctrl) {
  if (!ctrl.treeEl) return;
  if (ctrl.mode !== "tree") {
    ctrl.treeEl.hidden = true;
    return;
  }
  ctrl.treeEl.hidden = false;
  const prevLanes = $(".sa-tree-lanes", ctrl.treeEl);
  const prevScrollLeft = prevLanes ? prevLanes.scrollLeft : ctrl.treeScrollLeft;
  const data = ctrl.treeData;
  const branches = data?.available && Array.isArray(data.branches) ? data.branches : [];
  const toolbar = buildTreeToolbar(ctrl, data);
  if (!data || !data.available) {
    ctrl.treeEl.replaceChildren(
      toolbar,
      h("p.sa-tree-note", { role: "status" }, data ? treeStatusText(data) : "正在加载分支树…"),
    );
    return;
  }
  if (!branches.length) {
    const hidden = countOrZero(data.hiddenCount);
    const text = !ctrl.showClosed && hidden > 0
      ? `已隐藏 ${hidden} 个已汇入/丢弃分支，可开启「显示已汇入/丢弃」查看`
      : "仓库暂无 worktree 分支";
    ctrl.treeEl.replaceChildren(toolbar, h("p.sa-tree-note", { role: "status" }, text));
    return;
  }
  const associated = associateBranchRows(ctrl.rows, branches);
  const associatedIds = new Set(associated.keys());
  const { current, others } = groupTreeBranches(branches, { associatedIds });
  const visibleBranches = [...current, ...(ctrl.treeShowOthers ? others : [])];
  const indexEl = buildTreeIndex(ctrl, { current, others, associated });
  const sharedCount = countSharedWorkspaceRows(ctrl, associated);
  const sharedEl = sharedCount > 0
    ? h("div.sa-tree-shared", {},
      h("span.sa-tree-shared-dot", { ariaHidden: "true" }),
      `另有 ${sharedCount} 个共享工作区子代理（未独立建分支，见下方卡片）`)
    : null;
  if (!visibleBranches.length) {
    ctrl.treeEl.replaceChildren(
      toolbar,
      indexEl,
      h("p.sa-tree-note", { role: "status" }, "当前会话没有匹配的分支，展开「其他会话/CLI worktree」可查看仓库其余 worktree"),
      sharedEl,
    );
    return;
  }
  const layout = computeTreeLayout({ ...data, branches: visibleBranches });
  const board = buildTreeBoard(ctrl, { layout, data, associated });
  ctrl.treeEl.replaceChildren(toolbar, indexEl, board, sharedEl);
  const lanesEl = $(".sa-tree-lanes", ctrl.treeEl);
  if (lanesEl) lanesEl.scrollLeft = prevScrollLeft || 0;
  highlightLaneDom(ctrl, "");
}

function canFetchTree(ctrl) {
  return Boolean(ctrl && ctrl.mode === "tree" && ctrl.container && ctrl.container.offsetParent !== null);
}

function scheduleTreeRefresh(ctrl, delay = TREE_DEBOUNCE_MS) {
  if (!ctrl || !canFetchTree(ctrl)) return;
  if (ctrl.treeTimer) clearTimeout(ctrl.treeTimer);
  ctrl.treeTimer = setTimeout(() => {
    ctrl.treeTimer = 0;
    fetchSubagentTree(ctrl);
  }, Math.max(0, Number(delay) || 0));
}

async function fetchSubagentTree(ctrl) {
  if (!ctrl || !canFetchTree(ctrl)) return null;
  const session = ctrl.session || state.meta?.id || "";
  if (!session) return null;
  if (ctrl.treeTimer) {
    clearTimeout(ctrl.treeTimer);
    ctrl.treeTimer = 0;
  }
  const seq = ++ctrl.treeSeq;
  if (!ctrl.treeData) renderTree(ctrl);
  let data;
  try {
    const raw = await api.call("worktree.tree", {
      session,
      includeAll: ctrl.showClosed,
      mainLimit: 20,
      branchLimit: 50,
    });
    data = normalizeTreeData(raw);
  } catch (error) {
    data = {
      available: false,
      reason: "rpc_failed",
      message: `分支树加载失败：${error?.message || "请求异常"}`,
      main: null,
      hiddenCount: 0,
      branches: [],
    };
  }
  if (seq !== ctrl.treeSeq || ctrl.session !== session) return null;
  if (!ctrl.container?.isConnected) return null;
  ctrl.treeLoading = false;
  ctrl.treeData = data;
  if (ctrl.mode !== "tree") return data;
  renderTree(ctrl);
  syncBody(ctrl);
  return data;
}

/** 拉取当前会话的 worktree 树（tree 模式且面板可见时才发 RPC）；默认立即执行。 */
export function refreshSubagentTree(container, { force = true } = {}) {
  if (!container) return Promise.resolve(null);
  const ctrl = ensureController(container);
  if (!ctrl.session) ctrl.session = state.meta?.id ?? "";
  if (!canFetchTree(ctrl)) return Promise.resolve(null);
  if (!force) {
    scheduleTreeRefresh(ctrl, TREE_DEBOUNCE_MS);
    return Promise.resolve(null);
  }
  if (ctrl.treeTimer) {
    clearTimeout(ctrl.treeTimer);
    ctrl.treeTimer = 0;
  }
  return fetchSubagentTree(ctrl);
}

function resetTreeState(ctrl) {
  ctrl.treeSeq += 1;
  if (ctrl.treeTimer) {
    clearTimeout(ctrl.treeTimer);
    ctrl.treeTimer = 0;
  }
  ctrl.treeData = null;
  ctrl.treeLoading = false;
  ctrl.treeSelected = "";
  ctrl.treeShowOthers = false;
  ctrl.treeScrollLeft = 0;
  ctrl.treeLayout = null;
  ctrl.treeVisible = false;
}

function buildShell(ctrl) {
  ctrl.headerEl = h("div.sa-header");
  ctrl.topoSvg = svgEl("svg", { class: "sa-topo-svg", "aria-hidden": "true" });
  ctrl.topoMaster = h("div.sa-topo-master", {},
    h("span.sa-topo-master-dot", { ariaHidden: "true" }),
    h("span", {}, "主代理"),
    h("span.sa-topo-master-count", {}, "0"));
  ctrl.topoNodesEl = h("div.sa-topo-nodes");
  ctrl.topoEl = h("div.sa-topo", { hidden: true },
    ctrl.topoSvg,
    h("div.sa-topo-master-row", {}, ctrl.topoMaster),
    ctrl.topoNodesEl);
  ctrl.treeEl = h("div.sa-tree", { hidden: true });
  ctrl.progressEl = h("div.sa-progress", { hidden: true });
  ctrl.bodyEl = h("div.sa-body");
  ctrl.emptyEl = h("div.sa-empty", { hidden: true },
    h("div.sa-empty-icon", { ariaHidden: "true" }, icon("agents")),
    h("div.sa-empty-title", {}, "还没有子代理"),
    h("p.sa-empty-hint", {}, "主代理委派子任务或使用 /swarm 时，实时进度与内部调用会显示在这里。"));
  ctrl.rootEl = h("div.sa-root", {},
    ctrl.headerEl,
    h("div.sa-scroll", {}, ctrl.topoEl, ctrl.treeEl, ctrl.progressEl, ctrl.bodyEl, ctrl.emptyEl));
  ctrl.container.replaceChildren(ctrl.rootEl);
}

function syncBody(ctrl) {
  const modeChanged = ctrl.renderedMode !== ctrl.mode;
  const isEmpty = ctrl.rows.length === 0;
  if (isEmpty) {
    ctrl.bodyEl.hidden = true;
    ctrl.emptyEl.hidden = ctrl.mode === "tree";
    ctrl.progressEl.hidden = true;
    ctrl.topoEl.hidden = true;
    stopTopoObserver(ctrl);
    ctrl.cardRefs.clear();
    ctrl.bodyEl.replaceChildren();
    ctrl.renderedMode = ctrl.mode;
    ctrl.renderedEmpty = true;
    return;
  }
  ctrl.bodyEl.hidden = false;
  ctrl.emptyEl.hidden = true;

  const targetKind = ctrl.mode === "dsh" ? "lane" : "card";
  if (modeChanged || ctrl.renderedEmpty === true) {
    // 切换模式时重建卡片/泳道外壳，但保留已展开的 runner.el 与轮询状态
    ctrl.cardRefs.clear();
    if (ctrl.mode === "dsh") {
      const table = h("div.sa-table", {},
        h("div.sa-table-head", {},
          h("span.sa-col-name", {}, "代理"),
          h("span.sa-col-phase", {}, "阶段"),
          h("span.sa-col-action", {}, "实时动作"),
          h("span.sa-col-metrics", {}, "耗时 / Tok")));
      const list = h("div.sa-lanes");
      table.append(list);
      ctrl.bodyEl.replaceChildren(table);
    } else {
      ctrl.bodyEl.replaceChildren(h("div.sa-cards"));
    }
    ctrl.renderedMode = ctrl.mode;
    ctrl.renderedEmpty = false;
  }

  const host = ctrl.mode === "dsh" ? $(".sa-lanes", ctrl.bodyEl) : $(".sa-cards", ctrl.bodyEl);
  if (!host) return;

  const nextIds = new Set(ctrl.rows.map((r) => r.id));
  for (const [id, refs] of [...ctrl.cardRefs.entries()]) {
    if (!nextIds.has(id)) {
      refs.root.remove();
      ctrl.cardRefs.delete(id);
    }
  }
  for (const [id] of [...ctrl.traces.entries()]) {
    if (!nextIds.has(id)) {
      stopTrace(ctrl, id, { remove: true });
      ctrl.expandedIds.delete(id);
    }
  }

  const orderedNodes = [];
  for (const row of ctrl.rows) {
    let refs = ctrl.cardRefs.get(row.id);
    if (!refs || refs.kind !== targetKind) {
      refs = targetKind === "lane" ? createLane(ctrl, row) : createCard(ctrl, row);
      ctrl.cardRefs.set(row.id, refs);
    } else if (targetKind === "lane") {
      updateLane(ctrl, refs, row);
    } else {
      updateCard(ctrl, refs, row);
    }
    orderedNodes.push(refs.root);
  }

  // 仅在顺序变化时重排 DOM，最大限度保留动画相位与焦点
  let needsReorder = host.children.length !== orderedNodes.length;
  if (!needsReorder) {
    for (let i = 0; i < orderedNodes.length; i++) {
      if (host.children[i] !== orderedNodes[i]) {
        needsReorder = true;
        break;
      }
    }
  }
  if (needsReorder) {
    orderedNodes.forEach((node, idx) => {
      if (host.children[idx] !== node) host.insertBefore(node, host.children[idx] ?? null);
    });
  }
}

function render(ctrl) {
  ctrl.rootEl.dataset.mode = ctrl.mode;
  renderHeader(ctrl);
  renderTopo(ctrl);
  renderTree(ctrl);
  if (ctrl.mode === "swarm") renderProgress(ctrl);
  else ctrl.progressEl.hidden = true;
  syncBody(ctrl);
  syncElapsedTimer(ctrl);
}

function switchMode(ctrl, nextMode) {
  if (!VALID_MODES.has(nextMode) || ctrl.mode === nextMode) return;
  const prevMode = ctrl.mode;
  ctrl.mode = store(STORE_MODE_KEY, nextMode);
  if (prevMode === "tree" && ctrl.treeTimer) {
    clearTimeout(ctrl.treeTimer);
    ctrl.treeTimer = 0;
  }
  render(ctrl);
  if (nextMode === "tree" && canFetchTree(ctrl)) scheduleTreeRefresh(ctrl, TREE_DEBOUNCE_MS);
}

function findFocusRow(rows, target) {
  if (!target) return null;
  if (target.id) {
    const exact = rows.find((r) => r.id === target.id);
    if (exact) return exact;
  }
  if (target.label) {
    const matches = rows.filter((r) => r.label === target.label);
    return matches.find((r) => r.status === "running") ?? matches[0] ?? null;
  }
  return null;
}

function consumePendingFocus(ctrl) {
  const target = ctrl.pendingFocus;
  if (!target) return false;
  if (target.session && target.session !== ctrl.session) return false;
  const row = findFocusRow(ctrl.rows, target);
  if (!row) return false;
  ctrl.pendingFocus = null;
  toggleExpand(ctrl, row.id, true, { scroll: true });
  return true;
}

/** 按 id 或 label 选中、展开并滚动到对应子代理；数据未到达时先登记待定位目标。 */
export function focusSubagent(target, container) {
  if (!container || !target || (!target.id && !target.label)) return false;
  const ctrl = ensureController(container);
  const activeSession = state.meta?.id ?? "";
  const targetSession = String(target.session ?? activeSession);
  if (ctrl.session !== activeSession) {
    stopAllTraces(ctrl, { remove: true });
    ctrl.expandedIds.clear();
    ctrl.selectedId = "";
    ctrl.elapsedBase.clear();
    ctrl.cardRefs.clear();
    ctrl.rows = [];
    ctrl.session = activeSession;
    resetTreeState(ctrl);
  }
  ctrl.pendingFocus = {
    id: String(target.id ?? ""),
    label: String(target.label ?? ""),
    session: targetSession,
  };
  return consumePendingFocus(ctrl);
}

/**
 * 渲染重设计后的子代理实时可视化面板。
 * 保持键盘焦点、已展开的内部调用轮询、滚动位置与平滑计时。
 */
export function showSubagents(rows, container) {
  if (!container) return;
  const ctrl = ensureController(container);
  const hadFocus = container.contains(document.activeElement);
  const activeSession = state.meta?.id ?? "";

  if (ctrl.session !== activeSession) {
    stopAllTraces(ctrl, { remove: true });
    ctrl.expandedIds.clear();
    ctrl.selectedId = "";
    if (ctrl.pendingFocus?.session && ctrl.pendingFocus.session !== activeSession) {
      ctrl.pendingFocus = null;
    }
    ctrl.elapsedBase.clear();
    ctrl.cardRefs.clear();
    ctrl.session = activeSession;
    resetTreeState(ctrl);
  }

  const list = Array.isArray(rows) ? rows.map(normalizeRow) : [];
  ctrl.rows = list;

  const now = performance.now();
  const runningIds = new Set();
  for (const row of list) {
    if (row.status === "running" && row.elapsed !== null) {
      runningIds.add(row.id);
      ctrl.elapsedBase.set(row.id, { serverElapsed: row.elapsed, syncedAt: now });
    }
  }
  for (const id of [...ctrl.elapsedBase.keys()]) {
    if (!runningIds.has(id)) ctrl.elapsedBase.delete(id);
  }

  if (!ctrl.rootEl || ctrl.rootEl.parentElement !== container) {
    buildShell(ctrl);
  }

  render(ctrl);
  consumePendingFocus(ctrl);

  const visible = container.offsetParent !== null;
  if (ctrl.mode === "tree") {
    ctrl.treeVisible = visible;
    if (visible) scheduleTreeRefresh(ctrl, TREE_DEBOUNCE_MS);
  } else {
    ctrl.treeVisible = visible;
  }

  if (hadFocus && !container.contains(document.activeElement)) {
    container.focus({ preventScroll: true });
  }
}
