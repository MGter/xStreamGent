---
name: cpp-triage
description: C/C++ 语义、二进制与运行时故障排查
---

按场景取证：语义/编译先查符号与首个 error 链；动态库/二进制用 ldd/readelf/nm/objdump/strings；崩溃用 timeout 包裹 gdb -batch 取栈，卡死比对两次全线程栈，内存问题在独立目录用 ASan/UBSan。只写临时脚本/产物，不改项目源码。详查 skill("gdb") 或 skill("cpp-build")。
