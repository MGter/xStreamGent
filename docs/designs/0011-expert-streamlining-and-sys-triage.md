# 0011 基于真实会话数据的专家精简与系统排查专家设计

- **日期**：2026-12-23
- **状态**：已实现（5 专家、短手册与 `linux-triage`、并行编排提示词与轻量提醒、`~/.xsgent/{skills,experts}.json` 已同步）
- **数据来源**：本机 `~/.dsh/sessions/`（599 个 v4 会话，重点 2026-11~12 顶层 316 个会话）与 `~/.xsgent/sessions/`（2026-12-21~23 全部 103 个会话）
- **关联**：[决策 0028](../decisions/0028-global-name-and-expert-skill-picker.md)、`src/xsgent/extensions/features.py`、`src/xsgent/agent/swarm.py`、`src/xsgent/agent/ssh_tool.py`

## 1. 真实会话摸查数据

### 1.1 DSH v4 会话全貌（599 会话；2026-11~12 顶层 `depth=0` 共 316 个）

- **时间分布**：2026-10: 1，2026-11: 212，2026-12: 386；顶层 317、子代理 282；`standard` 预设 598。
- **高频工具**：`bash` 29,872、`read` 8,566、`edit` 3,171、`grep` 2,501、`glob` 1,464、`write` 1,334、`skill` 804、`subagent` 342。
- **主域分布（316 个顶层会话，互斥归类）**：
  - 系统/网络/驱动/内核/部署排障：162（**51.3%**）
  - C/C++ 编译/调试/二进制：72（**22.8%**）
  - 其他/问答/文档：28（8.9%）
  - Agent/Skill/记忆审计：21（6.6%）
  - 音视频/流媒体排障：20（6.3%）
  - 代码开发/重构/前端/工具：9（2.8%）
  - 只读调研/审查：4（1.3%）
- **只读与子代理特征**：零编辑（无 `edit`/`write`/`apply_patch`）会话 **137/316（43.4%）**；主动调用 `subagent` **57/316（18.0%）**。
- **命令域覆盖率（316 顶层会话，可多域并行）**：
  - `process/pid`：184（58.2%，1,806 命中）
  - `git`：177（56.0%，2,430 命中）
  - `network`：173（54.7%，1,529 命中）
  - `ssh/remote`：163（51.6%，6,849 命中；全量 `ssh` 6,877、`scp` 817）
  - `pkg/http`：157（49.7%，1,395 命中）
  - `elf/libs`：147（46.5%，966 命中）
  - `systemd/kernel`：131（41.5%，1,008 命中）
  - `mem/disk/io`：126（39.9%，693 命中）
  - `dev/test`：97（30.7%，1,211 命中）
  - `av/gpu`：94（29.7%，983 命中）
  - `cpp/build/dbg`：56（17.7%，794 命中）
  - `hw/driver`：54（17.1%，329 命中）

### 1.2 DSH 实际高频排查命令清单

- **远端连接与身份确认**：`ssh -o BatchMode=yes -o ConnectTimeout=5..8`（6,877）、`scp`（817）、`hostname`（168/远端 280）、`uname`（182/远端 123）、`uptime`（260/远端 171）、`last reboot`（65/远端 37）、`boot_id`（73）。
- **服务、启动与内核日志**：`systemctl`（688/远端 344，高频 `is-active` / `list-unit-files` / `show`）、`journalctl`（553/远端 235，高频 `--list-boots --no-pager` / `-k` / `--since`）、`dmesg -T`（74/远端 46）、`systemd-analyze`（30：`time` / `critical-chain` / `blame` / `verify`）、`kdump`（149）、`pstore`（52）、`kexec_crash`（35）、`coredumpctl`。
- **进程、内存与磁盘 I/O**：`ps`（895/远端 634，如 `ps -o pid=,etimes= -C`、`ps -eo pid,lstart,etimes,pcpu,rss,args`）、`pgrep`（655/远端 427）、`pidof`（57/远端 55）、`du -sh`（393）、`df -h`（255/远端 180）、`free -m/-h`（77/远端 47）、`vmstat 1 3`（18）、`sar -n/-u/-q/-r`（17）、`iostat -x 1 2`、`lsof -nP`、`/proc/loadavg`、`/proc/meminfo`、`/proc/stat`、`/proc/net/snmp`、`/proc/net/udp`、`/proc/<pid>/{status,smaps,maps,io,fd,cwd,task}`。
- **网络与抓包**：`ip`（596/远端 311，高频 `ip -br link` / `ip -br addr` / `ip -4 route get`）、`ss`（423/远端 162，高频 `ss -ltnp` / `ss -tnp`）、`tcpdump`（142/远端 156，高频 `-p -nn -s 0 -B ... -w`）、`ethtool`（77/远端 49，高频 `-S` / `-i` / `-g` / `-G`）、`route`（78）、`ping`（41）、`iptables`（39）、`ufw`（22）。
- **硬件、温度与驱动**：`lspci -nn/-nnk/-vv`（46/远端 19）、`modinfo`（50/远端 25）、`dmidecode -t memory/system/processor`（25/远端 21）、`lscpu`（22）、`lsmod`（20）、`hwmon`（107）、`thermal_zone`（61）、`thermal_throttle`（44）、`xdma` 版本与驱动路径。
- **ELF、动态库与二进制（远超 gdb）**：`strings`（218/远端 126）、`readelf -l/-d/-sW/-V`（156/远端 61）、`ldd`（146/远端 89）、`nm -C/-D/-DC`（135/远端 37）、`objdump -d/-dC/-s/-p`（73/远端 35）、`gdb -q/-nx -batch -ex`（仅 26/远端 14）。
- **音视频与 GPU**：`ffmpeg`（432/远端 179）、`ffprobe`（305/远端 141）、`vainfo`（20）、`nvidia-smi`（20）、`gst-inspect-1.0` / `gst-launch-1.0`。

### 1.3 DSH Skill 实际调用

- 最高频均为记忆/规则类：`ov-experience-memory` (267)、`openviking-rule-search` (223)、`openviking-memory` (181)、`dsh-doc` (37)、`magpie-skills` (31)、`openviking-skills` (17)。
- 业务/排障类实际被读到的：`shared-library-link-chain` (5)、`readonly-incident-investigation` (5)、`memory-throughput-triage` (5)、`config-file-backup-update` (5)、`offline-package-install` (4)、`memwatch-log-to-csv` (3)、`pcap-udp-payload-extraction` (3)、`sysinfo-json-check` (2)、`ops-script-conventions` (2)、`ts-frame-fingerprint` (2)。
- 上述排障 skill 已存在于 `~/external-skills/skills/`，但 `~/.xsgent/skills.json` 的 `extra_dirs` 当前仅包含 `~/.config/magpie/library/skills` 与 `~/.dsh/skills`，未包含 `external-skills/skills`。

### 1.4 xsgent 现状摸查（2026-12-21~23，全部 103 会话）

- 工具调用：`run_command` 895、`read_file` 350、`grep` 111、`multi_edit` 93、`web_search` 92、`edit_file` 85。
- 专家真实调用：`subagent` 25 次记录中绝大多数未指定 `role`（匿名通用开发/worktree 子代理）；`swarm_spawn` 仅 1 组 3 人（`explorer`、`cpp-expert`、`reviewer`），用于 `C132NE_test` 重启排查；`av-expert`、`cpp-debugger`、`verifier` 调用量为 **0**。
- `skill` 工具仅被调用 3 次（全为 `trace-code`）。
- `~/.xsgent/experts.json` 覆盖了内置 `cpp-debugger`（与内置默认重复，产生配置漂移）。

## 2. 现有 6 专家的问题诊断

1. **最大缺口**：占 DSH 51.3% 主场景的 Linux/网络/内核/驱动/远端排障没有对应专家。
2. **C/C++ 过度拆分且权限错配**：`cpp-expert` 为 `read_only`，连最高频的 `ldd`/`readelf`/`nm`/`objdump`/`strings`（966 命中）都跑不了；`cpp-debugger` 又只围绕 `gdb`（26 次），与真实使用比例倒挂。
3. **只读专家重叠**：`explorer` 和 `reviewer` 同为 `read_only`，在真实蜂群中也分别承担了证据复核与假设审查，拆成两个专家没有能力边界收益。
4. **`verifier` 不能删**：`src/xsgent/agent/swarm.py:167` 硬编码 `verifier = role == "verifier"`。
5. **现成运维/媒体 skill 未打通**：`~/external-skills/skills/` 中的高质量现成 skill 不在 `extra_dirs` 里。

## 3. 精简方案（6 → 5，补齐最大缺口且正交）

保留 xsgent 现有契约：每个内置专家绑定 1 份 `≤250` 字的内置短手册（`expert_auto` 注入、不占主提示词）；重手册按需 `skill("<name>")` 加载。

| 专家名 | 标题 | 工具 | 合并/来源 | 内置短手册 | 按需长手册 / 可选 `external-skills` |
|---|---|---|---|---|---|
| `sys-triage` | 系统排查专家 | `all` | **新增**（覆盖 51.3% 主场景） | `sys-triage`（新增） | `linux-triage`（新增）、`readonly-incident-investigation`、`memory-throughput-triage`、`sysinfo-json-check`、`offline-package-install` |
| `cpp-expert` | C/C++ 分析与调试专家 | `all` | 合并 `cpp-expert` + `cpp-debugger` | `cpp-triage`（合并原两份短手册） | `cpp-build`、`gdb`、`crash-backtrace-symbolization`、`shared-library-link-chain` |
| `av-expert` | 音视频专家 | `all` | 保留并校准 | `av-triage` | `ffmpeg`、`pcap-udp-payload-extraction`、`multiport-capture-ts-timing`、`ts-frame-fingerprint` |
| `explorer` | 调研与审查员 | `read_only` | 合并 `explorer` + `reviewer` | `trace-code`（补入审查要点） | `code-review` / `review-change` |
| `verifier` | 验收员 | `all` | 保留（`swarm.py` 依赖） | `verify-task` | — |

### 备选更激进方案（4 专家）
若希望极致精简，可移除 `explorer`（主代理直接做简单调研/审查），仅留：`sys-triage`、`cpp-expert`、`av-expert`、`verifier`。缺点：失去专职 `read_only` 子代理，并行取证/审 diff 时缺少强制只读护栏，因此推荐 **5 专家**方案。

### 新增 `sys-triage` 角色设定与短手册草案

- **description**：`排查 Linux 设备与服务故障（异常重启、OOM、内核/驱动、systemd、网络/抓包、磁盘/性能、远端 SSH 只读取证），默认不改配置不重启`
- **persona**：`默认只读排查本机或远端设备（优先 ssh_exec），不改配置、不杀进程、不重启服务；结论严格区分已证实、推断和未确认，附命令与关键输出。`
- **内置短手册 `sys-triage`（目标 ≤250 字）**：
  > 先用 `hostname`/`uname`/`uptime`/`boot_id` 确认目标与重启边界。按症状选最小只读采样：重启崩溃查 `journalctl --list-boots`/`-k -b -1`/`pstore`/`kdump`/`dmesg -T`；服务查 `systemctl is-active/show`/`systemd-analyze`；进程内存查 `ps`/`/proc`/`free`/`vmstat`/`df`；网络查 `ip -br`/`ss -ltnp`/`ethtool -S` 与限时 `tcpdump`；硬件驱动查 `lspci -nnk`/`modinfo`/`hwmon`/`dmidecode`。远端优先 `ssh_exec`，所有命令加超时与行数上限，默认不写不重启。
- **可选配套长手册 `linux-triage`（对标 `gdb`、`cpp-build`、`ffmpeg`）**：按 DSH 高频命令模板沉淀分场景命令卡（异常重启/kdump/pstore、OOM/内存与吞吐、网络/DHCP/网卡掉线/tcpdump、systemd 启动耗时、DKMS/驱动/PCIe/温度、离线装机与回滚）。

## 4. 实施结果（2026-12-23）

1. **5 专家落地**：`src/xsgent/extensions/features.py` 的 `BUILTIN_EXPERTS` 更新为 `sys-triage`、`cpp-expert`、`av-expert`、`explorer`、`verifier`；移除旧 `cpp-debugger` 与 `reviewer`（及孤立短手册 `cpp-analysis`、`review-change`）。
2. **Skill 配套**：新增内置短手册 `sys-triage`（≤250 字）与按需长手册 `linux-triage`；更新 `cpp-triage`、`av-triage`、`trace-code`；将 `~/external-skills/skills` 加入 `~/.xsgent/skills.json` 的 `extra_dirs`，清空 `~/.xsgent/experts.json` 中的旧 `cpp-debugger` 覆盖项。
3. **并行编排强化（前缀缓存友好）**：
   - 重写 `src/xsgent/agent/orchestration.py`（`STRATEGY_GUIDE`、`swarm_start` 描述）与 `src/xsgent/agent/subagent.py`（`SUBAGENT_TOOL_DESCRIPTION`、`SUBAGENT_SYSTEM_NOTE`），去掉中英重复和抑制措辞，改为可判定的触发规则。
   - `src/xsgent/agent/experts.py` 的 `expert_note()` 改为强调按专家匹配 `role` 与同角色并发；`src/xsgent/agent/loop.py` 将 `# Experts` 从 `# Extensions` 提至 `# Autonomous task orchestration` 紧后。
   - `src/xsgent/agent/loop.py` 增加轻量回合级 `[并行提示]`（每回合最多一次，不改系统提示词）：当未进入 swarm 且未委派时，`todo_write` 留下 ≥3 项 `pending`，或串行 `ssh_exec` 接触 ≥2 台主机 / ≥3 次调用时在工具结果末尾提示并发派发。
