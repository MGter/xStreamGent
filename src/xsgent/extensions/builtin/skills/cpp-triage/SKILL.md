---
name: cpp-triage
description: 复现 C/C++ 运行时故障
---

固定输入和构建版本，限时复现。崩溃用 timeout 包裹 gdb -batch 取栈，卡死比较两次全线程栈和锁等待，内存问题在独立目录用 ASan/UBSan。
仅返回复现命令、关键栈帧和变量、推断及验证办法。未复现就说明条件。需要细节再调用 skill("gdb") 或 skill("cpp-build")。
