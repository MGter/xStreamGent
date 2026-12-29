"""media 内置插件：用 ffprobe 做确定性的音视频分析，结果压成摘要交给模型。

启用方式（~/.xsgent/config.toml）::

    [plugins.media]
    ffprobe = "/opt/ffmpeg/bin/ffprobe"  # 可选，默认在 PATH 里找 ffprobe
    timeout = 120                        # 可选，单次 ffprobe 超时秒数

贡献两个只读工具（启用后才注册，不占默认工具 schema）：

- ``media_probe(path)``：容器/时长/码率 + 每路流的编码、分辨率、帧率、色彩、timebase、起始 PTS；
- ``media_frames(path, stream, mode, max_frames, read_intervals)``：GOP 分布、时间戳跳变/回退/
  重复/缺失、帧间隔抖动，输出统计 + 异常区间。

分析逻辑在 ``media_analysis``（纯函数），这里只负责参数校验、调用 ffprobe 与错误提示。
"""

from __future__ import annotations

import asyncio  # 异步子进程
import contextlib
import json  # 解析 ffprobe 输出
import re  # 参数校验
import shutil  # 找 ffprobe 可执行文件
from collections.abc import Awaitable, Callable  # 可替换的进程执行器
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.tools import (
    Tool,
    ToolContext,
    ToolError,
    read_process_streams_bounded,
    spawn_options,
    terminate_process_tree,
)
from xsgent.extensions.api import PluginContext, PluginContribution, PluginError
from xsgent.extensions.builtin import media_analysis as analysis

DEFAULT_FFPROBE = "ffprobe"
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_FRAMES_LIMIT = 200_000
# frames 模式按包数限制读取范围；解码器有重排延迟，多读一些包再截断，避免末尾误报跳变
REORDER_SLACK = 16
URL_PATTERN = re.compile(r"^(https?|rtmps?|rtsp|srt|udp|rtp)://", re.IGNORECASE)
# ffprobe 流说明符：v:0、a、a:1、0、s:0 等
STREAM_PATTERN = re.compile(r"^(?:[vVasdt](?::\d+)?|\d+)$")
READ_INTERVALS_PATTERN = re.compile(r"^[0-9%+#:.,\-]+$")

INSTALL_HINT = (
    "没有找到 ffprobe。请先安装 FFmpeg：Debian/Ubuntu `sudo apt install ffmpeg`，"
    'macOS `brew install ffmpeg`，或在 [plugins.media] 里用 ffprobe = "/路径/ffprobe" 指定。'
)

PROMPT_NOTE = """\
Media analysis (plugin `media`): to inspect audio/video files or streams use `media_probe`
(container, codecs, resolution, frame rates, color, time_base, start PTS, A/V start offset)
and `media_frames` (GOP lengths, PTS/DTS jumps, backwards steps, duplicates, missing
timestamps, frame-interval jitter) instead of running ffprobe yourself and reading raw JSON.
For timestamp math use `calculate`: pts_to_seconds(pts, "1/90000"), seconds_to_pts,
rescale(v, from_tb, to_tb) (= av_rescale_q), timecode/to_timecode, bitrate/filesize/duration."""

Runner = Callable[[list[str], float], Awaitable[tuple[int, bytes, bytes]]]


async def run_process(argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    """执行 ffprobe，返回（退出码, stdout, stderr）；超时杀掉进程并抛 ToolError。"""
    from xsgent.agent.process_environment import build_target_env

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            env=build_target_env(profile="media").env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **spawn_options(),
        )
    except FileNotFoundError as exc:
        raise ToolError(INSTALL_HINT) from exc
    except OSError as exc:
        raise ToolError(f"无法启动 ffprobe：{exc}") from exc
    try:
        stdout, stderr, truncated = await read_process_streams_bounded(process, timeout=timeout)
    except TimeoutError as exc:
        await terminate_process_tree(process)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5)
        raise ToolError(
            f"ffprobe 超过 {timeout:g} 秒未完成；文件太大时缩小 max_frames 或用 read_intervals"
            "（例如 '30%+10' 表示从 30 秒处读 10 秒）"
        ) from exc
    except BaseException:
        await terminate_process_tree(process)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5)
        raise
    if truncated:
        raise ToolError("命令输出超过上限，执行结果不完整；请检查实际状态后再操作。")
    return process.returncode or 0, stdout, stderr


def _which(program: str) -> str | None:
    return shutil.which(program)


class MediaProbeArgs(BaseModel):
    """查看媒体文件/流的容器与各路流参数。"""

    path: str = Field(
        description="媒体文件路径（相对工作区）或 URL（http/https/rtmp/rtsp/srt/udp/rtp）"
    )


class MediaFramesArgs(BaseModel):
    """逐帧/逐包分析一路流的 GOP 与时间戳。"""

    path: str = Field(description="媒体文件路径（相对工作区）或 URL")
    stream: str = Field(
        default="v:0", description="ffprobe 流说明符：v:0 第一路视频、a:0 第一路音频、或流序号"
    )
    mode: Literal["frames", "packets"] = Field(
        default="frames",
        description=(
            "frames：解码后的帧（展示顺序，看 PTS，较慢）；packets：不解码的包"
            "（解码顺序，看 DTS 并检查 pts<dts，快得多，适合大文件）"
        ),
    )
    max_frames: int = Field(
        default=20_000, ge=1, le=MAX_FRAMES_LIMIT, description="最多分析多少帧/包"
    )
    read_intervals: str | None = Field(
        default=None,
        description="ffprobe -read_intervals，例如 '30%+10'（从 30 秒读 10 秒）、'%+#500'",
    )


class MediaTools:
    """持有 ffprobe 配置，提供两个工具的处理函数。"""

    def __init__(self, ffprobe: str = DEFAULT_FFPROBE, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.ffprobe = ffprobe
        self.timeout = timeout

    def executable(self) -> str:
        found = _which(self.ffprobe)
        if found is None:
            raise ToolError(INSTALL_HINT)
        return found

    @staticmethod
    def _target(raw: str, context: ToolContext) -> tuple[str, str]:
        """返回（交给 ffprobe 的路径/URL, 展示用的名字）。"""
        text = raw.strip()
        if not text:
            raise ToolError("path 不能为空")
        if URL_PATTERN.match(text):
            return text, text
        path = context.resolve_path(text)
        if not path.exists():
            raise ToolError(f"文件不存在：{text}")
        if path.is_dir():
            raise ToolError(f"{text} 是目录，不是媒体文件")
        return str(path), str(context.display_path(path))

    async def _run_json(self, args: list[str]) -> dict[str, Any]:
        # run_process 按模块全局名在调用时查找，测试可以 monkeypatch 替换
        code, stdout, stderr = await run_process([self.executable(), *args], self.timeout)
        error = stderr.decode("utf-8", errors="replace").strip()
        if code != 0:
            raise ToolError(f"ffprobe 失败（退出码 {code}）：{error[-2000:] or '无输出'}")
        try:
            data = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            raise ToolError(f"无法解析 ffprobe 输出：{exc}") from exc
        if not isinstance(data, dict):
            raise ToolError("ffprobe 输出不是 JSON 对象")
        return data

    async def probe(self, args: MediaProbeArgs, context: ToolContext) -> str:
        target, name = self._target(args.path, context)
        data = await self._run_json(
            ["-v", "error", "-show_streams", "-show_format", "-of", "json", target]
        )
        if not data.get("streams") and not data.get("format"):
            raise ToolError(f"ffprobe 没有识别出任何流：{name}")
        return analysis.summarize_probe(data, source=name)

    async def frames(self, args: MediaFramesArgs, context: ToolContext) -> str:
        if not STREAM_PATTERN.match(args.stream):
            raise ToolError(f"流说明符不合法：{args.stream!r}，例如 v:0、a:0、1")
        if args.read_intervals is not None and not READ_INTERVALS_PATTERN.match(
            args.read_intervals
        ):
            raise ToolError(f"read_intervals 不合法：{args.read_intervals!r}，例如 '30%+10'")
        target, name = self._target(args.path, context)
        if args.mode == "frames":
            entries = (
                "frame=key_frame,pts,pkt_dts,best_effort_timestamp,duration,pkt_duration,"
                "pict_type,pkt_size"
            )
            slack = REORDER_SLACK
        else:
            entries = "packet=pts,dts,duration,flags,size"
            slack = 0
        intervals = args.read_intervals or f"%+#{args.max_frames + slack}"
        data = await self._run_json(
            [
                "-v", "error",
                "-select_streams", args.stream,
                "-show_entries", f"stream=index,codec_type,codec_name,time_base:{entries}",
                "-read_intervals", intervals,
                "-of", "json=c=1",
                target,
            ]
        )  # fmt: skip
        streams = data.get("streams") or []
        if not streams:
            raise ToolError(f"{name} 里没有匹配 {args.stream} 的流")
        stream = streams[0]
        records = data.get("frames" if args.mode == "frames" else "packets") or []
        truncated = len(records) > args.max_frames
        records = records[: args.max_frames]
        if args.mode == "frames":
            samples = analysis.samples_from_frames(records)
        else:
            samples = analysis.samples_from_packets(records)
        time_base = analysis.parse_rational(stream.get("time_base"))
        report = analysis.analyze(samples, time_base, mode=args.mode)
        header = (
            f"{name} 流 #{stream.get('index', '?')} {stream.get('codec_type', '?')} "
            f"{stream.get('codec_name', '?')}（{args.mode}，"
            f"读取范围 {args.read_intervals or '从头开始'}）"
        )
        text = analysis.format_report(report, header=header)
        if truncated or (args.read_intervals is None and len(records) == args.max_frames):
            text += (
                f"\n注意：只分析了前 {args.max_frames} 个；需要更多用 max_frames 或 read_intervals"
            )
        return text


def build_media_tools(
    ffprobe: str = DEFAULT_FFPROBE, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> tuple[Tool, ...]:
    """media 插件贡献的两个只读工具。"""
    media = MediaTools(ffprobe, timeout)
    return (
        Tool(
            name="media_probe",
            description=(
                "用 ffprobe 查看媒体文件或流（URL）的摘要：容器、时长、总码率、大小；每路流的编码/"
                "profile/level、分辨率、像素格式、色彩空间、r_frame_rate 与 avg_frame_rate"
                "（不一致时提示 VFR）、time_base、start_pts、码率、帧数；"
                "音频采样率/声道布局/采样格式；"
                "音视频起始时间差。比直接读 ffprobe JSON 省 token。只读。"
            ),
            args_model=MediaProbeArgs,
            handler=media.probe,
            read_only=True,
        ),
        Tool(
            name="media_frames",
            description=(
                "用 ffprobe 逐帧（mode=frames）或逐包（mode=packets，快）分析一路流："
                "帧数、关键帧数、GOP 长度分布、PTS/DTS 跳变（> 2 倍中位间隔，疑似丢帧）、"
                "回退、重复、缺失时间戳、帧间隔抖动，输出统计和最多 30 个异常区间（tick 与秒）。"
                "大文件用 read_intervals 限定范围。只读。"
            ),
            args_model=MediaFramesArgs,
            handler=media.frames,
            read_only=True,
        ),
    )


class MediaPlugin:
    """内置插件 media：启用后注册 media_probe / media_frames。"""

    name = "media"
    description = "音视频分析工具 media_probe / media_frames（依赖 ffprobe）"

    def activate(self, ctx: PluginContext) -> PluginContribution:
        ctx.reject_unknown({"ffprobe", "timeout"})
        ffprobe = ctx.option("ffprobe", str, DEFAULT_FFPROBE)
        timeout = ctx.option("timeout", float, DEFAULT_TIMEOUT_SECONDS)
        assert isinstance(ffprobe, str) and isinstance(timeout, float)
        if timeout <= 0:
            raise PluginError("plugins.media 的 timeout 必须大于 0")
        found = _which(ffprobe)
        status = (
            f"ffprobe：{found}" if found else f"ffprobe：未找到 {ffprobe}（工具调用时会提示安装）"
        )
        return PluginContribution(
            tools=build_media_tools(ffprobe, timeout),
            prompt_notes=(PROMPT_NOTE,),
            summary=(status,),
        )
