# 0044 正式发行边界：退役独立 HTTP 练习服务

日期：2026-12-29
状态：已实施
关联：[决策 0023](0023-l0-l1-gaps.md)、[内核架构契约](../architecture/kernel-contract.md)、[需求 R-0035](../requirements.md)

## 背景与判断

早期为学习 FastAPI/SSE、Redis 幂等及 MySQL 用量台账而实现过独立参考服务。它不接入当前 L0–L4 应用服务层、正式 Web 的会话/鉴权及权限治理，也没有正式 Harness 调用方；继续作为 CLI 和 Docker 示例发布，容易让使用者误以为是受维护的第二套服务。

仓库调用审查发现：`src/xsgent/service/` 仅被自身入口、独立服务测试及其部署示例使用；`agent/parallel.py:run_bounded()` 仅被该服务与专属测试使用。真实 Agent 的批次执行在 `agent/loop.py` 及现有工具运行时内完成，独立示例不再是必要机制。

## 决定

- 从当前树移除 `src/xsgent/service/`、`xsgent-service` 入口、其专用 `service` extra、FastAPI 开发依赖、专属 Dockerfile/Compose、专属测试；不保留虚假的重定向 API。锁文件移除已无依赖者的 FastAPI、Redis、aiomysql、pymysql、annotated-doc。
- 删除孤立的 `agent/parallel.py` 及其专属测试，保留真实 Agent 并发、失败隔离、费用核算、结构化输出、异常分类和相应回归。
- 正式 Web 入口只有 `xsgent web`，使用现有 Starlette/WebSocket 会话和鉴权；Windows Desktop 使用该 Web 服务。不改变正式工具/会话/权限契约，不删开发工具链、SSH 或用户可用的 UI。
- 决策 0023 与初期练习记录为历史事实，保留 Git 历史，不把练习功能列入当前能力。README 只陈述当前 Harness 能力与边界，高价值操作流程迁至使用手册。

## 迁移与兼容

已经安装旧版本的操作者如曾启动参考服务，升级前应自行停止旧进程或旧 Compose 服务，备份需要保留的独立 Redis/MySQL 台账。升级/reinstall 后 `xsgent-service` 和 `.[service]` 不再可用。正式使用改为 `xsgent web` 或 CLI/headless JSON 输出，二者不是旧 SSE API 的协议兼容替代。

此次源码清理不删除任何已存在的外部容器、数据库、数据卷或本地会话。若仅为学习需要旧实现，可从本决策前的 Git 历史检出，不应把它当成当前受支持的产品接口。

## 防回潮

以项目元数据、安装入口、正式分层守卫及真实 CLI/Web 回归确认无第二套服务残留。新机制须有实际消费者，不因练习需求而进入正式发行包。常规全量 CI 仍适用于保留的功能。
