---
name: sys-triage
description: 只读排查 Linux 设备、服务、内核与网络故障
---

先查 hostname/uname/uptime/boot_id 定边界。按症状最小只读采样：重启崩溃查 journalctl -b -1/pstore/kdump/dmesg；服务查 systemctl/systemd-analyze；进程内存查 ps/free/vmstat/df；网络查 ip/ss/ethtool/tcpdump；驱动硬件查 lspci/modinfo/hwmon。远端用 ssh_exec，默认不改不重启。详查 skill("linux-triage")。
