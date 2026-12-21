"""音视频确定性分析：纯函数，不调用 ffprobe，可以直接用合成数据测试。

- ``summarize_probe``：把 ``ffprobe -show_streams -show_format -of json`` 的结果压成简短摘要；
- ``samples_from_frames`` / ``samples_from_packets``：把 ``-show_entries frame=…/packet=…``
  的 JSON 记录转成统一的 ``Sample``；
- ``analyze``：帧数、关键帧、GOP 分布、时间戳跳变/回退/重复/缺失、帧间隔抖动；
- ``format_report``：给模型看的紧凑文本（统计 + 最多 N 个异常区间）。

时间一律用 ``Fraction`` 精确计算，只在输出时格式化成小数。
"""

from __future__ import annotations

import itertools  # 相邻关键帧配对
import statistics  # 中位数、标准差
from collections import Counter  # GOP / 帧间隔分布
from collections.abc import Iterable, Mapping, Sequence  # 类型标注
from dataclasses import dataclass, field  # 结果对象
from fractions import Fraction  # 精确时间
from typing import Any, Literal

Mode = Literal["frames", "packets"]

MAX_ANOMALIES_SHOWN = 30  # 输出里最多列出多少个异常区间
GAP_FACTOR = 2  # 相邻时间戳差 > GAP_FACTOR × 中位数 视为跳变（疑似丢帧）


# ---- 通用小工具 -------------------------------------------------------------


def parse_rational(value: object) -> Fraction | None:
    """解析 ffprobe 的分数字段（'1/90000'、'30000/1001'、'16:9'）；0/0、空值返回 None。"""
    if value is None:
        return None
    text = str(value).strip().replace(":", "/")
    if not text or text in {"N/A", "0/0"}:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None


def _int(value: object) -> int | None:
    """ffprobe 的数字字段有时是字符串（"nb_frames": "10"），'N/A' 视为缺失。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _seconds(value: Fraction | float | None, digits: int = 6) -> str:
    if value is None:
        return "?"
    return f"{float(value):.{digits}f}"


def _rate(value: float | None) -> str:
    """码率：bit/s → 'xxx kb/s'。"""
    if value is None:
        return "?"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.3f} Mb/s"
    return f"{value / 1000:.1f} kb/s"


def _fps(value: Fraction | None) -> str:
    if value is None:
        return "?"
    if value.denominator == 1:
        return f"{value.numerator}"
    return f"{value}≈{float(value):.3f}"


def summarize_numbers(values: Sequence[float]) -> dict[str, float]:
    """min / max / mean / median / stdev（样本数 < 2 时 stdev 为 0）。"""
    if not values:
        return {}
    return {
        "min": min(values),
        "max": max(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "stdev": statistics.pstdev(values) if len(values) > 1 else 0.0,
    }


def top_counts(values: Iterable[int], n: int = 5) -> list[tuple[int, int]]:
    """出现最多的 n 个值：[(值, 次数)]；次数相同按值升序，结果稳定。"""
    counter = Counter(values)
    return sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:n]


# ---- media_probe 摘要 -------------------------------------------------------


def _level_text(codec: str | None, level: int | None) -> str | None:
    """level 的可读形式：H.264 为 level/10，HEVC/VVC 为 level/30。"""
    if level is None or level < 0:
        return None
    if codec == "h264":
        return f"{level} ({level / 10:g})"
    if codec in {"hevc", "vvc"}:
        return f"{level} ({level / 30:g})"
    return str(level)


def _video_line(stream: Mapping[str, Any]) -> list[str]:
    parts: list[str] = []
    width, height = _int(stream.get("width")), _int(stream.get("height"))
    if width and height:
        size = f"{width}x{height}"
        sar, dar = stream.get("sample_aspect_ratio"), stream.get("display_aspect_ratio")
        if sar and sar not in {"1:1", "0:1"}:
            size += f" SAR {sar} DAR {dar}"
        parts.append(size)
    if stream.get("pix_fmt"):
        parts.append(str(stream["pix_fmt"]))
    color = [
        str(stream.get(key) or "?") for key in ("color_space", "color_transfer", "color_primaries")
    ]
    if any(c != "?" for c in color):
        text = "色彩 " + "/".join(color)
        if stream.get("color_range"):
            text += f" range {stream['color_range']}"
        parts.append(text)
    if stream.get("field_order") and stream["field_order"] not in {"progressive", "unknown"}:
        parts.append(f"场序 {stream['field_order']}")
    r_rate = parse_rational(stream.get("r_frame_rate"))
    avg_rate = parse_rational(stream.get("avg_frame_rate"))
    parts.append(f"r_frame_rate {_fps(r_rate)} / avg_frame_rate {_fps(avg_rate)}")
    has_b = _int(stream.get("has_b_frames"))
    if has_b:
        parts.append(f"has_b_frames {has_b}")
    return parts


def _audio_line(stream: Mapping[str, Any]) -> list[str]:
    parts: list[str] = []
    if stream.get("sample_rate"):
        parts.append(f"{stream['sample_rate']} Hz")
    channels = _int(stream.get("channels"))
    if channels is not None:
        layout = stream.get("channel_layout")
        parts.append(f"{channels} ch" + (f" {layout}" if layout else ""))
    if stream.get("sample_fmt"):
        parts.append(str(stream["sample_fmt"]))
    return parts


def _start_time(stream: Mapping[str, Any]) -> Fraction | None:
    """优先用 start_pts × time_base 精确计算，其次用 start_time 字符串。"""
    start_pts = _int(stream.get("start_pts"))
    time_base = parse_rational(stream.get("time_base"))
    if start_pts is not None and time_base is not None:
        return start_pts * time_base
    value = stream.get("start_time")
    if value in (None, "N/A"):
        return None
    try:
        return Fraction(str(value))
    except ValueError:
        return None


def summarize_probe(data: Mapping[str, Any], *, source: str = "") -> str:
    """把 ffprobe 的 JSON（streams + format）压成几行可读摘要。"""
    fmt: Mapping[str, Any] = data.get("format") or {}
    streams: list[Mapping[str, Any]] = list(data.get("streams") or [])
    lines: list[str] = []
    head = source or "媒体"
    name = fmt.get("format_name") or "?"
    long_name = fmt.get("format_long_name")
    container = f"{name}（{long_name}）" if long_name else str(name)
    size = _int(fmt.get("size"))
    bits = [
        f"容器 {container}",
        f"时长 {_seconds(_float(fmt.get('duration')))} s",
        f"总码率 {_rate(_float(fmt.get('bit_rate')))}",
    ]
    if size is not None:
        bits.append(f"大小 {size} 字节")
    start = _float(fmt.get("start_time"))
    if start is not None:
        bits.append(f"start_time {start:.6f} s")
    bits.append(f"{len(streams)} 路流")
    lines.append(f"{head}：" + "，".join(bits))

    warnings: list[str] = []
    for stream in streams:
        kind = str(stream.get("codec_type") or "?")
        codec = stream.get("codec_name")
        title = f"#{stream.get('index', '?')} {kind} {codec or '?'}"
        if stream.get("profile") and stream["profile"] != "unknown":
            title += f" ({stream['profile']})"
        level = _level_text(codec, _int(stream.get("level")))
        if level and kind == "video":
            title += f" level {level}"
        parts: list[str] = []
        if kind == "video":
            parts.extend(_video_line(stream))
            r_rate = parse_rational(stream.get("r_frame_rate"))
            avg_rate = parse_rational(stream.get("avg_frame_rate"))
            if r_rate and avg_rate and r_rate != avg_rate:
                warnings.append(
                    f"#{stream.get('index')} r_frame_rate {r_rate} ≠ avg_frame_rate {avg_rate}："
                    "可能是可变帧率（VFR）或时间戳不规整，用 media_frames 检查帧间隔"
                )
        elif kind == "audio":
            parts.extend(_audio_line(stream))
        time_base = stream.get("time_base")
        if time_base:
            parts.append(f"time_base {time_base}")
        start_pts = _int(stream.get("start_pts"))
        start_time = _start_time(stream)
        if start_pts is not None or start_time is not None:
            parts.append(
                f"start_pts {start_pts if start_pts is not None else '?'}"
                f" ({_seconds(start_time)} s)"
            )
        duration = _float(stream.get("duration"))
        if duration is not None:
            parts.append(f"时长 {duration:.6f} s")
        bit_rate = _float(stream.get("bit_rate"))
        if bit_rate is not None:
            parts.append(f"码率 {_rate(bit_rate)}")
        nb_frames = _int(stream.get("nb_frames"))
        if nb_frames is not None:
            parts.append(f"nb_frames {nb_frames}")
        language = (stream.get("tags") or {}).get("language")
        if language and language != "und":
            parts.append(f"语言 {language}")
        lines.append(title + ("：" + "，".join(parts) if parts else ""))

    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is not None and audio is not None:
        v_start, a_start = _start_time(video), _start_time(audio)
        if v_start is not None and a_start is not None:
            diff = v_start - a_start
            lines.append(
                f"音视频起始差：视频 #{video.get('index')} − 音频 #{audio.get('index')} = "
                f"{float(diff) * 1000:+.3f} ms"
            )
    lines.extend(f"注意：{w}" for w in warnings)
    return "\n".join(lines)


# ---- media_frames 分析 ------------------------------------------------------


@dataclass(frozen=True)
class Sample:
    """一帧或一个包的时间信息（单位：stream time_base 的 tick）。"""

    pts: int | None
    dts: int | None = None
    duration: int | None = None
    key: bool = False
    size: int | None = None
    pict_type: str | None = None


def samples_from_frames(frames: Iterable[Mapping[str, Any]]) -> list[Sample]:
    """``-show_entries frame=key_frame,pts,pkt_dts,best_effort_timestamp,duration,…``。"""
    result: list[Sample] = []
    for frame in frames:
        pts = _int(frame.get("pts"))
        if pts is None:
            pts = _int(frame.get("best_effort_timestamp"))
        duration = _int(frame.get("duration"))
        if duration is None:
            duration = _int(frame.get("pkt_duration"))
        result.append(
            Sample(
                pts=pts,
                dts=_int(frame.get("pkt_dts")),
                duration=duration,
                key=_int(frame.get("key_frame")) == 1,
                size=_int(frame.get("pkt_size")),
                pict_type=frame.get("pict_type"),
            )
        )
    return result


def samples_from_packets(packets: Iterable[Mapping[str, Any]]) -> list[Sample]:
    """``-show_entries packet=pts,dts,duration,flags,size``；flags 含 K 即关键帧。"""
    return [
        Sample(
            pts=_int(packet.get("pts")),
            dts=_int(packet.get("dts")),
            duration=_int(packet.get("duration")),
            key="K" in str(packet.get("flags") or ""),
            size=_int(packet.get("size")),
        )
        for packet in packets
    ]


@dataclass(frozen=True)
class Anomaly:
    """一个异常区间：kind ∈ gap / backward / duplicate / missing / pts_lt_dts。"""

    kind: str
    index: int  # 出问题的那一帧/包的序号（从 0 开始）
    start: int | None  # 区间起点时间戳（前一帧）
    end: int | None  # 区间终点时间戳（当前帧）
    detail: str = ""
    count: int = 1  # 缺失时间戳连续的条数


ANOMALY_LABELS = {
    "gap": "跳变/疑似丢帧",
    "backward": "时间戳回退",
    "duplicate": "重复时间戳",
    "missing": "缺失时间戳",
    "pts_lt_dts": "pts < dts",
}


@dataclass
class FrameReport:
    """``analyze`` 的结果。时间戳单位是 tick，``time_base`` 为 None 时只给 tick。"""

    mode: Mode
    count: int
    key_count: int
    time_base: Fraction | None
    first_ts: int | None = None
    last_ts: int | None = None
    gop_lengths: list[int] = field(default_factory=list)  # 完整 GOP 的帧数
    gop_durations: list[Fraction] = field(default_factory=list)  # 完整 GOP 的时长（秒）
    tail_gop: int = 0  # 最后一个关键帧之后（未闭合）的帧数
    leading: int = 0  # 第一个关键帧之前的帧数（开头不是关键帧）
    nominal_delta: int | None = None  # 相邻时间戳差的中位数（tick）
    deltas: list[int] = field(default_factory=list)  # 正常相邻差（不含异常）
    anomalies: list[Anomaly] = field(default_factory=list)
    pict_types: Counter[str] = field(default_factory=Counter)

    def seconds(self, ticks: int | None) -> Fraction | None:
        if ticks is None or self.time_base is None:
            return None
        return ticks * self.time_base

    def anomaly_counts(self) -> Counter[str]:
        counts: Counter[str] = Counter()
        for item in self.anomalies:
            counts[item.kind] += item.count
        return counts


def gop_lengths(keys: Sequence[bool]) -> tuple[list[int], int, int]:
    """按关键帧标记切 GOP：返回（完整 GOP 帧数列表、开头非关键帧数、末尾未闭合 GOP 帧数）。"""
    positions = [i for i, key in enumerate(keys) if key]
    if not positions:
        return [], len(keys), 0
    lengths = [b - a for a, b in itertools.pairwise(positions)]
    return lengths, positions[0], len(keys) - positions[-1]


def _timestamp_series(samples: Sequence[Sample], mode: Mode) -> list[int | None]:
    """frames 看 pts（展示顺序）；packets 看 dts（解码顺序，B 帧时 pts 本来就不单调）。"""
    if mode == "packets":
        return [s.dts if s.dts is not None else s.pts for s in samples]
    return [s.pts for s in samples]


def analyze(
    samples: Sequence[Sample], time_base: Fraction | None, *, mode: Mode = "frames"
) -> FrameReport:
    """确定性分析一条流的帧/包序列。"""
    report = FrameReport(
        mode=mode,
        count=len(samples),
        key_count=sum(1 for s in samples if s.key),
        time_base=time_base,
    )
    report.pict_types = Counter(s.pict_type for s in samples if s.pict_type)
    series = _timestamp_series(samples, mode)
    present = [ts for ts in series if ts is not None]
    if present:
        report.first_ts, report.last_ts = present[0], present[-1]

    # GOP：关键帧之间的帧数；帧数相同时再给出 GOP 时长
    lengths, report.leading, report.tail_gop = gop_lengths([s.key for s in samples])
    report.gop_lengths = lengths
    if time_base is not None:
        positions = [i for i, s in enumerate(samples) if s.key]
        for a, b in itertools.pairwise(positions):
            ta, tb = series[a], series[b]
            if ta is not None and tb is not None:
                report.gop_durations.append((tb - ta) * time_base)

    # 相邻时间戳差：先求“正常帧间隔”的中位数，再按它判定异常
    raw: list[tuple[int, int, int]] = []  # (序号, 前一个时间戳, 当前时间戳)
    previous: int | None = None
    missing_start: int | None = None
    for index, ts in enumerate(series):
        if ts is None:
            if missing_start is None:
                missing_start = index
            continue
        if missing_start is not None:
            report.anomalies.append(
                Anomaly(
                    kind="missing",
                    index=missing_start,
                    start=previous,
                    end=ts,
                    detail=f"第 {missing_start}–{index - 1} 个没有时间戳",
                    count=index - missing_start,
                )
            )
            missing_start = None
        if previous is not None:
            raw.append((index, previous, ts))
        previous = ts
    if missing_start is not None:
        report.anomalies.append(
            Anomaly(
                kind="missing",
                index=missing_start,
                start=previous,
                end=None,
                detail=f"第 {missing_start}–{len(series) - 1} 个没有时间戳",
                count=len(series) - missing_start,
            )
        )

    positive = [cur - prev for _, prev, cur in raw if cur > prev]
    nominal = int(statistics.median_low(positive)) if positive else None
    report.nominal_delta = nominal
    for index, prev, cur in raw:
        delta = cur - prev
        if delta < 0:
            report.anomalies.append(
                Anomaly("backward", index, prev, cur, detail=f"回退 {-delta} tick")
            )
        elif delta == 0:
            report.anomalies.append(Anomaly("duplicate", index, prev, cur))
        elif nominal is not None and delta > GAP_FACTOR * nominal:
            lost = round(delta / nominal) - 1
            report.anomalies.append(
                Anomaly("gap", index, prev, cur, detail=f"间隔 {delta} tick，约缺 {lost} 帧")
            )
        else:
            report.deltas.append(delta)

    if mode == "packets":
        for index, sample in enumerate(samples):
            if sample.pts is not None and sample.dts is not None and sample.pts < sample.dts:
                report.anomalies.append(
                    Anomaly(
                        "pts_lt_dts",
                        index,
                        sample.dts,
                        sample.pts,
                        detail=f"pts {sample.pts} < dts {sample.dts}",
                    )
                )
    report.anomalies.sort(key=lambda item: item.index)
    return report


def _ms(ticks: float, time_base: Fraction | None) -> str:
    if time_base is None:
        return f"{ticks:g} tick"
    return f"{ticks * float(time_base) * 1000:.3f} ms"


def _ts(report: FrameReport, ticks: int | None) -> str:
    if ticks is None:
        return "?"
    seconds = report.seconds(ticks)
    return f"{ticks}" + (f" ({_seconds(seconds)} s)" if seconds is not None else "")


def format_report(
    report: FrameReport,
    *,
    header: str = "",
    max_anomalies: int = MAX_ANOMALIES_SHOWN,
) -> str:
    """把分析结果写成紧凑文本：统计在前，异常区间在后（最多 max_anomalies 条）。"""
    unit = "帧" if report.mode == "frames" else "包"
    lines: list[str] = [header] if header else []
    tb = f"，time_base {report.time_base}" if report.time_base is not None else ""
    lines.append(f"共 {report.count} {unit}，关键帧 {report.key_count}{tb}")
    if report.count == 0:
        return "\n".join(lines)
    span = None
    if report.first_ts is not None and report.last_ts is not None:
        span = report.seconds(report.last_ts - report.first_ts)
    lines.append(
        f"首个时间戳 {_ts(report, report.first_ts)}，最后 {_ts(report, report.last_ts)}"
        + (f"，跨度 {_seconds(span)} s" if span is not None else "")
    )
    if report.pict_types:
        lines.append(
            "帧类型：" + "，".join(f"{k} {v}" for k, v in sorted(report.pict_types.items()))
        )

    # GOP
    if report.key_count == report.count and report.count > 1:
        lines.append("GOP：全部是关键帧（音频或全 I 帧）")
    elif report.gop_lengths:
        stats = summarize_numbers([float(n) for n in report.gop_lengths])
        dist = "，".join(f"{n}×{c}" for n, c in top_counts(report.gop_lengths))
        text = (
            f"GOP（{len(report.gop_lengths)} 个完整）："
            f"最小 {stats['min']:g}，最大 {stats['max']:g}，"
            f"平均 {stats['mean']:.2f} {unit}；分布 {dist}"
        )
        if report.gop_durations:
            secs = [float(d) for d in report.gop_durations]
            text += f"；时长 {min(secs):.3f}–{max(secs):.3f} s"
        lines.append(text)
    elif report.key_count == 1:
        lines.append("GOP：只有 1 个关键帧，没有完整 GOP（样本太短或超长 GOP）")
    else:
        lines.append("GOP：没有关键帧")
    if report.leading:
        lines.append(f"注意：开头 {report.leading} {unit}在第一个关键帧之前（不能独立解码）")
    if report.tail_gop and report.gop_lengths and report.key_count < report.count:
        lines.append(f"末尾未闭合 GOP：{report.tail_gop} {unit}")

    # 帧间隔
    if report.nominal_delta is not None and report.deltas:
        stats = summarize_numbers([float(d) for d in report.deltas])
        off = sum(1 for d in report.deltas if d != report.nominal_delta)
        dist = "，".join(f"{d}×{c}" for d, c in top_counts(report.deltas, 3))
        lines.append(
            f"{'PTS' if report.mode == 'frames' else 'DTS'} 间隔：中位 {report.nominal_delta} tick"
            f"（{_ms(report.nominal_delta, report.time_base)}），"
            f"范围 {_ms(stats['min'], report.time_base)}–{_ms(stats['max'], report.time_base)}，"
            f"标准差 {_ms(stats['stdev'], report.time_base)}；偏离中位 {off} 次；分布 {dist}"
        )

    counts = report.anomaly_counts()
    if not counts:
        lines.append("时间戳：未发现跳变、回退、重复或缺失")
        return "\n".join(lines)
    lines.append(
        "异常统计：" + "，".join(f"{ANOMALY_LABELS[k]} {v}" for k, v in sorted(counts.items()))
    )
    shown = report.anomalies[:max_anomalies]
    lines.append(f"异常区间（前 {len(shown)} / {len(report.anomalies)}，时间戳单位 tick）：")
    for item in shown:
        start_s, end_s = report.seconds(item.start), report.seconds(item.end)
        when = ""
        if start_s is not None or end_s is not None:
            when = f" [{_seconds(start_s)} → {_seconds(end_s)} s]"
        detail = f"：{item.detail}" if item.detail else ""
        lines.append(
            f"- #{item.index} {ANOMALY_LABELS[item.kind]} {item.start} → {item.end}{when}{detail}"
        )
    return "\n".join(lines)
