"""命令输出精简（output_filter）与留底回读（result_read / result_search）。"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from xsgent.agent import output_filter
from xsgent.agent.output_filter import (
    PACK_COMPILE,
    PACK_GENERIC,
    PACK_HEAD_TAIL,
    PACK_MEDIA,
    PACK_TEST,
    compact_output,
    detect_pack,
    head_tail,
    normalize_template,
    redact,
)
from xsgent.agent.result_tools import save_spill, session_spill_dir, spill_root
from xsgent.agent.tools import ToolContext, ToolError, build_default_registry

# ---------------------------------------------------------------------------
# 夹具：贴近真实工具的输出
# ---------------------------------------------------------------------------

GCC_FIRST_ERROR = """\
In file included from /src/app/main.cpp:3:
/src/app/codec.h: In instantiation of 'void Codec<T>::push(const T&) [with T = Frame]':
/src/app/main.cpp:42:17:   required from here
/src/app/codec.h:27:9: error: no matching function for call to 'Queue<Frame>::put(const Frame&)'
   27 |         queue_.put(item);
      |         ^~~~~~
/src/app/queue.h:12:10: note: candidate: 'void Queue<T>::put(T&&) [with T = Frame]'
   12 |     void put(T&& value);
      |          ^~~
/src/app/queue.h:12:18: note:   no known conversion for argument 1 from 'const Frame' to 'Frame&&'
""".rstrip("\n")


def _cmake_ninja_log() -> str:
    lines = ["-- The CXX compiler identification is GNU 13.2.0", "-- Configuring done"]
    for i in range(1, 181):
        lines.append(f"[{i}/240] Building CXX object src/CMakeFiles/core.dir/file_{i}.cpp.o")
        if i % 30 == 0:
            lines.append(
                f"/src/core/file_{i}.cpp:{i}:5: warning: unused variable 'tmp' [-Wunused-variable]"
            )
            lines.append(f"  {i} |     int tmp = 0;")
            lines.append("      |         ^~~")
    lines.append("FAILED: src/CMakeFiles/app.dir/main.cpp.o")
    lines.append(
        "/usr/bin/c++ -I/src/include -O2 -g -std=c++17 -o src/CMakeFiles/app.dir/main.cpp.o "
        "-c /src/app/main.cpp"
    )
    lines.extend(GCC_FIRST_ERROR.splitlines())
    lines.append("/src/app/main.cpp:88:3: error: 'undeclared_thing' was not declared in this scope")
    lines.append("   88 |   undeclared_thing();")
    lines.append("      |   ^~~~~~~~~~~~~~~~")
    lines.append("/src/app/main.cpp:88:3: error: 'undeclared_thing' was not declared in this scope")
    lines.append("ninja: build stopped: subcommand failed.")
    return "\n".join(lines) + "\n"


def _make_log() -> str:
    lines = []
    for pct in range(0, 100, 1):
        lines.append(f"[{pct:3d}%] Building CXX object CMakeFiles/demo.dir/src/unit{pct}.cpp.o")
    lines.append("/src/demo/net.cpp:10:1: error: expected ';' before '}' token")
    lines.append("   10 | }")
    lines.append("      | ^")
    lines.append(
        "make[2]: *** [CMakeFiles/demo.dir/build.make:76: CMakeFiles/demo.dir/net.cpp.o] Error 1"
    )
    lines.append("make[1]: *** [CMakeFiles/Makefile2:83: CMakeFiles/demo.dir/all] Error 2")
    lines.append("make: *** [Makefile:91: all] Error 2")
    return "\n".join(lines) + "\n"


def _pytest_log() -> str:
    lines = [
        "============================= test session starts ==============================",
        "platform linux -- Python 3.12.3, pytest-8.3.0, pluggy-1.5.0",
        "rootdir: /work/proj",
        "collected 412 items",
        "",
    ]
    for i in range(40):
        marks = "." * 9 + ("F" if i == 7 else ".")
        lines.append(f"tests/test_mod{i}.py {marks} [{(i + 1) * 2:3d}%]")
    lines.append("")
    lines.append("=================================== FAILURES ===================================")
    lines.append("______________________________ test_decode_frame _______________________________")
    lines.append("")
    lines.append("    def test_decode_frame():")
    lines.append("        frame = decode(b'\\x00\\x01')")
    lines.append(">       assert frame.width == 1920")
    lines.append("E       AssertionError: assert 1280 == 1920")
    lines.append("E        +  where 1280 = <Frame>.width")
    lines.append("")
    lines.append("tests/test_mod7.py:33: AssertionError")
    lines.append("----------------------------- Captured stdout call -----------------------------")
    lines.extend(f"debug line {n}" for n in range(200))
    lines.append("=========================== short test summary info ============================")
    lines.append(
        "FAILED tests/test_mod7.py::test_decode_frame - AssertionError: assert 1280 == 1920"
    )
    lines.append("======================== 1 failed, 399 passed in 12.34s ========================")
    return "\n".join(lines) + "\n"


def _gtest_log() -> str:
    lines = [
        "[==========] Running 300 tests from 12 test suites.",
        "[----------] Global test environment set-up.",
    ]
    for i in range(300):
        lines.append(f"[ RUN      ] CodecTest.Case{i}")
        if i == 123:
            lines.append("/src/tests/codec_test.cpp:77: Failure")
            lines.append("Expected equality of these values:")
            lines.append("  frame.pts")
            lines.append("    Which is: 41")
            lines.append("  42")
            lines.append(f"[  FAILED  ] CodecTest.Case{i} (3 ms)")
        else:
            lines.append(f"[       OK ] CodecTest.Case{i} (0 ms)")
    lines.append("[----------] Global test environment tear-down")
    lines.append("[==========] 300 tests from 12 test suites ran. (412 ms total)")
    lines.append("[  PASSED  ] 299 tests.")
    lines.append("[  FAILED  ] 1 test, listed below:")
    lines.append("[  FAILED  ] CodecTest.Case123")
    lines.append("")
    lines.append(" 1 FAILED TEST")
    return "\n".join(lines) + "\n"


def _ctest_log() -> str:
    lines = ["Test project /work/build"]
    for i in range(1, 151):
        status = "***Failed  " if i in {17, 88} else "  Passed  "
        lines.append(f"{i:3d}/150 Test  #{i}: unit_{i} ........................{status} 0.02 sec")
    lines.append("")
    lines.append("99% tests passed, 2 tests failed out of 150")
    lines.append("")
    lines.append("Total Test time (real) =   3.21 sec")
    lines.append("")
    lines.append("The following tests FAILED:")
    lines.append("\t 17 - unit_17 (Failed)")
    lines.append("\t 88 - unit_88 (Failed)")
    lines.append("Errors while running CTest")
    return "\n".join(lines) + "\n"


TASK_UUID = "3f2b8c1e-9a7d-4e21-b5c3-0d1e2f3a4b5c"


def _ffmpeg_log() -> str:
    lines = [
        "ffmpeg version 6.1.1 Copyright (c) 2000-2023 the FFmpeg developers",
        "Input #0, rtsp, from 'rtsp://admin:hunter2@10.0.0.5:554/stream1':",
        "  Metadata:",
        "    title           : Media Presentation",
        "  Duration: N/A, start: 0.000000, bitrate: N/A",
        "  Stream #0:0: Video: h264 (High), yuv420p(progressive), 1920x1080, 25 fps, 25 tbr",
        "Stream mapping:",
        "  Stream #0:0 -> #0:0 (h264 (native) -> h264 (libx264))",
        "Output #0, flv, to 'rtmp://live.example/app/key':",
        "  Stream #0:0: Video: h264 (libx264), yuv420p, 1920x1080, q=2-31, 25 fps",
    ]
    for i in range(400):
        lines.append(f"[h264 @ 0x55d{i:05x}a0] non-existing PPS {i % 4} referenced")
        lines.append(f"[h264 @ 0x55d{i:05x}a0] decode_slice_header error")
        lines.append(f"[h264 @ 0x55d{i:05x}a0] no frame!")
        if i % 10 == 0:
            lines.append(
                f"frame= {i * 5:5d} fps= 25 q=28.0 size=    {i * 10}kB time=00:00:{i % 60:02d}.00 "
                "bitrate=1500.2kbits/s speed=1.0x"
            )
    lines.append(
        f"2026-12-21 10:00:01.123 ERROR [task {TASK_UUID}] rtsp connect timeout after 5000 ms"
    )
    lines.append(
        "2026-12-21 10:00:02.456 INFO report "
        + json.dumps({"taskId": TASK_UUID, "status": "failed", "code": 504, "extra": "x" * 600})
    )
    lines.append("[flv @ 0x55d0000b0] Failed to update header with correct duration.")
    return "\n".join(lines) + "\n"


def _generic_log() -> str:
    lines = []
    for i in range(500):
        lines.append(f"2026-12-21T08:00:{i % 60:02d}.{i:03d}Z INFO worker-3 heartbeat seq={i} ok")
        if i == 250:
            lines.append("2026-12-21T08:04:10.250Z ERROR worker-3 disk quota exceeded on /data")
            lines.append("Traceback (most recent call last):")
            lines.append('  File "/app/worker.py", line 88, in flush')
            lines.append("    fh.write(buf)")
            lines.append("OSError: [Errno 122] Disk quota exceeded")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 规则包
# ---------------------------------------------------------------------------


def test_small_output_passes_through_but_is_redacted() -> None:
    result = compact_output("ok\npassword=hunter2\n", command="echo")
    assert result.pack is None and not result.compacted
    assert result.text == "ok\npassword=***\n"


def test_compile_log_ninja_keeps_first_error_block_and_folds_progress() -> None:
    log = _cmake_ninja_log()
    result = compact_output(log, command="cmake --build build")
    assert result.pack == PACK_COMPILE
    text = result.text
    # 首个错误的完整诊断块：包含文件链、模板实例化链、源码/插入符与 note
    for line in GCC_FIRST_ERROR.splitlines():
        assert line in text, line
    assert text.index("In file included from /src/app/main.cpp:3:") < text.index(
        "error: no matching function"
    )
    # 其他错误保留且重复计数
    assert "'undeclared_thing' was not declared in this scope  (×2)" in text
    # warning 按类去重计数
    assert re.search(r"warning: unused variable 'tmp' \[-Wunused-variable\]  \(×6\)", text)
    # 进度行折叠，只留最后一行
    assert "[1/240]" not in text
    assert "最后一行：[180/240]" in text
    assert "ninja: build stopped: subcommand failed." in text
    assert "FAILED: src/CMakeFiles/app.dir/main.cpp.o" in text
    assert len(text) < len(log) / 2


def test_compile_log_make_keeps_error_n_lines() -> None:
    result = compact_output(_make_log(), command="make -j8")
    assert result.pack == PACK_COMPILE
    assert "error: expected ';' before '}' token" in result.text
    assert "make: *** [Makefile:91: all] Error 2" in result.text
    assert (
        "make[2]: *** [CMakeFiles/demo.dir/build.make:76: CMakeFiles/demo.dir/net.cpp.o] Error 1"
        in result.text
    )
    assert "Building CXX object CMakeFiles/demo.dir/src/unit5.cpp.o" not in result.text


def test_compile_log_detected_by_content_without_command() -> None:
    assert detect_pack(None, _make_log()) == PACK_COMPILE


def test_pytest_failure_kept_and_progress_folded() -> None:
    result = compact_output(_pytest_log(), command="uv run pytest -q")
    assert result.pack == PACK_TEST
    text = result.text
    assert "test_decode_frame" in text
    assert "E       AssertionError: assert 1280 == 1920" in text
    assert "tests/test_mod7.py:33: AssertionError" in text
    assert "FAILED tests/test_mod7.py::test_decode_frame" in text
    assert "1 failed, 399 passed in 12.34s" in text
    assert "collected 412 items" in text
    assert "tests/test_mod3.py" not in text  # 进度行已折叠
    assert "pytest 进度行 40 行" in text
    # Captured 段只保留前几行
    assert "debug line 0" in text and "debug line 150" not in text
    # 回溯出现在 FAILURES 横幅之后、摘要之前
    assert (
        text.index("FAILURES")
        < text.index("AssertionError: assert")
        < text.index("short test summary info")
    )


def test_gtest_failure_message_kept_ok_cases_folded() -> None:
    result = compact_output(_gtest_log(), command="./build/codec_tests")
    assert result.pack == PACK_TEST
    text = result.text
    assert "/src/tests/codec_test.cpp:77: Failure" in text
    assert "    Which is: 41" in text
    assert "[  FAILED  ] CodecTest.Case123 (3 ms)" in text
    assert "[  PASSED  ] 299 tests." in text
    assert " 1 FAILED TEST" in text
    assert "CodecTest.Case5" not in text
    assert "GoogleTest 通过用例 299 个" in text


def test_ctest_failed_tests_and_summary() -> None:
    result = compact_output(_ctest_log(), command="ctest --test-dir build")
    assert result.pack == PACK_TEST
    text = result.text
    assert "Test  #17: unit_17" in text and "Test  #88: unit_88" in text
    assert "unit_5 " not in text
    assert "99% tests passed, 2 tests failed out of 150" in text
    assert "The following tests FAILED:" in text
    assert "88 - unit_88 (Failed)" in text
    assert "CTest 通过用例 148 个" in text


def test_ffmpeg_log_topology_spam_and_uuids() -> None:
    log = _ffmpeg_log()
    result = compact_output(log, command="ffmpeg -i rtsp://cam/stream1 -c:v libx264 -f flv out")
    assert result.pack == PACK_MEDIA
    text = result.text
    assert "Input #0, rtsp" in text
    assert "Stream #0:0: Video: h264 (High)" in text
    assert "Output #0, flv" in text
    assert "Duration: N/A" in text
    # 高频刷屏合并成一行带计数
    assert text.count("non-existing PPS") <= 2
    assert re.search(r"decode_slice_header error  \(×400\)", text)
    assert re.search(r"no frame!  \(×400\)", text)
    # 进度行只留最后一行
    assert "frame=  1950" in text and "frame=     0" not in text
    # ERROR 与 UUID
    assert "rtsp connect timeout" in text
    assert f"受影响任务 UUID：{TASK_UUID}" in text
    # 大 JSON 压成关键字段
    assert "taskId=" in text and "status=failed" in text and "x" * 100 not in text
    # URL 里的密码被脱敏
    assert "hunter2" not in text
    assert len(text) < len(log) / 5


def test_generic_log_fold_keeps_errors_and_traceback() -> None:
    log = _generic_log()
    result = compact_output(log, command="journalctl -u worker")
    assert result.pack == PACK_GENERIC
    text = result.text
    assert "ERROR worker-3 disk quota exceeded on /data" in text
    assert "Traceback (most recent call last):" in text
    assert '  File "/app/worker.py", line 88, in flush' in text
    assert "OSError: [Errno 122] Disk quota exceeded" in text
    assert re.search(r"heartbeat seq=\d+ ok  \(×\d+\)", text)
    assert len(text) < 3000


def test_normalize_template() -> None:
    a = normalize_template(
        "2026-12-21T08:00:01.5Z [h264 @ 0x55d1] seq=12 id=3f2b8c1e-9a7d-4e21-b5c3-0d1e2f3a4b5c"
    )
    b = normalize_template(
        "2026-12-22T09:10:11Z [h264 @ 0xdeadbeef] seq=999 id=00000000-0000-0000-0000-000000000000"
    )
    assert a == b


# ---------------------------------------------------------------------------
# 脱敏 / 回退 / 熔断
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ("password=hunter2", "hunter2"),
        ("DB_PASSWORD: 's3cr3t!'", "s3cr3t!"),
        ('{"access_token": "eyJhbGciOiJIUzI1NiJ9.abc"}', "eyJhbGciOiJIUzI1NiJ9"),
        ("Authorization: Bearer abcdef123456789", "abcdef123456789"),
        ("curl -H 'Authorization: Basic dXNlcjpwYXNz'", "dXNlcjpwYXNz"),
        ("api_key=sk-live-123abc", "sk-live-123abc"),
        ("Cookie: SESSIONID=abc123; theme=dark", "abc123"),
        ("aws key AKIAIOSFODNN7EXAMPLE used", "AKIAIOSFODNN7EXAMPLE"),
        ("git clone https://user:ghp_secret@github.com/x/y", "ghp_secret"),
    ],
)
def test_redact_secrets(raw: str, secret: str) -> None:
    redacted = redact(raw)
    assert secret not in redacted
    assert "***" in redacted


def test_redact_keeps_harmless_values() -> None:
    text = "max_tokens=4096 prompt_tokens: 120\nint token = parse(buf);"
    assert redact(text) == text


def test_fallback_head_tail_keeps_end() -> None:
    lines = [f"line {i} " + "x" * 50 for i in range(2000)]
    lines.insert(1000, "make: *** [all] Error 2")
    text, omitted = head_tail("\n".join(lines), 4000)
    assert text.startswith("line 0 ")
    assert "line 1999 " in text
    assert "…省略" in text
    assert "make: *** [all] Error 2" in text  # 中间的退出码行不丢
    assert omitted > 1000


def test_exception_in_pack_falls_back_to_head_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(lines: list[str], deadline: object) -> list[str]:
        raise RuntimeError("bug")

    monkeypatch.setitem(output_filter._PACKS, PACK_GENERIC, boom)
    log = "\n".join(f"unique line {i} {'y' * i}" for i in range(400))
    result = compact_output(log, budget=3000)
    assert result.pack == PACK_HEAD_TAIL
    assert result.fallback_reason is not None and "RuntimeError" in result.fallback_reason
    assert "unique line 0 " in result.text and "unique line 399 " in result.text


def test_time_budget_circuit_breaker() -> None:
    log = _generic_log() * 4
    result = compact_output(log, time_budget=-1.0)
    assert result.pack == PACK_HEAD_TAIL
    assert result.fallback_reason is not None and "超时" in result.fallback_reason


def test_pack_output_over_budget_is_head_tailed() -> None:
    log = "\n".join(f"distinct message kind {chr(65 + i % 26)}{i} " + "z" * 80 for i in range(600))
    result = compact_output(log, budget=5000)
    assert len(result.text) <= 5200
    assert "…省略" in result.text


# ---------------------------------------------------------------------------
# 留底与回读工具
# ---------------------------------------------------------------------------


async def test_run_command_spills_and_result_tools_read_back(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path, confine_to_root=False)
    spill_base = tmp_path / "sess"
    registry.context = replace(registry.context, spill_dir=spill_base)

    script = tmp_path / "spam.py"
    script.write_text(
        "for i in range(3000):\n"
        "    print(f'INFO tick {i} token=abc{i}')\n"
        "print('FATAL boom at the end')\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{script}"'
    output = await registry.execute("run_command", json.dumps({"command": command}))
    assert output.startswith("退出码：0\n")
    assert "FATAL boom at the end" in output
    match = re.search(
        r"完整输出已留底：ref=(out-\d+)（(\d+) 行），用 result_read / result_search 查看", output
    )
    assert match, output[-300:]
    ref = match.group(1)
    assert match.group(2) == "3001"
    stored = spill_root(registry.context) / f"{ref}.txt"
    assert stored.is_file() and stored.parent == spill_base / "tool-outputs"
    assert "token=***" in stored.read_text(encoding="utf-8")  # 留底的原文也已脱敏

    page = await registry.execute(
        "result_read", json.dumps({"ref": ref, "offset": 1500, "limit": 3})
    )
    assert page.splitlines()[0] == "  1500\tINFO tick 1499 token=***"
    assert "offset=1503" in page

    found = await registry.execute(
        "result_search", json.dumps({"ref": ref, "pattern": "tick 2500\\b", "context": 1})
    )
    assert "  2501:\tINFO tick 2500 token=***" in found
    assert "  2500-\tINFO tick 2499" in found
    assert "匹配 1 行" in found

    with pytest.raises(ToolError):
        await registry.execute("result_read", json.dumps({"ref": "../etc/passwd"}))
    with pytest.raises(ToolError):
        await registry.execute("result_read", json.dumps({"ref": "out-99999"}))
    with pytest.raises(ToolError):
        await registry.execute("result_search", json.dumps({"ref": ref, "pattern": "("}))


async def test_small_command_output_is_not_spilled(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path, confine_to_root=False)
    registry.context = replace(registry.context, spill_dir=tmp_path / "s")
    output = await registry.execute("run_command", json.dumps({"command": "echo hi"}))
    assert output == "退出码：0\nhi\n"
    assert not (tmp_path / "s").exists()


def test_save_spill_numbers_refs_and_session_dir(tmp_path: Path) -> None:
    context = ToolContext(root=tmp_path, spill_dir=tmp_path / "abc")
    assert save_spill(context, "one") == "out-1"
    assert save_spill(context, "two") == "out-2"
    # 新的上下文（如恢复会话）在已有编号之后继续
    (tmp_path / "other" / "tool-outputs").mkdir(parents=True)
    (tmp_path / "other" / "tool-outputs" / "out-7.txt").write_text("x", encoding="utf-8")
    assert save_spill(ToolContext(root=tmp_path, spill_dir=tmp_path / "other"), "y") == "out-8"
    assert session_spill_dir(tmp_path / "20261221-abc.jsonl") == tmp_path / "20261221-abc"


def test_result_tools_are_read_only(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    for name in ("result_read", "result_search"):
        tool = registry.get(name)
        assert tool is not None and tool.read_only


@pytest.mark.parametrize(
    "command",
    [
        "sed -n '1,80p' tests/test_providers.py",
        "git diff 646a7557^ xsgent/subagent-7 -- src/xsgent/tui/app.py tests/test_web.py",
        "cd /repo && grep -nE 'effort|providers' tests/test_tui.py | head -120",
        "git -C /repo show HEAD:tests/test_cli.py",
    ],
)
def test_inspect_commands_on_test_files_are_not_misclassified(command: str) -> None:
    """用 sed/grep/git diff 看 tests/test_*.py 源码时，不误判为 test-output 或 generic-log-fold。"""
    source = "\n".join(f"def test_case_{i}(): assert {i} == {i}" for i in range(180))
    assert detect_pack(command, source) == PACK_HEAD_TAIL
    # 在 12K 字符与 300 行以内直接原样返回，不被折叠
    res = compact_output(source, command=command)
    assert res.pack is None and not res.compacted
    assert res.text == source

    # 超出 12K 预算时只走结构保真的 head-tail，不走 test-output / generic-log-fold
    huge = "\n".join(f"line_{i:04d} = " + "x" * 60 for i in range(400))
    res_huge = compact_output(huge, command=command)
    assert res_huge.pack == PACK_HEAD_TAIL
    assert "[test-output 摘要]" not in res_huge.text
    assert "[generic-log-fold 摘要]" not in res_huge.text
    assert "line_0000" in res_huge.text and "line_0399" in res_huge.text


@pytest.mark.parametrize(
    "command",
    [
        "timeout 28 uv run pytest -q tests/test_tui.py",
        "uv run pytest tests/test_tui.py | tail -40",
        "cd /repo && python3 -m pytest tests/test_cli.py",
        "./build/codec_tests --gtest_filter=Codec.*",
    ],
)
def test_real_test_runners_still_match_test_pack(command: str) -> None:
    """真正执行测试（哪怕前面包了 timeout / uv run / cd 或后面接 tail）依然命中 test-output。"""
    assert detect_pack(command, "some output") == PACK_TEST


@pytest.mark.parametrize(
    "command",
    [
        "sed -n '1,40p' src/xsgent/cli.py",
        "git status --short",
        "git diff HEAD -- src/ tests/",
        "git log -n 5 --oneline",
        "grep -rn 'effort' src/xsgent | head -20",
        "ls -la src/xsgent",
        "cat README.md 2>&1 | wc -l",
        "ls -la src/xsgent 2>/dev/null | head -20",
        "find src -name '*.py' 2> /dev/null | sort",
        "nm -C foo.out &>/dev/null",
        "strings -n 5 app.bin | grep -i audio | head -20",
        "readelf -sW app.out | awk '$4==\"FUNC\"{print $8}'",
        "objdump -d app.out | head -40",
        "iconv -f gbk -t utf-8 README.txt | head -50",
        "sha256sum app.bin",
        "rg 'ModelPool' src/xsgent/",
    ],
)
def test_is_read_only_shell_command_accepts_safe_inspect_commands(command: str) -> None:
    """纯只读源码/仓库查看命令（含安全管道与 2>&1）允许同批自动并发。"""
    assert output_filter.is_read_only_shell_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "echo hi > out.txt",
        "echo hi >/dev/nullfoo",
        "iconv -f gbk -t utf-8 -o out.txt in.txt",
        "cat a.txt >> b.txt",
        "sed -i 's/a/b/g' src/a.py",
        "find . -name '*.tmp' -delete",
        "find . -exec rm {} +",
        "git branch -D feat",
        "git checkout main",
        "uv run pytest -q",
        "echo $(whoami)",
        "echo `id`",
        "cat a.py && rm b.py",
    ],
)
def test_is_read_only_shell_command_rejects_mutations_and_unsafe_syntax(command: str) -> None:
    """含写重定向、命令替换、原地改写或测试/变更命令的一律保持串行。"""
    assert output_filter.is_read_only_shell_command(command) is False


@pytest.mark.parametrize(
    ("command", "text"),
    [
        ("ps -ef", "\n".join(f"root {i} 1 0 09:00 ? 00:00:00 ./svc_{i}" for i in range(280))),
        (
            "systemctl list-unit-files",
            "\n".join(f"unit-{i}.service enabled enabled" for i in range(300)),
        ),
        (
            "python3 -c 'print(open(\"config.json\").read())'",
            "{\n" + ",\n".join(f'  "key_{i}": "val_{i}"' for i in range(400)) + "\n}",
        ),
        (
            "ssh root@host 'ls -la /tmp'",
            "total 100\n"
            + "\n".join(
                f"-rw-r--r-- 1 root root 123 Dec 24 09:00 file_{i}.log" for i in range(200)
            ),
        ),
    ],
)
def test_structured_outputs_use_head_tail_instead_of_generic_log_fold(
    command: str, text: str
) -> None:
    """JSON / ps / systemctl / ls -l 等结构化输出走 head-tail，不误套 generic-log-fold。"""
    assert output_filter.detect_pack(command, text) == output_filter.PACK_HEAD_TAIL
    result = output_filter.compact_output(text, command=command)
    assert result.pack == output_filter.PACK_HEAD_TAIL
    assert "[generic-log-fold" not in result.text


def test_structured_commands_are_not_auto_parallel_read_only() -> None:
    """仅用于避开日志折叠的结构化命令不能被误判为自动并发只读命令。"""
    assert output_filter.is_read_only_shell_command("ps -ef") is False
    assert output_filter.is_read_only_shell_command("systemctl status foo") is False


def test_spill_output_helper_and_already_spilled_flag(tmp_path: Path) -> None:
    """spill_output 超限脱敏留底；already_spilled=True 仅裁剪不重复写文件。"""
    from xsgent.agent.result_tools import load_spill, spill_output, spill_root
    from xsgent.agent.tools import ToolContext

    context = ToolContext(root=tmp_path, spill_dir=tmp_path / "sess")
    text = "\n".join(
        ["HEAD-LINE", *[f"match-{i}: {'x' * 60}" for i in range(200)], "token=abc-secret", "TAIL"]
    )
    out = spill_output(text, context)
    assert "HEAD-LINE" in out
    assert "TAIL" in out
    assert "abc-secret" not in out
    assert "ref=out-1" in out
    assert "TAIL" in load_spill(context, "out-1")

    out_no_dup = spill_output(text, context, already_spilled=True)
    assert "ref=out-" not in out_no_dup
    assert list(spill_root(context).glob("out-*.txt")) == [spill_root(context) / "out-1.txt"]


def test_media_log_merges_2050_pairs_uuids_and_flags_nested_errors() -> None:
    """2050 日志：粘连 UUID 合并、DEBUG/INFO 成对合并、嵌套 RUN_ERROR 不被 code=0 掩盖。"""
    u1 = "16ebac84-deb7-46c1-9537-aa022b072ee7"
    u2 = "a1503b2a-ebc5-47cb-94cd-8414505be264"
    log = "\n".join(
        [
            f"[19] 2026-12-24 08:53:23 290: DEBUG ../../../../src/component/Antares_plugin.cpp:81, "
            f"T:10231, [Antares Engine]: Create plugin=shm_recv, id=INPUT_0_{u1} ...",
            f"[20] 2026-12-24 08:53:23 290: INFO  ../../../../src/component/Antares_plugin.cpp:99, "
            f"T:10231, [Antares Engine]: Create plugin=shm_recv, id=INPUT_0_{u1} successfully!",
            f"[26] 2026-12-24 08:53:24 293: DEBUG ../../../../src/component/Antares_plugin.cpp:81, "
            f"T:10231, [Antares Engine]: Create plugin=shm_recv, id=INPUT_0_{u2} ...",
            f"[27] 2026-12-24 08:53:24 293: INFO  ../../../../src/component/Antares_plugin.cpp:99, "
            f"T:10231, [Antares Engine]: Create plugin=shm_recv, id=INPUT_0_{u2} successfully!",
            "[28] 2026-12-24 08:53:25 100: INFO  [m] [info] <==: POST  200 "
            '{"code":0,"message":"Success","data":{"taskList":[{"status":"RUN_ERROR"}]},'
            '"pad":"' + ("x" * 320) + '"}',
        ]
    )
    res = compact_output(log, command="tail -n 200 MediaTransform.log", threshold_chars=100)
    assert res.pack == PACK_MEDIA
    assert "  (×4)" in res.text
    assert "任务 2 个: 16ebac84, a1503b2a" in res.text
    assert "DEBUG " not in res.text
    assert "INFO " in res.text
    assert "RUN_ERROR" in res.text
    assert "ERROR 1 行" in res.text


def test_ffmpeg_topology_dedup_and_progress_span() -> None:
    """FFmpeg 重复拓扑去重合并，进度行带起止帧与 fps 范围但不暴露旧 frame=     0 行。"""
    log = "\n".join(
        [
            "Input #0, mpegts, from 'udp://127.0.0.1:20000':",
            "  Stream #0:0[0x21]: Video: h264, yuv420p, 1920x1080",
            "Input #0, mpegts, from 'udp://127.0.0.1:20001':",
            "  Stream #0:0[0x21]: Video: h264, yuv420p, 1920x1080",
            "frame=     0 fps= 25.0 q=0.0 size=       0kB time=00:00:00.00 bitrate=   0.0kbits/s",
            "frame=   500 fps= 30.0 q=28.0 size=    1024kB time=00:00:20.00 bitrate= 419.4kbits/s",
        ]
    )
    res = compact_output(log, command="ffmpeg -i udp://127.0.0.1:20000", threshold_chars=100)
    assert res.pack == PACK_MEDIA
    assert "流拓扑 4 行（去重 2 类）" in res.text
    assert "帧 0→500" in res.text
    assert "fps 25..30" in res.text
    assert "frame=   500" in res.text
    assert "frame=     0" not in res.text


def test_ffprobe_structured_query_uses_head_tail_not_media_log() -> None:
    """ffprobe 结构化查询保留文件→流上下文，不走 media-log 全局频次折叠。"""
    cmd = (
        "for f in 01_ts_file/*.ts; do "
        'echo "=== $f ==="; '
        "ffprobe -v error -show_entries stream=index,codec_name,width,height,r_frame_rate "
        '-of default=noprint_wrappers=1 "$f"; '
        "done"
    )
    chunks = []
    for i in range(8):
        chunks.append(f"=== 01_ts_file/task0{i}.ts ===")
        chunks.extend(
            [
                "index=0",
                "codec_name=aac",
                "r_frame_rate=0/0",
                "index=1",
                "codec_name=h264",
                "width=1280",
                "height=720",
                "r_frame_rate=25/1",
                f"[h264 @ 0x55f7dd75340{i}] decode_slice_header error",
                f"[h264 @ 0x55f7dd75340{i}] no frame!",
            ]
        )
    text = "\n".join(chunks) + "\n"
    assert detect_pack(cmd, text) == PACK_HEAD_TAIL
    res = compact_output(text, command=cmd)
    assert res.pack in (None, PACK_HEAD_TAIL)
    assert "[media-log" not in res.text


def test_banner_prefixed_json_and_short_summary_not_generic_folded() -> None:
    """带分组标题的 JSON 输出与短行数 Python 汇总不误走 generic-log-fold。"""
    json_with_banner = "===== NEW xStream2050_Info =====\n{\n" + ",\n".join(
        f'  "field_{i}": {i}' for i in range(180)
    ) + "\n}\n"
    cmd_json = "python3 - <<'EOF'\nprint('ok')\nEOF"
    # 带标题行的 JSON 走 head-tail：预算内（≤8000 字符）原样保留，超预算走 head-tail 而非日志折叠
    assert detect_pack(cmd_json, json_with_banner) == PACK_HEAD_TAIL
    res_json = compact_output(json_with_banner, command=cmd_json)
    assert res_json.pack in (None, PACK_HEAD_TAIL)
    assert "[generic-log-fold" not in res_json.text
    huge_json = "===== NEW xStream2050_Info =====\n{\n" + ",\n".join(
        f'  "field_{i}": "{"v" * 40}_{i}"' for i in range(250)
    ) + "\n}\n"
    res_huge_json = compact_output(huge_json, command=cmd_json)
    assert res_huge_json.pack == PACK_HEAD_TAIL
    assert "[generic-log-fold" not in res_huge_json.text

    # 模拟会话 S22：只有 15 行但字符刚超过 4000，不能把 JSON 字段压成 (+N 个字段)
    short_lines = ["############ OLD_c3 2025-11-17"] + [
        f'[x{i}] {{"codec": "mpeg2", "bitrate": 7500, "fps": "29.97", '
        f'"pad": "{"a" * 260}", "gop": {16 + i}, "refine": {4 + (i % 4)}}}'
        for i in range(14)
    ]
    short_text = "\n".join(short_lines) + "\n"
    assert len(short_text) > 4000
    res_short = compact_output(short_text, command=cmd_json)
    assert res_short.pack is None
    assert "(+14 个字段)" not in res_short.text
    assert '"refine": 5' in res_short.text

