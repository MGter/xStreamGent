"""media 内置插件：纯分析函数、工具行为（替换 ffprobe 执行器）、插件激活与工具贡献点。"""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel, SecretStr

from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry, build_default_registry
from xsgent.config import PluginConfig, Settings, load_settings
from xsgent.extensions.api import Plugin, PluginContext, PluginContribution, PluginError
from xsgent.extensions.builtin import builtin_plugins, media
from xsgent.extensions.builtin import media_analysis as ma
from xsgent.extensions.builtin.media import MediaFramesArgs, MediaPlugin, MediaProbeArgs
from xsgent.extensions.loader import load_extensions
from xsgent.extensions.runtime import ExtensionRuntime


def _settings(**kwargs: Any) -> Settings:
    return Settings(api_key=SecretStr("k"), **kwargs)


# ---- 纯分析函数 -------------------------------------------------------------


def _frames(pts: list[int | None], keys: set[int]) -> list[ma.Sample]:
    return [ma.Sample(pts=p, key=i in keys) for i, p in enumerate(pts)]


def test_parse_rational() -> None:
    assert ma.parse_rational("1/90000") == Fraction(1, 90000)
    assert ma.parse_rational("16:9") == Fraction(16, 9)
    assert ma.parse_rational("0/0") is None
    assert ma.parse_rational("N/A") is None
    assert ma.parse_rational(None) is None


def test_gop_lengths() -> None:
    keys = [False, True, False, False, True, False, True, False]
    assert ma.gop_lengths(keys) == ([3, 2], 1, 2)
    assert ma.gop_lengths([False, False]) == ([], 2, 0)


def test_analyze_clean_stream() -> None:
    samples = _frames([i * 3000 for i in range(30)], {0, 10, 20})
    report = ma.analyze(samples, Fraction(1, 90000))
    assert report.count == 30 and report.key_count == 3
    assert report.gop_lengths == [10, 10] and report.tail_gop == 10
    assert report.gop_durations == [Fraction(1, 3), Fraction(1, 3)]
    assert report.nominal_delta == 3000
    assert report.anomalies == []
    text = ma.format_report(report)
    assert "GOP（2 个完整）" in text and "分布 10×2" in text
    assert "未发现" in text and "33.333 ms" in text


def test_analyze_detects_anomalies() -> None:
    pts: list[int | None] = [0, 3000, 6000, 15000, 18000, 18000, 12000, None, None, 21000, 24000]
    report = ma.analyze(_frames(pts, {0}), Fraction(1, 90000))
    kinds = [(a.kind, a.index) for a in report.anomalies]
    assert ("gap", 3) in kinds  # 6000 → 15000：缺 2 帧
    assert ("duplicate", 5) in kinds
    assert ("backward", 6) in kinds
    assert ("missing", 7) in kinds
    gap = next(a for a in report.anomalies if a.kind == "gap")
    assert "约缺 2 帧" in gap.detail and gap.start == 6000 and gap.end == 15000
    assert report.anomaly_counts()["missing"] == 2
    text = ma.format_report(report)
    assert "跳变/疑似丢帧 1" in text and "缺失时间戳 2" in text
    assert "[0.066667 → 0.166667 s]" in text


def test_anomaly_list_is_capped() -> None:
    pts = [i * 1000 if i % 2 else i * 1000 + 50_000 for i in range(200)]
    report = ma.analyze(_frames(cast(list[int | None], pts), {0}), Fraction(1, 1000))
    assert len(report.anomalies) > 30
    text = ma.format_report(report, max_anomalies=30)
    assert f"前 30 / {len(report.anomalies)}" in text
    assert text.count("\n- #") == 30


def test_packets_use_dts_and_flag_pts_below_dts() -> None:
    packets = [
        {"pts": 0, "dts": -2048, "duration": 1024, "flags": "K__"},
        {"pts": 4096, "dts": -1024, "flags": "___"},
        {"pts": 2048, "dts": 0, "flags": "___"},
        {"pts": 512, "dts": 1024, "flags": "___"},  # pts < dts：坏包
        {"pts": 5120, "dts": 2048, "flags": "K__"},
    ]
    report = ma.analyze(ma.samples_from_packets(packets), Fraction(1, 10240), mode="packets")
    assert report.first_ts == -2048 and report.nominal_delta == 1024
    assert [a.kind for a in report.anomalies] == ["pts_lt_dts"]
    assert report.gop_lengths == [4]
    assert "DTS 间隔" in ma.format_report(report)


def test_samples_from_frames_fallbacks() -> None:
    samples = ma.samples_from_frames(
        [
            {"key_frame": 1, "pts": 0, "pkt_duration": 1024, "pict_type": "I"},
            {"key_frame": 0, "best_effort_timestamp": 1024, "duration": "1024"},
        ]
    )
    assert samples[0] == ma.Sample(pts=0, duration=1024, key=True, pict_type="I")
    assert samples[1].pts == 1024 and samples[1].duration == 1024 and not samples[1].key


def test_all_keyframes_audio() -> None:
    report = ma.analyze(_frames([i * 1024 for i in range(10)], set(range(10))), Fraction(1, 48000))
    text = ma.format_report(report)
    assert "全部是关键帧" in text and "未闭合" not in text


PROBE_JSON: dict[str, Any] = {
    "streams": [
        {
            "index": 0,
            "codec_name": "h264",
            "codec_type": "video",
            "profile": "High",
            "level": 41,
            "width": 1920,
            "height": 1080,
            "pix_fmt": "yuv420p",
            "color_space": "bt709",
            "color_transfer": "bt709",
            "color_primaries": "bt709",
            "color_range": "tv",
            "r_frame_rate": "30000/1001",
            "avg_frame_rate": "2997/100",
            "time_base": "1/90000",
            "start_pts": 3003,
            "start_time": "0.033367",
            "bit_rate": "4000000",
            "nb_frames": "300",
        },
        {
            "index": 1,
            "codec_name": "aac",
            "codec_type": "audio",
            "profile": "LC",
            "sample_rate": "48000",
            "channels": 2,
            "channel_layout": "stereo",
            "sample_fmt": "fltp",
            "time_base": "1/48000",
            "start_pts": 0,
            "start_time": "0.000000",
        },
    ],
    "format": {
        "format_name": "mpegts",
        "format_long_name": "MPEG-TS (MPEG-2 Transport Stream)",
        "duration": "10.010000",
        "bit_rate": "4200000",
        "size": "5255250",
    },
}


def test_summarize_probe() -> None:
    text = ma.summarize_probe(PROBE_JSON, source="a.ts")
    assert text.startswith("a.ts：容器 mpegts（MPEG-TS")
    assert "总码率 4.200 Mb/s" in text and "大小 5255250 字节" in text
    assert "#0 video h264 (High) level 41 (4.1)" in text
    assert "1920x1080" in text and "色彩 bt709/bt709/bt709 range tv" in text
    assert "r_frame_rate 30000/1001≈29.970 / avg_frame_rate 2997/100≈29.970" in text
    assert f"start_pts 3003 ({float(Fraction(3003, 90000)):.6f} s)" in text
    assert "48000 Hz，2 ch stereo，fltp" in text
    expected_ms = float(Fraction(3003, 90000)) * 1000
    assert f"{expected_ms:+.3f} ms" in text
    assert "VFR" in text


# ---- 工具行为（替换 ffprobe 执行器） -----------------------------------------


class FakeRunner:
    def __init__(self, payload: dict[str, Any] | None = None, code: int = 0, err: bytes = b""):
        self.payload = payload or {}
        self.code = code
        self.err = err
        self.calls: list[list[str]] = []

    async def __call__(self, argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
        self.calls.append(argv)
        return self.code, json.dumps(self.payload).encode(), self.err


@pytest.fixture
def fake_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media, "_which", lambda program: f"/usr/bin/{program}")


def _ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(root=tmp_path.resolve())


async def test_probe_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ffprobe: None):
    (tmp_path / "a.ts").write_bytes(b"x")
    runner = FakeRunner(PROBE_JSON)
    monkeypatch.setattr(media, "run_process", runner)
    text = await media.MediaTools().probe(MediaProbeArgs(path="a.ts"), _ctx(tmp_path))
    assert "a.ts：容器 mpegts" in text
    (argv,) = runner.calls
    assert argv[0] == "/usr/bin/ffprobe" and argv[-1] == str(tmp_path.resolve() / "a.ts")
    assert "-show_streams" in argv and "-show_format" in argv


async def test_probe_accepts_url(monkeypatch: pytest.MonkeyPatch, fake_ffprobe: None, tmp_path):
    runner = FakeRunner(PROBE_JSON)
    monkeypatch.setattr(media, "run_process", runner)
    url = "rtmp://example.invalid/live/x"
    await media.MediaTools().probe(MediaProbeArgs(path=url), _ctx(tmp_path))
    assert runner.calls[0][-1] == url


async def test_probe_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ffprobe: None):
    tools = media.MediaTools()
    with pytest.raises(ToolError, match="不存在"):
        await tools.probe(MediaProbeArgs(path="nope.mp4"), _ctx(tmp_path))
    with pytest.raises(ToolError, match="越界"):
        await tools.probe(MediaProbeArgs(path="/etc/hostname"), _ctx(tmp_path))
    (tmp_path / "bad.mp4").write_bytes(b"x")
    monkeypatch.setattr(media, "run_process", FakeRunner(code=1, err=b"Invalid data found"))
    with pytest.raises(ToolError, match="Invalid data found"):
        await tools.probe(MediaProbeArgs(path="bad.mp4"), _ctx(tmp_path))


async def test_missing_ffprobe_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media, "_which", lambda program: None)
    (tmp_path / "a.mp4").write_bytes(b"x")
    with pytest.raises(ToolError) as info:
        await media.MediaTools().probe(MediaProbeArgs(path="a.mp4"), _ctx(tmp_path))
    assert "apt install ffmpeg" in str(info.value) and "brew install ffmpeg" in str(info.value)


async def test_frames_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ffprobe: None):
    (tmp_path / "a.mp4").write_bytes(b"x")
    frames = [{"key_frame": int(i % 5 == 0), "pts": i * 1024, "duration": 1024} for i in range(40)]
    runner = FakeRunner(
        {
            "frames": frames,
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264", "time_base": "1/10240"}
            ],
        }
    )
    monkeypatch.setattr(media, "run_process", runner)
    tools = media.MediaTools()
    text = await tools.frames(MediaFramesArgs(path="a.mp4", max_frames=20), _ctx(tmp_path))
    assert "共 20 帧" in text and "分布 5×3" in text and "只分析了前 20" in text
    argv = runner.calls[0]
    assert argv[argv.index("-read_intervals") + 1] == f"%+#{20 + media.REORDER_SLACK}"
    assert argv[argv.index("-select_streams") + 1] == "v:0"

    await tools.frames(
        MediaFramesArgs(path="a.mp4", mode="packets", read_intervals="30%+10"), _ctx(tmp_path)
    )
    argv = runner.calls[1]
    assert argv[argv.index("-read_intervals") + 1] == "30%+10"
    assert "packet=" in argv[argv.index("-show_entries") + 1]

    with pytest.raises(ToolError, match="流说明符"):
        await tools.frames(MediaFramesArgs(path="a.mp4", stream="v;rm"), _ctx(tmp_path))
    with pytest.raises(ToolError, match="read_intervals"):
        await tools.frames(MediaFramesArgs(path="a.mp4", read_intervals="-x y"), _ctx(tmp_path))


# ---- 插件激活与工具贡献点 ---------------------------------------------------


def test_media_plugin_activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media, "_which", lambda program: None)
    ctx = PluginContext(name="media", root=tmp_path, home=tmp_path, env={}, options={})
    contribution = MediaPlugin().activate(ctx)
    assert [t.name for t in contribution.tools] == ["media_probe", "media_frames"]
    assert all(t.read_only for t in contribution.tools)
    assert "media_probe" in contribution.prompt_notes[0]
    assert "未找到" in contribution.summary[0]
    bad = PluginContext(name="media", root=tmp_path, home=tmp_path, env={}, options={"x": 1})
    with pytest.raises(PluginError, match="未知选项"):
        MediaPlugin().activate(bad)
    zero = PluginContext(name="media", root=tmp_path, home=tmp_path, env={}, options={"timeout": 0})
    with pytest.raises(PluginError, match="timeout"):
        MediaPlugin().activate(zero)


def test_media_is_builtin_and_enabled_by_config(tmp_path: Path) -> None:
    assert "media" in {p.name for p in builtin_plugins()}
    path = tmp_path / "config.toml"
    path.write_text('api_key = "k"\n[plugins.media]\nffprobe = "ffprobe"\n', encoding="utf-8")
    settings = load_settings(env={}, path=path)
    loaded = load_extensions(settings, tmp_path, home=tmp_path)
    assert {t.name for t in loaded.tools} == {"media_probe", "media_frames"}
    assert all(t.source == "plugin:media" for t in loaded.tools)
    status = next(p for p in loaded.plugins if p.name == "media")
    assert status.active and status.tools == ("media_probe", "media_frames")


class _NoArgs(BaseModel):
    pass


async def _noop(args: Any, context: ToolContext) -> str:
    return "ok"


class ToolPlugin:
    def __init__(self, name: str, *tool_names: str) -> None:
        self.name = name
        self.description = name
        self._tools = tuple(
            Tool(name=n, description=n, args_model=_NoArgs, handler=_noop) for n in tool_names
        )

    def activate(self, ctx: PluginContext) -> PluginContribution:
        return PluginContribution(tools=self._tools)


async def test_plugin_tools_registered_by_runtime(tmp_path: Path) -> None:
    first = ToolPlugin("first", "alpha", "read_file")  # read_file 与内置工具重名
    second = ToolPlugin("second", "alpha", "beta")  # alpha 与插件 first 重名
    available = {p.name: (cast(Plugin, p), "builtin") for p in (first, second)}
    settings = _settings(plugins=(PluginConfig(name="first"), PluginConfig(name="second")))
    loaded = load_extensions(settings, tmp_path, available=available, home=tmp_path)
    assert [t.name for t in loaded.tools] == ["alpha", "read_file", "beta"]
    assert any("alpha" in n and "重名" in n for n in loaded.notices)

    runtime = ExtensionRuntime(loaded, None)
    registry: ToolRegistry = build_default_registry(tmp_path)
    builtin_read = registry.get("read_file")
    notices: list[str] = []
    await runtime.prepare_turn(registry, notices.append)
    alpha = registry.get("alpha")
    assert alpha is not None and alpha.source == "plugin:first"
    assert registry.get("beta") is not None
    assert registry.get("read_file") is builtin_read  # 内置优先
    assert await registry.execute("beta", "{}") == "ok"
    await runtime.prepare_turn(registry, notices.append)  # 再来一回合也不重复注册报错


def test_runtime_created_with_only_plugins(tmp_path: Path) -> None:
    settings = _settings(plugins=(PluginConfig(name="media"),))
    runtime = ExtensionRuntime.create(settings, tmp_path)
    assert runtime is not None and runtime.mcp is None


# ---- 集成测试：真实 ffmpeg/ffprobe -------------------------------------------


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="需要 ffmpeg 与 ffprobe",
)
async def test_real_ffprobe_gop(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=10",
            "-g", "5", "-pix_fmt", "yuv420p",
            str(clip),
        ],
        check=True,
        timeout=60,
    )  # fmt: skip
    tools = media.MediaTools()
    ctx = _ctx(tmp_path)
    probe = await tools.probe(MediaProbeArgs(path="clip.mp4"), ctx)
    assert "64x64" in probe and "#0 video" in probe
    for mode in ("frames", "packets"):
        text = await tools.frames(MediaFramesArgs(path="clip.mp4", mode=cast(Any, mode)), ctx)
        assert "共 10" in text and "关键帧 2" in text
        assert "最小 5，最大 5" in text, text
        assert "未发现" in text, text


@pytest.mark.parametrize("name", ["ffmpeg", "cpp-build"])
def test_builtin_skill_files_have_frontmatter(name: str) -> None:
    skills = Path(media.__file__).parent / "skills"
    text = (skills / name / "SKILL.md").read_text(encoding="utf-8")
    head, _, body = text.removeprefix("---\n").partition("\n---\n")
    fields = dict(line.split(": ", 1) for line in head.splitlines())
    assert fields["name"] == name and fields["description"].strip()
    assert len(body) > 2000
