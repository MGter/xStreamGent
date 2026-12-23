---
name: cpp-analysis
description: 追踪 C/C++ 符号与诊断链
---

用符号工具定位声明、定义与调用点，缺少解析器时用 grep 定位后局部读取。核对目标的标准、宏和 include 路径。从首个 error 沿 note 追到实例化点。
给出文件行号、实际类型或生效分支、最小修复建议。构建细节按需调用 skill("cpp-build")。
