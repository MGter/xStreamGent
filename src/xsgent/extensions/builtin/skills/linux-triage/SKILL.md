---
name: linux-triage
description: 排查 Linux 主机与远端设备故障时使用：异常重启与 kdump/pstore、systemd 启动与服务、OOM/内存与吞吐、网络/DHCP/ethtool/tcpdump、内核驱动/DKMS/PCIe/温度、磁盘与离线装机核验。
---

# Linux 系统排查实战手册

基于真实排障会话的高频只读命令卡。**默认只读**：不改配置、不杀进程、不重启服务，确需写操作先说明对象与影响并取得用户授权。

## 0. 远程连接与身份/时间边界

- 远端设备优先用 `ssh_exec`（自动复用 ControlMaster、`BatchMode=yes`、`ConnectTimeout`、非交互 stdin）。
- 第一条只读快照同时定身份、内核、启动时间与 `boot_id`：
  ```bash
  date --iso-8601=seconds; hostname; uname -r; uptime -s; cat /proc/sys/kernel/random/boot_id
  ```
- 所有采样命令加超时与行数上限（`timeout 30 ... | head -n 80` / `--no-pager`），避免刷爆上下文或挂死。
- 涉及多台设备或多条独立假设时，分别并发派发 `branch_spawn(role="sys-triage", wait=false, hypothesis="...")` 并要求中途发现关键证据立即 `signal_emit`，不要在单上下文里串行逐台试探。

## 1. 异常重启 / 内核崩溃 / 看门狗

```bash
last -x reboot shutdown | head -10
journalctl --list-boots --no-pager | tail -15
journalctl -k -b -1 --no-pager | tail -80
journalctl -b -1 -p err..emerg --no-pager | tail -60
ls -la /sys/fs/pstore /var/crash 2>/dev/null
cat /sys/kernel/kexec_crash_loaded /sys/kernel/kexec_crash_size 2>/dev/null
cat /proc/sys/kernel/panic /proc/sys/kernel/panic_on_oops 2>/dev/null
systemctl is-enabled is-active kdump 2>/dev/null
coredumpctl list --no-pager 2>/dev/null | tail -10
dmesg -T | tail -60
```

- 区分**整机复位**（`boot_id` / `uptime -s` 变了、`--list-boots` 新增条目）与**业务进程重启**（`boot_id` 不变，只看 `ps -o pid=,etimes=` 与服务日志）。
- 看门狗与异常重启优先排查 `systemctl is-active` 相关守卫服务、`/sys/class/watchdog` 与最后一次内核日志时间点。

## 2. systemd 服务与开机耗时

```bash
systemctl --failed --no-pager
systemctl is-active <svc>; systemctl is-enabled <svc>
systemctl show <svc> -p ActiveState -p SubState -p Result -p NRestarts -p ExecStart -p DropInPaths
journalctl -u <svc> --since "2 hours ago" --no-pager | tail -80
systemd-analyze time
systemd-analyze critical-chain | head -30
systemd-analyze blame | head -20
systemd-analyze verify <unit-file>
```

## 3. 进程、内存、OOM 与磁盘 I/O

```bash
ps -eo pid,ppid,lstart,etimes,pcpu,rss,stat,comm,args --sort=-rss | head -20
ps -o pid=,etimes=,pcpu=,rss= -C <proc>
free -h; grep -E 'MemTotal|MemAvailable|Cached|Buffers|SwapTotal|SwapFree|Slab' /proc/meminfo
vmstat 1 3; cat /proc/loadavg
iostat -x 1 2 2>/dev/null || true
sar -n DEV -u -r -q 1 2 2>/dev/null || true
df -hT; df -i | head -20
du -sh <dir>/* 2>/dev/null | sort -h | tail -15
lsof -nP -p <pid> 2>/dev/null | head -40
```

- 查单进程内存/IO/文件句柄与实际运行路径：`/proc/<pid>/{status,smaps_rollup,maps,io,fd,cwd,cmdline,cgroup}`。
- RSS 持续上涨时区分：真实泄漏、无界积压、串行瓶颈、算力不足；查 OOM 先看 `journalctl -k --no-pager | grep -iE 'oom|killed process|out of memory'`。

## 4. 网络、路由、网卡统计与限时抓包

```bash
ip -br link; ip -br -4 addr; ip -4 route show default; ip -4 route get <dst_ip>
ss -ltnp; ss -tnp | head -40
ethtool -i <nic>; ethtool -S <nic> | grep -iE 'err|drop|miss|crc|fifo|over|reset|link'
ethtool -g <nic> 2>/dev/null || true
cat /sys/class/net/<nic>/carrier_changes 2>/dev/null
iptables -S 2>/dev/null | head -40; ufw status 2>/dev/null || true
cat /proc/net/snmp | head -10; cat /proc/net/udp | head -20
# 抓包务必限时限包，写到临时文件避免刷屏
timeout 15 tcpdump -i <nic> -p -nn -s 0 -c 200 -w /tmp/probe.pcap '<bpf>'
```

- 排查网卡掉线/启停异常：对照 `carrier_changes`、`ethtool -S`、`journalctl -k` 中的 link up/down 与驱动 reset 日志。

## 5. 硬件、温度、PCIe 与驱动/DKMS

```bash
lscpu | head -25
lspci -nnk -s <bdf> 2>/dev/null || lspci -nn | head -30
lsmod | head -40; modinfo <mod> 2>/dev/null | head -20
dmidecode -t system -t processor -t memory 2>/dev/null | head -60
cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null
grep . /sys/class/hwmon/hwmon*/name /sys/class/hwmon/hwmon*/temp*_input 2>/dev/null | head -30
cat /sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count 2>/dev/null
```

- 涉及 FPGA / 采集卡 / DMA（如 `xdma`、`drm`）核对 `/sys/module/<mod>/{version,srcversion}`、`/dev/<dev>*`、`dmesg -T | grep -iE '<mod>|pcie|aer|dma|hang|fault'`。

## 6. 汇报口径

严格分成三档：**已证实**（附命令与关键输出）、**推断**（说明依据与缺口）、**未确认/未执行**（说明原因或权限阻塞）。
