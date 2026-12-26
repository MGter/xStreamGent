# 0035：会话日志存储适配层与封存压缩

- **日期**：2026-12-26
- **状态**：已实施（Phase 1–3，分支 `feat/session-log-compression`）
- **关联**：[设计稿 0023](../designs/0023-session-log-compression.md)、`docs/requirements.md` R-0050

## 背景

会话 JSONL 只追加明文，`~/.xsgent/sessions/` 已达 ~100 MB（单会话最大 2.9 MB）；明文会话日志可压缩到 20–30%，但热写路径要求 O(1) 追加、多进程 `O_APPEND` 与逻辑流不可变（`compaction` 也不删原始事件），不能简单整文件重压或逐行压缩帧。

## 决策

1. **逻辑明文流 + 物理分段**：活跃段保持 `<id>.jsonl` 明文追加（零压缩开销）；完整行超过阈值（默认 1 MiB）时封存为 `<id>/archive/seg-NNNNNN.jsonl.{zst,gz}`，清单 `manifest.json` 原子提交；封存后活跃文件截为空（不保留热尾巴）。
2. **逻辑偏移**：封存段明文 + 活跃未封存内容拼成连续逻辑字节流，`synced_offset` / 64B `tail_sig` / 增量续播全部沿用；段明文有 16 MiB 进程内 LRU 缓存。
3. **适配层**：新增 `src/xsgent/agent/storage/`（`LocalSessionLog` / `SessionLog` 协议 / `manifest` / `codec` / `locks` / `config`）；`SessionStore` 对外 API 不变并转接 `iter_lines` / `read_events` / `export_plaintext` / `fingerprint` 等，迁移用量扫描、审计、导出、Web 指纹/快照缓存、离线分支日志等所有直接读 `.jsonl` 的位置。
4. **崩溃一致性**：先写段、再提交清单（记录 `pending_head_sha256`），最后原子替换活跃文件并归一化清单；两个崩溃窗口分别由待截前缀签名跳过 / 已截断判定兜底，读路径不写文件；写/维护入口幂等修复。
5. **并发**：追加取共享锁（`<id>.io.lock` `flock`），封存取独占锁（非阻塞，忙则跳过）；租约锁 `.lock` 语义不变。
6. **codec 可选依赖**：`[storage] compression = auto|zstd|gzip|off`，`auto` 优先 zstd（新增可选依赖 `xsgent[storage]`，Python 3.14+ 可用标准库 `compression.zstd`），缺库写端回退 gzip；读 zstd 段缺库抛带安装提示的 `CodecUnavailableError`；`seal_bytes` / `seal_hard_bytes` 可配。旁路目录（`branches/`、`swarm/`、`tool-outputs/`）暂不压缩。
7. **触发与工具**：回合结束（非 cancelled，后台线程非阻塞）自动封存；每轮模型调用前检查 8 MiB 硬阈值；CLI 新增 `xsgent sessions compact|verify|export|decompress`（`sessions` 无子命令仍列会话）。`decompress` 可回退为单一明文文件以便旧版本读取。
8. **清单摘要**：`manifest.json` 的 `summaries` 保存 `session_index` / `usage_overview` 快照（带版本与 `covered_bytes`），冷扫描直接读清单并仅增量扫描尾部（`iter_lines_from`），无法校验时自动回退全量扫描；`sessions compact` 封存前预热摘要，回合结束自动封存写 `session_index`。

## 取舍与后果

- **实测**（真实 217 个会话副本，日志本体 85.71 MB，含清单摘要）：阈值模式日志降至 60.82 MB（71.0%），冷列表 139.3 ms（-40% vs 明文 234.2 ms）、冷用量 290.1 ms（-41% vs 493.5 ms）；`--force` 全量降至 21.68 MB（25.3%），冷列表 36.0 ms（-85%）、冷用量 223.0 ms（-55%），冷加载中位 +3.7–5.0 ms（gzip 解压）。zstd-3 压缩比 21.6%、解压更快（vs gzip 25.4%，读 154 vs 180 ms）。
- **不选整文件重压**：追加会变成 O(n)。
- **不选逐行 zstd frame**：小事件帧头开销高且把压缩算力放进热写路径。
- **不选 SQLite 单库**：需重写全部直接读 JSONL 的审计/扫描/导出工具并失去直接 grep/导出证据属性。
- **升级注意**：压缩后的会话只能由新版读取，回退旧版前先运行 `xsgent sessions decompress <id>` 或 `sessions export <id> --out <file>`。
