---
name: ci-failure-triage
description: 拉取并归因 CI 失败日志（只读脱敏）并映射到本机 verify 复现
---

1. 优先用只读命令获取失败的 CI 运行与 Job 摘要（如 `gh run list --limit 5`、`gh run view <run-id> --log-failed`），严禁触发重跑、修改 workflow、或回写 PR/评论，除非用户明确确认。
2. 对 CI 日志先去噪（去除进度条、环境初始化输出）并严格脱敏（绝不回显 token、私钥、Authorization header 或环境变量里的凭据），提炼失败 Job、首个根因错误片段与退出码。
3. 把远端失败映射到本地可复现检查：优先调用 `verify`（或 `diagnose`）在本地复现同类 lint / 类型 / 测试失败；若仅在远端环境复现（如 OS/依赖版本差异），明示环境差异与最小复现步骤。
4. 输出结构化结论：失败 Job、脱敏后的关键错误摘录、根因判断、本地复现结果与最小修复建议。
