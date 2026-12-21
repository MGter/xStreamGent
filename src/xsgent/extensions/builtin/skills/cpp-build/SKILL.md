---
name: cpp-build
description: 构建、调试或排查 C/C++ 项目时使用：CMake/Ninja 配置与构建、compile_commands.json、ASan/UBSan/TSan、gdb、valgrind、clang-tidy 与常见编译/链接错误。
---

# C/C++ 构建与调试实战手册

## 0. 先摸清项目

- 看顶层：`CMakeLists.txt`（CMake）、`meson.build`、`Makefile`、`configure.ac`、`conanfile.*`、
  `vcpkg.json`、`CMakePresets.json`；已有构建目录（`build/`、`out/`、`cmake-build-*/`）里的
  `CMakeCache.txt` 记录了上次的配置（`grep -E 'CMAKE_BUILD_TYPE|CMAKE_CXX_COMPILER' build/CMakeCache.txt`）。
- 有 `CMakePresets.json` 优先用 preset：`cmake --list-presets`、`cmake --preset dev`、
  `cmake --build --preset dev`、`ctest --preset dev`。
- 不要在源码目录里直接 `cmake .`（in-source build 会污染仓库）；总是 `-B build`。
- 编译输出很长：只看**第一个** `error:` 及其后的 `note:` / `required from` 链，后面的错误常是连锁反应。

## 1. CMake + Ninja

```bash
# 配置（Ninja 比 Make 快、增量准确；导出 compile_commands.json 给 clangd/clang-tidy）
cmake -S . -B build -G Ninja \
  -DCMAKE_BUILD_TYPE=RelWithDebInfo \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
# 构建（-j 默认按 CPU；内存紧张时限制并发，链接大项目尤其吃内存）
cmake --build build -j"$(nproc)"
cmake --build build --target mylib -- -k 0      # Ninja：遇错继续，一次看全所有错误
cmake --build build --verbose                    # 显示完整编译命令（查 flags、include 路径）
# 测试
ctest --test-dir build --output-on-failure -j"$(nproc)"
ctest --test-dir build -R 'Parser.*' -V          # 只跑匹配的用例并输出详情
# 安装到本地前缀
cmake --install build --prefix "$PWD/stage"
```

- 构建类型：`Debug`（-O0 -g）、`RelWithDebInfo`（-O2 -g，排查性能/线上问题首选）、`Release`（-O3）、
  `MinSizeRel`。多配置生成器（`Ninja Multi-Config`、VS）用 `--config Debug`。
- 换编译器必须新建构建目录或删 `CMakeCache.txt`：`-DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++`。
- 加速：`-DCMAKE_CXX_COMPILER_LAUNCHER=ccache`；链接用 `-DCMAKE_LINKER_TYPE=MOLD`（CMake ≥ 3.29）
  或 `-DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=mold`。
- 现代 CMake 习惯：一切挂在 target 上 —— `target_include_directories`、`target_compile_options`、
  `target_link_libraries(app PRIVATE fmt::fmt)`、`target_compile_features(app PUBLIC cxx_std_20)`；
  避免全局 `include_directories` / `add_definitions` / `CMAKE_CXX_FLAGS` 拼接。
  PUBLIC/PRIVATE/INTERFACE 决定依赖是否向下游传播。
- 找依赖：`find_package(FFmpeg REQUIRED)` 失败时看 `-DCMAKE_PREFIX_PATH=/opt/ffmpeg`、
  `<Pkg>_DIR`；pkg-config 依赖用 `find_package(PkgConfig)` + `pkg_check_modules(AV REQUIRED IMPORTED_TARGET libavcodec)`，
  `PKG_CONFIG_PATH` 指向 `.pc` 所在目录。
- 调试 CMake 本身：`cmake --trace-expand`、`message(STATUS "x=${x}")`、`cmake -LAH build` 列出缓存变量。

### Make / 其他

- `make -j"$(nproc)" VERBOSE=1`（CMake 生成的 Makefile）或 `make V=1`（autotools/内核风格）看完整命令。
- 没有 compile_commands.json 的 Make 项目：`bear -- make -j8` 生成。
- Meson：`meson setup build --buildtype=debugoptimized -Db_sanitize=address`、`meson compile -C build`、
  `meson test -C build --print-errorlogs`。

## 2. compile_commands.json

- clangd、clang-tidy、IDE 跳转都依赖它；放在项目根或通过软链：`ln -sf build/compile_commands.json .`。
- 头文件没有自己的条目，clangd 会从同名 .cpp 推断；推断错了会出现大量假报错（找不到头文件）。
- 查某个文件的实际编译参数：`jq -r '.[] | select(.file|endswith("foo.cpp")) | .command' build/compile_commands.json`。

## 3. 编译期警告与静态检查

```bash
# 推荐警告集（GCC/Clang）；CI 里再加 -Werror
-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Wsign-conversion -Wnon-virtual-dtor \
-Wold-style-cast -Wcast-align -Wnull-dereference -Wdouble-promotion -Wformat=2
# clang-tidy（读取 .clang-tidy；-p 指向含 compile_commands.json 的目录）
clang-tidy -p build src/foo.cpp
run-clang-tidy -p build -j"$(nproc)" -header-filter='^'"$PWD"'/src/' 'src/.*'
clang-tidy -p build --checks='-*,bugprone-*,performance-*,modernize-use-override' --fix src/foo.cpp
# 格式化：有 .clang-format 时一律用工具，不要手工对齐
clang-format -i src/*.cpp src/*.h
git clang-format origin/master          # 只格式化改动过的行
```

- cppcheck：`cppcheck --project=build/compile_commands.json --enable=warning,performance -j8`。
- 在 CMake 里挂 clang-tidy：`-DCMAKE_CXX_CLANG_TIDY="clang-tidy;-p;build"`（构建变慢，适合 CI）。

## 4. Sanitizers（首选的运行时排错工具）

```bash
# AddressSanitizer + UndefinedBehaviorSanitizer：越界、use-after-free、double free、泄漏、UB
cmake -S . -B build-asan -G Ninja -DCMAKE_BUILD_TYPE=Debug \
  -DCMAKE_C_FLAGS="-fsanitize=address,undefined -fno-omit-frame-pointer" \
  -DCMAKE_CXX_FLAGS="-fsanitize=address,undefined -fno-omit-frame-pointer" \
  -DCMAKE_EXE_LINKER_FLAGS="-fsanitize=address,undefined" \
  -DCMAKE_SHARED_LINKER_FLAGS="-fsanitize=address,undefined"
ASAN_OPTIONS=detect_leaks=1:abort_on_error=1:halt_on_error=1 \
UBSAN_OPTIONS=print_stacktrace=1:halt_on_error=1 ./build-asan/app

# ThreadSanitizer：数据竞争、死锁（不能与 ASan 同时用，单独一个构建目录）
-fsanitize=thread           # 运行：TSAN_OPTIONS=second_deadlock_stack=1
# MemorySanitizer：未初始化读（仅 Clang，所有依赖都要 MSan 编译，否则误报）
-fsanitize=memory -fsanitize-memory-track-origins
```

- 报告读法：第一段是出错位置的栈，`freed by thread` / `previously allocated by` 是对象的生命周期；
  `SUMMARY:` 行给出类型。符号缺失时确认带 `-g`，并设置 `ASAN_SYMBOLIZER_PATH=$(which llvm-symbolizer)`。
- 所有目标（含静态库、测试）都要带 sanitizer flags；混用会漏报或链接失败。
- 第三方库的已知问题用抑制文件：`LSAN_OPTIONS=suppressions=lsan.supp`、`TSAN_OPTIONS=suppressions=tsan.supp`。
- 与 gdb 结合：`ASAN_OPTIONS=abort_on_error=1` 后在 gdb 里 `bt`，或 `break __asan_report_error`。

## 5. gdb

```bash
gdb --args ./build/app --config x.toml          # 带参数启动
gdb -batch -ex run -ex bt -ex 'thread apply all bt' --args ./app   # 非交互：崩溃后打印所有线程栈
gdb ./app core                                   # 分析 core dump
gdb -p <pid>                                     # 附加到运行中的进程（卡死/死锁时）
```

- 常用命令：`break file.cpp:120`、`break Foo::bar`、`tbreak`、`condition 1 i==42`、`watch obj->field`
  （硬件观察点，查谁改了内存）、`run`、`next/step/finish/until`、`bt full`、`frame 3`、`info locals`、
  `p *ptr@10`（打印数组前 10 个）、`p/x val`、`ptype obj`、`info threads`、`thread apply all bt`、
  `catch throw`（C++ 异常抛出点）、`x/16xb addr`（看内存）。
- core dump：`ulimit -c unlimited`；systemd 系统用 `coredumpctl list` / `coredumpctl gdb <pid>`；
  `cat /proc/sys/kernel/core_pattern` 看 core 落在哪。
- 优化代码里变量显示 `<optimized out>`：用 `RelWithDebInfo` 或 `-Og` 重编。
- 打印 STL 需要 pretty printers（多数发行版的 gdb 默认启用）；`set print pretty on`。
- 多线程死锁：附加后 `thread apply all bt`，找互相等待的 mutex（`__lll_lock_wait`、`pthread_mutex_lock`）。

## 6. valgrind

```bash
valgrind --leak-check=full --show-leak-kinds=definite,possible --track-origins=yes \
  --error-exitcode=1 ./build/app
valgrind --tool=callgrind ./app && callgrind_annotate callgrind.out.<pid> | head -40   # CPU 热点
valgrind --tool=massif ./app && ms_print massif.out.<pid> | head -60                  # 堆内存峰值
valgrind --tool=helgrind ./app                                                       # 线程错误
```

- 比 ASan 慢 20–50 倍，但不需要重编；只有二进制时用它。不要与 ASan 构建同时使用。
- `Conditional jump or move depends on uninitialised value(s)` 配合 `--track-origins=yes` 找到来源。
- 性能分析更推荐 `perf record -g ./app && perf report`（采样，开销小）。

## 7. 常见编译/链接错误速查

| 现象 | 常见原因与处理 |
|---|---|
| `undefined reference to 'foo'` | 没链接对应库/目标（`target_link_libraries`）；静态库顺序（被依赖的放后面）；C 函数在 C++ 里缺 `extern "C"`；模板定义只在 .cpp 里 |
| `undefined reference to 'vtable for X'` | 某个虚函数声明了没定义（常见于析构函数），或 .cpp 没加入构建 |
| `multiple definition of` | 头文件里定义了非 inline 函数/变量；用 `inline` 或移到 .cpp |
| `fatal error: xxx.h: No such file` | include 路径没传播（PRIVATE/PUBLIC）、依赖没 find_package、生成的头文件依赖顺序 |
| `relocation ... can not be used when making a shared object; recompile with -fPIC` | 静态库要进动态库：`set(CMAKE_POSITION_INDEPENDENT_CODE ON)` |
| `error while loading shared libraries: libx.so` | 运行时找不到 .so：`ldd ./app` 查，`LD_LIBRARY_PATH` 或设置 RPATH |
| ABI 冲突（`std::__cxx11::basic_string` 未定义） | 依赖库与本项目 `_GLIBCXX_USE_CXX11_ABI` / 编译器版本不一致，统一重编 |
| 模板错误几百行 | 只看第一个 `error:` 与最内层 `required from here`，或用 Clang 重编看更清晰的诊断 |
| ODR 违规 / 随机崩溃 | 同名类在不同 .cpp 定义不同；`-fsanitize=address` + `detect_odr_violation=2` |

- 链接相关排查：`nm -C -D libx.so | grep foo`（看符号是否导出）、`readelf -d app | grep -E 'NEEDED|RPATH|RUNPATH'`、
  `ldd app`、`c++filt` 还原修饰名。
- 链接 FFmpeg 等 C 库时头文件要包在 `extern "C" { #include <libavcodec/avcodec.h> }` 里。

## 8. 交付前检查

- Debug + ASan/UBSan 跑一遍测试，Release 再跑一遍（优化会暴露 UB）。
- `ctest --output-on-failure` 全绿；新增代码无新警告；有 `.clang-format` 就格式化过。
- 改了 CMake：清掉构建目录重新配置一次，确认从零可构建。
