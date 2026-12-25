# 设计稿 0014：Web 界面全面重构与交互升级（Antigravity 风格、凹角标签面板、头像与文件粘贴、子代理实况）

- **日期**：2026-12-25
- **关联需求**：`docs/requirements.md` R-0046（覆盖 10 项 Web 端视觉与交互需求）
- **状态**：已实现并验收

---

## 1. 目标与背景

在三栏工作台（左侧项目与会话 / 中间对话画布 / 右侧自由布局检查器）基础上，系统性解决以下体验痛点并统一整站视觉语言：

1. **整体 UI 按 Antigravity 风格重构**：统一深/浅双主题表面层级（黑曜石深色 `#0d0f13` 与雪花石浅色 `#f8f9fb`）、微透明细线分隔、分层卡片对比（`--sidebar` 凹槽 → `--surface` 面板主体 → `--card-inner` 内部卡片 → `--inset` 代码/终端/输入井）以及终端配色同步。
2. **对话气泡重设计 + 自定义头像**：去除旧版硬边框与 CSS 双层 `border` 三角缝隙，改为齐顶圆角方头像（`36×36px`）、昵称对齐、无缝 SVG 气泡尖角；支持在对话框直接点击任意头像或在「设置 → 身份」更换「我」与「xSgent」的头像（上传裁剪、粘贴、内置预设、恢复默认，持久化在 `~/.xsgent/avatars/`）。
3. **Web 聊天直接粘贴/拖入/选择任意文件与图片**：不仅支持截图/图片，也支持剪贴板粘贴、拖拽或按钮选择任意非图片文件（代码、日志、PDF、表格、压缩包等），上传至会话专属目录 `~/.xsgent/uploads/<session_id>/`，小 UTF-8 文本自动内联，大文件/二进制保留路径供工具读取。
4. **右侧面板 `+` 默认合并标签页 + 方案 A 凹角文件夹一体结构**：点击 `+` 或打开新面板默认并入当前激活标签组，仅在主动拖拽到上下左右边缘时分屏；单面板与多标签统一采用凹角反圆角 SVG（10×10）衔接激活标签与圆角内容主体，无底边割裂。
5. **左右侧栏一致的逐级 Esc 退回与关闭链**：
   - 右侧栏：子视图（预览/搜索）→ 多面板时连续按 Esc 逐个删除当前面板（焦点移至剩余面板容器，不被搜索框劫持）→ 仅剩最后 1 个面板时退回「新建」界面 → 再按 Esc 关闭右侧栏并将焦点还给对话。
   - 左侧会话窗：清搜索词 → 搜索框失焦留在本栏 → 退回已归档视图 → 再按 Esc 关闭左侧栏并将焦点还给对话。
6. **按 Session 独立维护右侧面板规则**：每个会话独立记忆右侧栏开关状态与分割/标签树布局（`localStorage` 即时缓存 + `~/.xsgent/web-panels.json` 后端持久化，LRU 上限 200 条），切换会话与重启后自动按原规则恢复。
7. **子代理实时动画可视化面板**：默认采用「融合版」（顶部主→子 SVG 动态流动拓扑条 + 下方实况任务卡片流），右上角可实时切换 `融合 / 卡片 / 指挥台`；展示脉冲状态环、阶段微动效、当前执行的工具与参数、扫描进度光束、最近工具步骤胶囊、平滑 1 秒计时及点击原地展开内部调用追踪。

---

## 2. 架构与数据契约

### 2.1 头像存储与同步
- **落盘**：`~/.xsgent/avatars/{user,agent}.{png,jpg,webp,gif}`（`src/xsgent/persona.py`，魔数校验 + ≤ 2 MB + 原子替换并清理旧后缀）。
- **HTTP**：`GET /api/avatar/{role}`（Cookie 鉴权，返回强缓存头，URL 带 `?v=<mtime_ns>` 防缓存陈旧）。
- **WebSocket RPC**：`hello` 下发 `avatars`；`avatar.set` / `avatar.clear` 修改后向所有已连接客户端广播 `{"type": "avatars", "avatars": ...}`，前端原地刷新所有已挂载 `.chat-avatar` 与预览框。

### 2.2 Web 任意文件与图片粘贴/上传
- **HTTP**：`POST /api/chat-upload?session=<id>&name=<filename>`（Cookie 鉴权 + 同源校验 + 流式体积上限 `50 MB`），原子写入 `~/.xsgent/uploads/<session_id>/`。
- **安全边界**：`op_input` 解析 `kind: "file"` 附件时仅接受 `uploadName`（禁止 `/`、`\`、`..` 及跨目录路径），严格校验其位于当前会话的 `uploads/<session_id>/` 内后再调用 `attachment_from_path`。
- **暂存区往返**：`Attachment.upload_name` 随 `payload()` 序列化，支持运行中放入暂存区后 `take` / `take_all` 完整还原图片与文件附件。

### 2.3 按会话独立右侧面板持久化
- **后端**：`src/xsgent/app/preferences.py` 提供 `load_web_panels()` / `save_web_panel()` 读写 `~/.xsgent/web-panels.json`（LRU 200）；`hub.py` 在 `hello` 下发 `sessionPanels`，新增 `panels.save` RPC。
- **前端**：`Inspector` 以 `right-panels-v1` 存本地并与 `hello.sessionPanels` 按 `updatedAt` 合并；切会话时调用 `inspector.switchSession(sessionId, { defaultOpen })`，未建档新会话默认使用单个「新建」面板，不串用其他会话的目录/Git/终端。

### 2.4 子代理实时遥测与可视化
- **后端**：`hub.py` 的 `_subagent_rows` 在兼容既有字段基础上，新增 `role`、`phase`、`phaseKind`、`detail`、`startedAt`、`duration`、`turnCount`、`toolCount`、`recentTools`（近 5 步含成功/运行/错误状态）、`lastOutput`、`isSwarm`（仅检查内存中的活跃子会话，不增加磁盘 I/O，保持已完成项零抖动）。
- **前端**：`src/xsgent/web/static/js/subagents.js` 采用 `WeakMap` 控制器按 `row.id` 增量更新 DOM，不打断动画相位与滚动位置，展开态串行轮询 `subagent` RPC（700ms），收起/卸载/完成后自动停止，并完整遵循 `prefers-reduced-motion`。

---

## 3. 主要改动文件

- **后端**：`src/xsgent/persona.py`、`src/xsgent/attachments.py`、`src/xsgent/app/preferences.py`、`src/xsgent/web/server.py`、`src/xsgent/web/hub.py`
- **前端**：`src/xsgent/web/static/app.css`、`src/xsgent/web/static/js/{avatars,subagents,chat,dialogs,layout,inspector,panels,app,terminal,util}.js`
- **测试**：`tests/test_web_ui_upgrades.py`
