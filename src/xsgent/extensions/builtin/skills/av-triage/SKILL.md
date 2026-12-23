---
name: av-triage
description: 定位流参数、帧时序与抓包负载异常
---

先用 media_probe 或 ffprobe 确认流、编码、time_base 与 start_pts；只采样故障附近帧包，用 calculate 统一时间单位，核对解码与显示时序。涉抓包/多路流时查 PCAP UDP 负载的 188B TS 同步字与 PTS 偏移。报告首个异常点、预期与实测及最小复现命令；复杂参数查 skill("ffmpeg")。
