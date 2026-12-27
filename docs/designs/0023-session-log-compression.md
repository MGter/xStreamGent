# 设计稿 0023：会话日志压缩与存储适配层

- **日期**：2026-12-26
- **状态**：Phase 1–3 已完成并合入 `master`（提交 `3844aa4` / `2270522`，含真实会话副本基准；对应需求 `R-0050`）
- **关联**：`docs/designs/0015-ui-and-session-loading-perf.md`（会话加载性能基线）

---

## 1. 背景与现状

### 1.1 实测数据（本机 `~/.xsgent/sessions/`）

- 总量 `95 MB`，单会话最大 `2.9 MB`，典型大文件 `1.5–2.3 MB`。
- 单个大文件（648 KB 样本）压缩实测：
  - `zstd -3`：**21%**（141 KB）
  - `zstd -19`：**18%**（117 KB）
  - `gzip -6`：**31%**（202 KB）
- 字节构成（2.9 MB 会话）：`message` 68%（含工具输出的整段原文）、`tool/executed` 14%、`llm/call` 10%、`usage` 4%，其余事件 < 2%。
  → 大头是可压缩性极高的重复 JSON 结构与代码/日志文本，zstd 收益显著。

### 1.2 现有存储约束（必须保留的不变量）

`src/xsgent/agent/session.py` 的设计契约：

1. **append-only 明文 JSONL**，每行一个事件，一行一次 `O_APPEND` 写入（多进程并发追加不会交错，`session.py:2428-2453`）。
2. **逻辑内容不可变**：压缩检查点（`{"type": "compaction", ...}`）也不删除原始消息事件，日志是完整证据（`session.py:18-20`）。
3. **增量加载**：`_CachedSession` 记 `synced_offset` 字节偏移 + 64 字节 `tail_sig`，尾部追加时只解析新增字节（`session.py:2784-2827`）；`read_external_changes` 同样按字节偏移读（`session.py:2470-2492`）。
4. **列表索引**：`list_sessions()` 按文件 `(mtime_ns, size, ino)` 校验缓存，索引落盘到 `~/.xsgent/cache/sessions-index-<hash>.json`（`session.py:2344-2720`）。
5. **旁路目录**：`<id>/`（按 `path_for(id).with_suffix("")` 计算）已存放 `branches/`、`swarm/`、`tool-outputs/`，导出器会把它们一起打包。
6. **多进程**：CLI / TUI / Web 可同时写同一会话，独占由租约 `<id>.lock`（leas）保证的是"同一时间只跑一个回合"，不等于"只有一个写者"。

### 1.3 直接读/列原始 `.jsonl` 的位置（迁移面）

| 位置 | 行为 | 影响 |
|---|---|---|
| `agent/session.py` | `load` / `read_external_changes` / `list_*` / `create` / `discard_if_blank` | 核心，需走适配层 |
| `app/view/usage_overview.py:343,669` | `glob("*.jsonl")` + 逐行字节级扫描（正则快路径） | 压缩后不能直接逐行读 |
| `app/audit/aggregator.py:456,545` | `read_jsonl(path)` | 需解压流 |
| `app/audit/to_eval.py:30-42` | `read_text().splitlines()` | 需解压流 |
| `app/audit/exporter.py:185-207` | `read_text()` 脱敏后打包成 `sessions/<id>.jsonl` | 导出期望明文 JSONL |
| `app/audit/events.py:853` | `read_jsonl(store.path_for(cid))` | 同上 |
| `web/server.py:465`、`web/hub.py:909` | 用 `path_for().is_file()/stat()` 做存在性与新鲜度判断 | 需要统一"文件指纹" |
| `tests/*`（13 个文件） | 直接写/读 `*.jsonl` | 适配层要保留 `.jsonl` 活跃文件形态 |

---

## 2. 目标与非目标

**目标**
- 冷会话落盘体积降到约 **20–30%**（zstd）/ **30–35%**（gzip 回退）。
- 热路径写延迟**不退化**：单条事件追加仍 O(1)、仍是跨进程单行追加语义。
- 会话内容在**逻辑上仍是同一条 JSONL 流**：事件顺序、重放语义、审计证据完整性与现有导出格式不变。
- 在 SessionStore 之下引入**存储适配层**，把"物理编码/分段/锁"与上层会话逻辑解耦，后续换 codec / 换分块策略只改适配层。
- 压缩后端做成**可选依赖、按需加载**：缺失时有回退和清晰的安装提示。

**非目标（本稿不做）**
- 不重新设计上下文压缩（`compaction`）语义。
- 不改旁路目录（`branches/`、`swarm/`、`tool-outputs/`）的编码；后续可复用同一 codec。
- 不引入数据库（SQLite 方案见 §8 取舍）。
- 不做加密 / 内容级去重。

---

## 3. 方案总览：逻辑明文流 + 物理分段

核心思路：**热写保持明文追加，冷数据按块封存压缩**。上层只看见一条连续的"逻辑明文流"，适配层负责把逻辑流映射到磁盘上的 0..N 个压缩段 + 1 个活跃明文段。

### 3.1 目录布局（旁路目录内扩展，不新增顶层文件）

```
<sessions_dir>/
  20261226-173242-478911.jsonl              # 活跃段：明文 append-only（当前文件本体）
  20261226-173242-478911.lock               # 现有租约锁（不动）
  20261226-173242-478911.io.lock            # 新增：读写锁（共享=追加，独占=封存）
  20261226-173242-478911/
    archive/
      manifest.json                          # 封存清单（原子替换）
      seg-000001.jsonl.zst                   # 封存段（逐个不可变）
      seg-000002.jsonl.zst
    branches/ swarm/ tool-outputs/           # 现有旁路目录（不动）
```

- 小会话（活跃文件 < `seal_bytes`）**完全保持现状**：只有 `<id>.jsonl`，没有 `archive/`，行为与今天逐字节一致 → 现有测试、老会话零迁移。
- 活跃段永远是**完整行的明文 JSONL**，`grep`/调试可直接看；这是"热尾巴"。
- 活跃段超过阈值时，把其中**已完整的行前缀**压成一个新的不可变封存段，已封存前缀可立即回收（截掉）。

### 3.2 逻辑字节流与偏移映射

定义逻辑流 = `seg-000001` 明文 + `seg-000002` 明文 + … + 活跃段（去掉已封存前缀）。

- 所有现有"字节偏移"语义（`synced_offset`、`tail_sig`、增量续播、`read_external_changes`）**原样保留，只是偏移从"物理文件偏移"升级为"逻辑偏移"**，跨封存边界依然单调。
- `manifest.json`：

```json
{
  "v": 1,
  "session_id": "20261226-173242-478911",
  "sealed_bytes": 2097152,
  "active_base": 0,
  "segments": [
    {
      "file": "archive/seg-000001.jsonl.zst",
      "codec": "zstd",
      "plain_bytes": 1048576,
      "compressed_bytes": 223344,
      "plain_sha256": "…",
      "first_seq": 1,
      "events": 1234,
      "created_at": "2026-12-26T18:10:00+08:00"
    }
  ],
  "updated_at": "…"
}
```

- 语义：
  - `sealed_bytes`：逻辑流中已被封存段覆盖的前缀长度（总是落在行边界）。
  - `active_base`：活跃文件第 0 字节对应的逻辑偏移；正常情况下等于 `sealed_bytes`。若"清单已提交但活跃文件尚未截掉旧前缀"（崩溃窗口，见 §5.3），则 `active_base < sealed_bytes`，读取方按 `逻辑偏移 → active 文件偏移 = off - active_base` 跳过重叠区间即可，**读路径永不写文件**；由下一次独占锁维护（追加/封存/CLI）幂等地补齐。
  - 无 `manifest.json` → 视为 `sealed_bytes=0, segments=[]` 的纯明文会话，完全走现有路径。

### 3.3 活跃段什么时候封存

| 触发 | 场景 | 锁策略 |
|---|---|---|
| 回合结束（`turn/completed` 写入后） | 主路径：拥有会话的进程顺手封存 | 尝试独占，拿不到就跳过 |
| `xsgent sessions compact [--id] [--all]` | 手动/脚本批量整理 | 独占，忙则跳过并报告 |
| 活跃文件 ≥ `seal_hard_bytes`（默认 8 MiB）时在工具边界触发 | 极端长回合防单文件膨胀 | 尝试独占 |
| 旧会话无 `archive/` | 用户显式 `--all` 才批量压缩，不自动扫目录 | 同上 |

封存把活跃文件里**所有完整行**（按最后一个 `\n` 切）压成一段；最后一条未换行的半行（写到一半崩溃的残留）留在活跃文件里不参与封存。

---

## 4. 存储适配层设计

### 4.1 分层位置

```
Session / SessionStore（现有上层 API 不变）
        │  只传"事件字典 / 逻辑光标"，不关心编码
        ▼
SessionLog（适配层协议，新）
        ├── Codec（raw / gzip / zstd，可选依赖）
        ├── Manifest（段清单 + 逻辑偏移 → 物理位置）
        ├── Sealing（封存 + 崩溃恢复）
        └── FileLock（共享/独占跨平台锁）
        ▼
文件系统
```

### 4.2 模块划分（新增包 `src/xsgent/agent/storage/`）

- `storage/__init__.py`：`SessionLog` 协议、`open_session_log(root)` 工厂。
- `storage/codec.py`：三种 codec（`raw` / `gzip` / `zstd`）的 `compress/decompress`；按扩展名或魔数注册；zstd 懒加载，缺失时抛出带安装提示的 `CodecUnavailableError`。
- `storage/manifest.py`：清单数据结构、原子读写（tmp + `os.replace`）、逻辑偏移定位、段缓存。
- `storage/segmented.py`：`SegmentedJsonlLog`——追加、封存、读取、维护；`PlainJsonlLog`（无封存时的等价实现，便于先做纯重构）。
- `storage/locks.py`：`shared_lock` / `exclusive_lock`（Linux `fcntl.flock`、Windows `msvcrt.locking`，无法提供 RW 锁的平台退化为"仅显式 CLI 封存 + 进程内锁"）。

### 4.3 对外接口（会话层只依赖这些）

```python
class SessionLog(Protocol):
    def append(self, session_id: str, event: dict) -> None: ...
    def load(self, session_id: str) -> tuple[list[dict], Cursor]: ...   # 全量重放
    def read_since(self, session_id: str, cursor: Cursor) -> tuple[list[str], Cursor]: ...
    def iter_lines(self, session_id: str) -> Iterator[bytes]: ...        # 逻辑明文行流（扫描/审计/导出）
    def export_plaintext(self, session_id: str) -> bytes: ...            # 脱敏导出用完整明文
    def exists(self, session_id: str) -> bool: ...
    def fingerprint(self, session_id: str) -> FileFingerprint: ...       # 缓存新鲜度统一入口
    def seal_if_needed(self, session_id: str, *, force: bool = False) -> SealResult: ...
    def delete(self, session_id: str) -> None: ...
```

- `Cursor` 内部仍携带"逻辑偏移 + 尾部签名"，`SessionStore` 的 `synced_offset`、LRU 缓存、增量续播逻辑**不需要改写**，只需要从"直接读 path"改为经 `SessionLog` 读取。
- `fingerprint` 统一封装 `(manifest_mtime_ns, manifest_size, active_mtime_ns, active_size, active_ino)`：`SessionStore` 索引、`web/snapshot_cache.py`、`web/hub.py:_try_disk_snapshot`、`web/server.py` 全部改用它，避免各处自己 `stat(path_for(...))`。
- `path_for()` 保留为"活跃文件路径"（供测试与旁路目录定位），但**上层不得再直接 read 它来获取会话内容**；把 §1.3 中几处逐个迁到 `iter_lines` / `export_plaintext`。

### 4.4 读取路径与性能（关键）

- **增量快路径（热）**：当前 `synced_offset ≥ manifest.sealed_bytes`（新增内容都在活跃明文段）时，只按物理偏移读活跃文件尾部，**零解压**，与今天完全等价。
- **跨封存边界读取**：先按累计 `plain_bytes` 定位到所在段，解压该段（流式），再读活跃段剩余部分。
- **段解压缓存**：进程内 LRU 缓存已解压的段明文（上限建议 16 MiB，按 `(session_id, seg_file, mtime_ns, size)` 校验），供 Web 轮询/渲染反复读取同一段时避免重复解压；`read_since` 只解压与请求区间有交集的那一段。
- **追加路径**：一次 `O_APPEND` 写 + 一次共享锁（`flock(LOCK_SH)`，Linux 约微秒级），**不在写路径上做压缩**。
- **封存路径**：每个逻辑字节只被压缩一次（已封存前缀随即截掉），总压缩工作量 O(总数据量)；2 MiB 块 zstd-3 约 10–20 ms、gzip-6 约 60–120 ms，放在回合结束的 `to_thread` 或显式 CLI 命令里，不进流式 UI 渲染关键路径。
- **冷加载**：3 MB 会话磁盘读从 ~2.9 MB 降到 ~0.6 MB，zstd 解压 ~3–6 ms（约 0.5–1 GB/s），总耗时预计与今天持平甚至略快；`json.loads` 仍是主要开销，未被放大。
- **目录扫描**：`usage_overview` 改为扫描逻辑行流——磁盘读量降 5 倍，解压开销线性且远小于原先的逐行正则/JSON 解析；摘要索引缓存键增加 manifest 指纹。
- **列表**：`list_sessions` / `list_ids` 仍以 `scandir` 为主；`list_sessions` 的首次扫描（建立索引）需要解压，后续命中索引不受影响。活跃文件与 manifest 任一变化 → 指纹变化 → 重扫该会话，逻辑与现有 `(mtime,size,ino)` 判定同构。

---

## 5. 正确性细节

### 5.1 并发（多进程追加）

- 追加：`<id>.io.lock` 上取**共享锁** → 读当前状态（无状态，纯追加）→ `O_APPEND` 写一行 → 释放。
- 封存：同一锁上取**独占锁** → 读活跃文件 → 压段 → 提交清单 → 截活跃文件 → 释放。
- 追加方只短暂持共享锁，不会长时间阻塞封存；封存期间其他进程的追加会被共享锁自然排队（毫秒级）。租约锁 `<id>.lock` 不变，仍负责"同一时间只跑一个回合"。

### 5.2 段格式

- 每个段是单个标准压缩帧（zstd frame / gzip member），内容是连续的完整明文 JSONL 行；扩展名标 codec（`.jsonl.zst` / `.jsonl.gz` / `.jsonl`）。
- 段内可选放一段极小的文件头注释行？——**不放**：段明文严格等于原始事件行拼接，便于校验与导出。
- `plain_sha256` 写进清单，加载/导出时可按需校验（默认只在 CLI `sessions verify` 或导出时校验，避免每次加载多算一次哈希）。

### 5.3 崩溃一致性（封存顺序）

1. 读取活跃文件 → 切出完整行前缀 `P`，确认 `len(P) ≥ seal_bytes`。
2. 压缩 `P` 写 `archive/.seg-NNNNNN.tmp` → `fsync` → `rename` 为正式段名（不引用它的崩溃 → 孤儿段，维护时清理）。
3. 原子写 `manifest.json.tmp` → `fsync` → `os.replace` 为 `manifest.json`：`sealed_bytes += len(P)`，追加段条目（此时 `active_base` 仍是旧值）。
4. 截活跃文件：重写剩余后缀（tmp + `fsync` + `os.replace`），并把 `active_base` 更新为新的 `sealed_bytes` 再原子提交清单；若在 3 和 4 之间崩溃，残留的"已封存前缀仍在活跃文件头"由 §3.2 的 `active_base < sealed_bytes` 规则安全跳过，下一次写/维护幂等补齐。

任何时刻崩溃，逻辑流都完整且无重复/丢失；不需要 WAL 文件。

---

## 6. Codec 策略与可选依赖

- 优先级（配置 `storage.compression`，默认 `auto`）：
  - `auto`：能导入 `zstandard` 用 zstd（level 3）；否则用标准库 `gzip`（level 6）；Python 3.14+ 若标准库 `compression.zstd` 可用也先于 gzip。**绝不因为缺库而降级成"不压缩"**（raw 仅用户显式 `off` 时使用）。
  - `zstd` / `gzip` / `off`：显式指定。
- `zstandard` 加入 `[project.optional-dependencies] storage`，**懒加载**：
  - 写端：不可用则按 `auto` 回退，不会失败；
  - 读端：遇到 zstd 段但当前进程没有 `zstandard` → 抛出 `CodecUnavailableError`，消息里给出 `uv add xsgent[storage]` / `pip install zstandard` 提示；其余（明文、gzip 段）仍可读。
  - 跨机读取需同 codec 库；提供 `xsgent sessions export <id> --plain` 可把任意会话导出为明文 JSONL（审计导出也走它）。
- 实测参考（648 KB 样本）：zstd-3 压缩比 21%，gzip-6 31%；zstd 解压比 gzip 快约 3–5 倍。推荐 zstd 为默认，gzip 只作为回退。
- 配置项（写入 `~/.xsgent/config.toml` 的 `[storage]` 段）：
  - `compression = "auto"`
  - `seal_bytes = 1048576`（1 MiB，活跃文件超过它才封存；1 MiB 块随机访问只需解压 1 块）
  - `seal_hard_bytes = 8388608`（长回合中途强制封存阈值）

---

## 7. 兼容、迁移与回退

- **老会话**：无 `archive/` 即纯明文，零迁移成本；`xsgent sessions compact --all` 可批量压缩，默认不自动扫全目录。
- **新会话**：小会话仍是纯明文单文件；大会话自动出现 `archive/`。
- **逻辑格式不变**：事件 schema、`meta.version = 1`、compaction 语义、审计导出结果（导出时解压为明文 `sessions/<id>.jsonl`）全部不变。
- **回退风险**：旧版 xsgent 只认 `<id>.jsonl`，看不到 `archive/` 里的历史（活跃文件仍可正常追加与读取，但历史缺失）。因此：
  - 升级说明里写明"压缩后的会话只能由新版读取"；需要回退前执行 `xsgent sessions export --all --plain` 或 `sessions decompress`（提供反压缩命令）。
  - `manifest.json` 带 `v` 字段，后续格式升级可拒绝加载不认识的版本（给明确报错）。

---

## 8. 备选方案与取舍

| 方案 | 结论 | 原因 |
|---|---|---|
| 整文件每次追加都重压 | 否 | 每次写 O(文件大小)，破坏 append-only 与多进程追加语义 |
| 每条事件一个 zstd frame 追加 | 否 | 小事件（~100–300 B）帧头开销占比高、压缩率差，且压缩计算进了热写路径；无随机访问优势 |
| **活跃明文段 + 按块封存 + 清单（本稿）** | **推荐** | 写路径零回归；逻辑流不变；崩溃安全；迁移面可控；每字节只压一次 |
| SQLite 单库存事件（压缩 blob） | 否（现阶段） | 读写性能最好，但要重写全部直接读文件的 8 处工具（审计/扫描/导出/Web 指纹）与测试，且破坏"JSONL 可直接 grep/导出的证据"属性 |
| 只压缩 `message` 中的大工具输出 | 否 | 需要理解事件语义、插入还原逻辑，且 `tool/executed`/`llm/call` 也占 30% |

---

## 9. 实施分期与验收

**Phase 1：适配层纯重构（行为不变）**
- 新增 `agent/storage/`（先只实现 `PlainJsonlLog`）；`SessionStore`、`usage_overview`、审计 4 处、Web 指纹改走适配层；导出新增 `export_plaintext`。
- 验收：`uv run pytest`、`uv run ruff check .`、`uv run pyright` 全绿；真实会话冷加载/列表耗时与 0015 基线偏差 ≤ 10%。

**Phase 2：封存与读取**
- 实现 manifest、gzip/zstd codec、封存/崩溃恢复/共享锁；回合结束触发封存；`xsgent sessions compact` / `export --plain` / `decompress` 命令；`[storage]` 配置。
- 验收：
  - 新建 > 1 MiB 会话自动封存，体积 ≤ 30%（zstd）/ ≤ 40%（gzip），重放结果与未封存逐事件一致；
  - 多进程并发追加 + 并发封存压测无丢行/重复/乱序；
  - 模拟在 §5.3 的 2/3/4 每个崩溃点后重启，逻辑流完整；
  - 热追加延迟偏差 ≤ 20%，封存 2 MiB 耗时 zstd ≤ 50 ms / gzip ≤ 200 ms；
  - 缺 `zstandard` 时写端自动回退 gzip、读 zstd 段给出安装提示。

**Phase 3：打磨与批量整理**
- 旧会话 `compact --all`；`sessions verify`；段缓存与性能基准（冷加载、`list_sessions`、`usage_overview` 全扫、Web 冷开）对比数据写回本文档；更新 `docs/requirements.md` 与决策记录。

---

## 10. 待拍板点

1. **默认 codec**：推荐 `auto`（优先 zstd，缺库回退 gzip），zstd 作为可选依赖加入 `storage` extra；若想零新增可选依赖，可改为默认 gzip（体积 31% vs 21%）。
2. **分块大小**：推荐 `seal_bytes = 1 MiB`（随机访问解压 1 块即可）；更小 256 KiB 省内存，更大 4 MiB 压缩率略高。
3. **封存时机**：推荐"回合结束 + 显式命令 + 8 MiB 硬阈值"，不做目录扫描式自动批量压缩。
4. **保留热尾巴**：推荐不要——封存全部完整行，活跃文件从空开始；如希望活跃文件始终保留最近 64–256 KB 明文方便人工 `tail`，可在封存时预留，代价是额外解压/写放大，收益很小。
5. **旁路目录**（`branches/`、`swarm/`、`tool-outputs/`）是否纳入压缩：建议本稿先不纳入，后续复用同一 codec。

---

## 11. 实现记录（2026-12-26）

- **适配层**：新增 `src/xsgent/agent/storage/`（`types.py`、`log.py`、`manifest.py`、`codec.py`、`locks.py`、`config.py`）。`SessionStore` 既有 API 不变，新增 `exists` / `fingerprint` / `logical_size` / `iter_lines` / `read_events` / `export_plaintext` / `list_log_files` / `seal_if_needed` / `seal_if_massive` / `decompress_session` / `verify_session`；构造参数可覆盖 `compression` / `seal_bytes` / `seal_hard_bytes`。
- **与设计稿的差异**：
  - 崩溃恢复用 `manifest.pending_head_sha256`（待截前缀前 64 字节摘要）判断活跃文件是否仍带着已封存前缀，而不是依赖 inode（`os.replace` 可能复用 inode）。
  - `[storage]` 由 `storage/config.py:load_storage_settings()` 独立读取，不扩展 `Settings` 与设置界面。
  - codec 同时支持第三方 `zstandard`（新增可选依赖 `xsgent[storage]`）与 Python 3.14+ 标准库 `compression.zstd`；`auto`/显式 `zstd` 缺库时写端回退 gzip，读端缺依赖抛带 `uv add 'xsgent[storage]'` 提示的 `CodecUnavailableError`。
  - 除 §1.3 清单外还迁移了 `branch/engine.py:read_branch_logs_offline` 与 `web/snapshot_cache.py`（schema v4，新增清单指纹列，旧表自动重建）。
  - 封存后活跃文件截为空文件（不保留热尾巴）；清单与封存段位于 `<id>/archive/`，读写锁文件为 `<id>.io.lock`。
- **触发点**：回合结束（非 cancelled，`asyncio.to_thread` 非阻塞封存，失败不影响回合）；每轮模型调用前检查硬阈值（8 MiB，尝试独占锁）；CLI `xsgent sessions compact|verify|export|decompress`（`sessions` 默认无子命令仍列出会话）。
- **测试**：新增 `tests/test_session_storage_compression.py`（codec/配置、封存与重载等价、多段与增量续播、两个崩溃窗口、并发追加与封存、损坏清单、锁忙、解压回退、篡改校验、CLI 子命令、清单摘要冷扫描）。全量 `pytest` 2041 passed / 5 skipped；zstd 路径用带标准库 `compression.zstd` 的 Python 3.15 单独实测通过（3768 B → 156 B）。
- **Phase 3 基准与文档**：已在 `~/.xsgent/sessions/` 的 `/tmp` 副本（真实目录未改动）完成基准，数据见 §12；`docs/requirements.md` 登记 R-0050（需求编号避让主工作区并行中的 R-0048/R-0049），决策记录为 `docs/decisions/0035-session-log-compression.md`（编号避让主工作区未提交的 0034-deepseek）。
- **清单摘要（冷扫描优化，同日追加）**：清单新增 `summaries`（`session_index` / `usage_overview`，各带版本与 `covered_bytes`）。封存时把摘要快照原子写入清单，冷扫描优先读清单并只增量扫描覆盖偏移之后的尾部（`iter_lines_from`），不再解压历史封存段；索引/用量状态与全量扫描逐字段一致，版本不符或校验失败自动回退全量扫描。`sessions compact` 会先预热会话索引与用量摘要（`collect_usage_summaries`）再封存；回合结束自动封存写入 `session_index` 摘要。`_IndexEntry.apply_event` 对不影响摘要的事件（权限/目标/清单/模型/子代理完成）不再失效索引，保证自动封存时摘要可用。

---

## 12. Phase 3 基准数据（真实会话副本，2026-12-26，含清单摘要优化）

**数据集**：`~/.xsgent/sessions/` 的副本，共 **217 个会话**（116 根会话 + 101 子代理）；日志本体（顶层活跃 `.jsonl` + `archive/`）**85.71 MB**（codec 对比另一次副本快照为 85.92 MB），旁路目录约 18 MB。其中 ≥1 MiB 的大会话 21 个。
**环境与方法**：Linux（OS page cache 未隔离，数据为热缓存下 3 次中位数）。全链路（`SessionStore` / `list_sessions` / `usage_overview`）用 Python 3.12.3 虚拟环境（无 `zstandard`，`auto` → gzip-6）；codec 对比用 Python 3.15.2（标准库 `compression.zstd`，zstd-3）在独立明文副本上跑存储层。所有压缩前后逐会话校验 `export_plaintext` 的 sha256 与 `verify_session`。

### 12.1 全链路：压缩前 / 阈值封存 / 全量封存（gzip-6，含清单摘要）

| 指标 | 压缩前 | `sessions compact --all`（阈值 1 MiB） | `sessions compact --all --force` |
|---|---|---|---|
| 日志本体 | 85.71 MB | **60.82 MB（71.0%）** | **21.68 MB（25.3%）** |
| 封存统计 | — | 21 封存 / 196 跳过 | 196 封存（21 个已空） |
| `compact` 耗时 | — | 1.72 s（预热索引 0.27 + 用量摘要 0.48 + 封存 0.96） | 3.63 s（预热 0.16 + 0.27 + 封存 3.20） |
| `verify_session` 问题数 | — | 0 | 0 |
| 逻辑流 sha256 一致 | — | 217 / 217 | 217 / 217 |
| 清单摘要数 | — | `session_index` 21 / `usage_overview` 21 | `session_index` 217 / `usage_overview` 116 |
| 冷加载 top8 根会话中位 | 17.19 ms | 22.18 ms（+5.0 ms，解压开销） | 20.91 ms（+3.7 ms） |
| `list_sessions` 冷索引（清缓存，3 次中位） | 234.2 ms | **139.3 ms（-40%）** | **36.0 ms（-85%）** |
| `list_sessions` 热缓存 | 12.01 ms | 12.06 ms | 12.21 ms |
| `usage_overview` 冷缓存 | 493.5 ms | **290.1 ms（-41%）** | **223.0 ms（-55%）** |
| `usage_overview` 总量 | 92 会话 / 624,422,906 tokens / 4417 消息 | 完全相同 | 完全相同 |

> 清单摘要解决了压缩带来的冷扫描回退：冷列表/冷用量扫描均反超明文基线（只读清单 + 少量明文尾部，不解压历史封存段）；代价是压缩会话的冷加载多出 4–5 ms gzip 解压时间。

### 12.2 codec 对比（存储层，217 会话全部 `force` 封存，同一 Python 3.15 解释器）

| codec | 日志本体 | 压缩比 | 单会话封存中位 | 冷读全部 `read_all`（纯读出，不解析 JSON） |
|---|---|---|---|---|
| 明文基线 | 85.92 MB | 100% | — | 29–30 ms |
| gzip-6 | 21.84 MB | 25.4% | 13.2 ms（全量约 3.4 s） | 180.3 ms |
| zstd-3 | 18.54 MB | **21.6%** | 13.2 ms（全量约 3.9 s，本次有 0.5 s 离群值） | **154.4 ms** |

两者逻辑流一致、`verify` 0 问题。zstd 压缩率更高、解压更快，封存耗时在不同运行间波动（2.7–3.9 s）；当前环境无 `zstandard` 时按设计自动回退 gzip，体验一致。

### 12.3 结论与后续优化点

1. **清单摘要已消除冷扫描回退**（`session_index` 与 `usage_overview` 快照随封存写入清单，版本不符/异常自动回退全量扫描）：阈值模式冷列表 -40%、冷用量 -41%；`--force` 全量压缩后冷列表 -85%、冷用量 -55%。
2. **`sessions compact` 会先预热摘要**（列表索引 + 用量扫描状态，约 0.7 s）再封存，因此除封存耗时外比旧版多一次明文扫描成本；日常回合结束自动封存不需要预热，直接使用内存索引与控制面摘要。
3. **冷加载差异**：压缩会话冷加载增加 4–5 ms gzip 解压（暖热缓存下统计）；`list_sessions` 热缓存不变（~12 ms）。
4. 自动封存只写 `session_index` 摘要；`usage_overview` 摘要在 `sessions compact` 时写。自动封存后的用量首次调用会因缓存指纹变化重扫一次（清单里没有新的 `usage_overview` 摘要可续算）；需要完全避免时可在循环/后台任务里也预写 `usage_overview` 摘要，或让用量缓存改用逻辑指纹。
5. 真实 `~/.xsgent/sessions/` 未被本次基准改动（仅在 `/tmp` 副本上执行）；如需实际回收磁盘，运行 `xsgent sessions compact --all`（加 `--force` 可全量压缩小会话）。
