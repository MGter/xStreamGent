---
name: av-triage
description: 定位流参数和帧时序异常
---

先用 media_probe 或 ffprobe 确认流、编码和 time_base。只采样故障附近的帧包，用 calculate 统一时间单位，分别检查解码顺序和显示时间。
报告首个异常位置、预期与实测、最小验证命令。需要复杂参数时再调用 skill("ffmpeg")。
