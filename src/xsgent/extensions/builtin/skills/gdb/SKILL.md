---
name: gdb
description: 用 gdb 非交互地定位 C/C++ 崩溃、卡死、死锁与内存被改写时使用：批处理命令模板、core dump、附加进程、断点/观察点脚本、多线程栈。
---

# gdb 非交互调试手册

你不能操作交互式终端，gdb 一律用批处理方式：`-batch` 加若干 `-ex`，或把命令写进脚本用 `-x` 执行。
每次调用都要能自己结束；怕卡住就在外面套 `timeout 60`。

## 0. 先确认能调

- 带调试信息：`file ./app` 应含 `with debug_info, not stripped`；没有就用 `-g`（`Debug` 或 `RelWithDebInfo`）重编。
- 变量显示 `<optimized out>`：改用 `-Og` 或 `-O0` 重编再看。
- 附加进程被拒（`ptrace: Operation not permitted`）：看 `cat /proc/sys/kernel/yama/ptrace_scope`，
  为 1 时只能调试自己启动的子进程；改系统设置需要用户同意，不要自己动。

## 1. 崩溃：直接跑到崩

```bash
timeout 120 gdb -batch -ex run -ex bt -ex 'info locals' -ex 'thread apply all bt' --args ./build/app arg1 arg2
```

- 先看崩溃线程的 `bt`：最上面几帧若在 libc / STL 里，往下找第一帧自己的代码。
- 看某一帧：再跑一次，加 `-ex 'frame 3' -ex 'info args' -ex 'info locals' -ex 'p *this'`。
- 程序要读标准输入：`-ex 'run < input.txt'`；要环境变量：`-ex 'set environment K=V'`。
- C++ 异常导致 `terminate`：在 `run` 前加 `-ex 'catch throw'`，停下后 `bt` 就是抛出点。

## 2. core dump

```bash
ulimit -c unlimited                        # 只对当前 shell 及其子进程有效
cat /proc/sys/kernel/core_pattern          # core 落在哪；以 | 开头说明交给了 systemd-coredump
coredumpctl list --no-pager | tail -5      # systemd 系统
coredumpctl debug <pid> -A '-batch -ex bt -ex "thread apply all bt"'
gdb -batch -ex bt -ex 'info registers' -ex 'thread apply all bt' ./build/app ./core
```

- core 必须配**同一份**二进制和动态库，否则栈是乱的；`info sharedlibrary` 看库是否都找到了。

## 3. 卡死 / 死锁：附加到进程

```bash
timeout 60 gdb -batch -p <pid> -ex 'thread apply all bt' -ex 'info threads'
```

- 找停在 `__lll_lock_wait` / `pthread_mutex_lock` / `futex_wait` 的线程；对那一帧
  `p *mutex`（或 `p mutex.__data.__owner`）得到持锁线程的 LWP，再看那个线程在等谁，成环就是死锁。
- 隔几秒抓两次栈对比：栈不变是真卡住，栈在变是忙循环或很慢。
- 附加会暂停进程，`-batch` 结束时自动 detach；线上进程先征得用户同意。

## 4. 断点、条件与观察点：写成脚本

```bash
cat > /tmp/dbg.gdb <<'EOF'
set pagination off
set print pretty on
break parser.cpp:120 if depth > 8
commands
  silent
  printf "depth=%d tok=%s\n", depth, tok.c_str()
  bt 5
  continue
end
run
EOF
timeout 120 gdb -batch -x /tmp/dbg.gdb --args ./build/app input.txt
```

- 断点处自动打印再继续（`commands … continue … end`）相当于不改代码的日志，适合看调用顺序和取值。
- 谁改了这块内存：先停在对象已构造的位置，再 `watch -l obj->field`（硬件观察点，按地址盯），
  `continue` 后停下的位置就是写入点；`rwatch` 盯读，`awatch` 读写都盯。
- 只想停一次用 `tbreak`；按函数名下断点 `break Foo::bar`；按正则批量下 `rbreak ^Parser::`。
- 常用查看：`p *ptr@10`（数组前 10 个）、`p/x val`、`ptype obj`、`x/16xb addr`、`info frame`、`finish`（跑到返回并打印返回值）。

## 5. 配合 sanitizer

- ASan 构建崩溃时默认直接退出：`ASAN_OPTIONS=abort_on_error=1` 后在 gdb 里 `bt`，
  或 `-ex 'break __asan::ReportGenericError'`。UBSan 用 `UBSAN_OPTIONS=abort_on_error=1:print_stacktrace=1`。
- 越界、释放后使用优先用 ASan 报告定位（直接给出分配/释放/访问三处栈），gdb 用来看当时的变量。

## 6. 输出与结论

- 输出很长时只保留关键部分：崩溃线程的栈、相关帧的局部变量、互相等待的线程。
- 结论写清：信号或现象、出错的文件:行号、当时的关键变量取值、推断的原因，以及你实际运行过的命令。
- 没复现就说没复现，并列出试过的输入与环境；不要根据栈的样子猜一个原因。
