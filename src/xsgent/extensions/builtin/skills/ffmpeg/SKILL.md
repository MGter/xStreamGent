---
name: ffmpeg
description: 编写或排查 FFmpeg/ffprobe 命令时使用：滤镜图、x264/x265 码控与 GOP、NVENC/VAAPI/QSV 硬件加速、HLS/DASH 切片、音画不同步与花屏排查、读懂 ffprobe 输出。
---

# FFmpeg 实战手册

## 0. 先测量，再动手

- 看文件/流参数用 `media_probe`（容器、编码、profile/level、分辨率、r_frame_rate 与
  avg_frame_rate、色彩、time_base、start_pts、音视频起始差），不要自己跑 ffprobe 再读整段 JSON。
- 看 GOP、时间戳跳变/回退/重复、帧间隔抖动用 `media_frames`（大文件先 `mode="packets"`，
  或 `read_intervals="30%+10"` 只看 30 秒起的 10 秒）。
- 时间换算用 `calculate`：`pts_to_seconds(pts, "1/90000")`、`seconds_to_pts`、
  `rescale(v, "1/90000", "1/1000")`（= av_rescale_q）、`timecode("01:00:00;00", 29.97)`、
  `to_timecode`、`bitrate(字节, 秒)` / `filesize(bit/s, 秒)` / `duration(字节, bit/s)`。
  不要心算 29.97、90kHz、1001 一类的数。
- 改命令前先用 `-t 10`（或 `-frames:v 100`）跑短样本验证，再跑全量。
- 日志：`-v warning -stats` 或 `-loglevel level+info`；排查时 `-report` 生成完整日志文件。

## 1. 命令结构与常见坑

```
ffmpeg [全局选项] {[输入选项] -i 输入}... {[输出选项] 输出}...
```

- 选项作用于**紧随其后的**输入/输出：`-ss` 放在 `-i` 前是输入定位（快，按关键帧，
  配合转码时仍帧精确），放在 `-i` 后是解码后丢弃（慢但绝对精确）。`-c copy` 时
  输入 `-ss` 只能落在关键帧，开头可能花屏/黑屏。
- 流选择：`-map 0:v:0 -map 0:a:0`；可选流加 `?`（`-map 0:s?`）；排除用 `-map -0:d`。
  一旦写了 `-map`，自动选流失效，全部要显式写。
- 流说明符：`-c:v`、`-c:a:1`、`-b:v:0`、`-metadata:s:a:0 language=chi`。
- `-c copy` 不能和滤镜同时用于同一路流；滤镜一定要重新编码。
- `-y` 覆盖输出，脚本里加 `-nostdin` 防止 ffmpeg 抢 stdin。
- `-shortest` 在有滤镜/复用缓冲时可能多出一点，精确截断用 `-t`。

## 2. 滤镜图

语法：`-vf` / `-af` 是单输入单输出的简单链；多输入/多输出用 `-filter_complex`。

```
[输入标签]滤镜=参数1=值:参数2=值,下一个滤镜[输出标签];[另一条链]...
```

- `,` 串联同一条链，`;` 分隔不同链，`[0:v]` 引用第 0 个输入的视频，自定义标签如 `[bg]`。
- 参数值里有 `:` `,` `'` 时用 `\` 转义或整体加单引号；shell 里再套一层双引号。
- 表达式变量：`iw/ih`（输入宽高）、`ow/oh`、`t`（秒）、`n`（帧号）、`main_w/overlay_w` 等。
- 复杂滤镜图写到文件：`-filter_complex_script graph.txt`（FFmpeg 7 起 `-/filter_complex graph.txt`）。

### 常用配方

```bash
# 等比缩放到宽 1280，高自动且为偶数（编码器要求 4:2:0 偶数尺寸）
-vf "scale=1280:-2"
# 高质量缩放算法；同时转 8bit 4:2:0
-vf "scale=1920:1080:flags=lanczos,format=yuv420p"
# 适配 1920x1080 加黑边（letterbox），保持宽高比
-vf "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1"
# 填满后裁剪（不留黑边）
-vf "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080"
# 裁剪中心 640x360
-vf "crop=640:360:(iw-640)/2:(ih-360)/2"
# 右上角叠加台标，边距 20
-filter_complex "[0:v][1:v]overlay=main_w-overlay_w-20:20[v]" -map "[v]" -map 0:a?
# 画中画：第二路缩到 1/4 放右下角，按最长输入结束
-filter_complex "[1:v]scale=iw/4:-2[pip];[0:v][pip]overlay=W-w-10:H-h-10:shortest=0[v]"
# 拼接（参数必须一致：分辨率、SAR、像素格式、采样率、声道布局）
-filter_complex "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]" -map "[v]" -map "[a]"
# 固定帧率（重复/丢帧补齐）；改变播放速度
-vf "fps=25"
-vf "setpts=0.5*PTS" -af "atempo=2.0"          # 2 倍速；atempo 单级范围 0.5–100
-af "atempo=0.5,atempo=0.5"                       # 0.25 倍速要串联
# 时间戳从 0 开始（拼接、截取后常用）
-vf "setpts=PTS-STARTPTS" -af "asetpts=PTS-STARTPTS"
# 混音（normalize=0 避免各路被除以路数而变小，FFmpeg ≥ 4.4）
-filter_complex "[0:a][1:a]amix=inputs=2:duration=longest:normalize=0[a]"
# 响度标准化（EBU R128）：先测量再二次校正最准
-af "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json" -f null -
-af "loudnorm=I=-16:TP=-1.5:LRA=11:measured_I=..:measured_TP=..:measured_LRA=..:measured_thresh=..:offset=..:linear=true"
# 去隔行
-vf "bwdif=mode=send_field:parity=auto:deint=all"    # 或 yadif
# 字幕烧录
-vf "subtitles=sub.srt:force_style='FontName=Noto Sans CJK SC,FontSize=24'"
# 抽帧：每秒 1 张缩略图 / 只取关键帧
-vf "fps=1,scale=320:-2" thumb_%04d.jpg
-skip_frame nokey -i in.mp4 -vsync vfr key_%04d.png
```

## 3. 编码参数取舍（x264 / x265）

### 码控

| 场景 | 选择 | 示例 |
|---|---|---|
| 存档、离线转码、质量优先 | CRF（恒定质量） | `-c:v libx264 -crf 20 -preset slow` |
| 直播推流、带宽受限 | CBR 或带 VBV 的 capped CRF | `-b:v 4M -maxrate 4M -bufsize 8M` |
| 点播多码率（ABR 阶梯） | capped CRF 或 2-pass VBR | `-crf 23 -maxrate 5M -bufsize 10M` |
| 需要精确文件大小 | 2-pass ABR | `-pass 1 -an -f null /dev/null` 后 `-pass 2` |

- CRF：x264 默认 23，视觉无损约 18；x265 默认 28，大致对应 x264 的 CRF+5~6。
  CRF 每 ±6 码率约减半/翻倍。
- VBV：`-maxrate` 是峰值，`-bufsize` 是解码缓冲，通常 1–2 倍 maxrate；直播 CBR
  用 `-b:v = -maxrate`、`-bufsize` 取 1–2 秒码率。x264 严格 CBR 需 `-x264-params nal-hrd=cbr`
  （TS 输出才有意义）。
- 码率/大小换算用 `calculate`：`filesize(4_000_000, 600)` 字节、`bitrate(size, seconds)`。

### preset / tune / profile / level

- preset：越慢压缩越好，`ultrafast…veryslow`；直播常用 `veryfast`/`faster`，
  点播 `slow`/`medium`。先选 preset 满足速度，再调 CRF 满足质量。
- tune：`film`、`animation`、`grain`、`stillimage`、`zerolatency`（实时/低延迟：关闭
  B 帧前瞻与帧级多线程）、`fastdecode`。
- profile/level 决定兼容性：`-profile:v high -level:v 4.1`；老设备 `main`/`baseline`
  （baseline 无 B 帧、无 CABAC）。10bit 需 `high10`/`main10` 且 `-pix_fmt yuv420p10le`。
  浏览器/移动端务必 `-pix_fmt yuv420p`（否则可能出 4:4:4 / High 4:4:4 Predictive，很多播放器不支持）。
- level 与分辨率/帧率/码率有上限关系；level 设太低编码器会报错或自动降参数。

### GOP / 关键帧 / B 帧

- `-g N`：最大 GOP 长度（帧）。直播/HLS 常用 2 秒：`-g 2*fps`，并且
  `-keyint_min N -sc_threshold 0`（关闭场景切换插 I 帧）保证固定间隔、各码率对齐。
  x265 对应 `-x265-params keyint=60:min-keyint=60:scenecut=0`。
- 按时间强制关键帧（帧率不整时更稳）：`-force_key_frames "expr:gte(t,n_forced*2)"`。
- 开放 GOP（x264 默认关闭，x265 默认开启 `open-gop`）会让 GOP 开头的 B 帧引用上一个 GOP，
  切片/拼接要关闭：`-x265-params open-gop=0`。
- B 帧：`-bf 3` 提高压缩率但增加延迟、引入 PTS ≠ DTS；低延迟/实时互动 `-bf 0`。
  有 B 帧时 DTS 会从负数开始（如 -2 帧），这是正常的。
- 验证：`media_frames` 看 GOP 分布是否单一（例如 `60×N`），关键帧是否落在切片边界。

### 音频

- AAC：`-c:a aac -b:a 128k`（立体声）；更好用 `libfdk_aac`（需自行编译）。
- 采样率统一 `-ar 48000`，声道 `-ac 2`；Opus 只支持 48k 等固定采样率。

## 4. 硬件加速

原则：解码、滤镜、编码尽量都在 GPU 内存里（`-hwaccel_output_format`），避免来回拷贝；
用 `-init_hw_device` + `-filter_hw_device` 显式指定设备；先用 `ffmpeg -hide_banner -encoders | grep nvenc`
/ `-hwaccels` 确认支持。

### NVIDIA NVENC / NVDEC

```bash
ffmpeg -hwaccel cuda -hwaccel_output_format cuda -i in.mp4 \
  -vf "scale_cuda=1280:720" \
  -c:v h264_nvenc -preset p5 -tune hq -rc vbr -cq 23 -b:v 0 -maxrate 6M -bufsize 12M \
  -g 60 -bf 3 -c:a copy out.mp4
```

- preset `p1`（最快）–`p7`（最好）；`-tune ll/ull` 低延迟；恒定质量用 `-rc vbr -cq N -b:v 0`，
  CBR 用 `-rc cbr -b:v 4M`。
- 坑：消费级显卡有并发会话上限；`scale_cuda` 不支持某些像素格式转换（需 `scale_npp`
  或下载到 CPU：`hwdownload,format=nv12`）；10bit 输出用 `-pix_fmt p010le`、`hevc_nvenc -profile:v main10`；
  驱动版本过旧会报 `No capable devices found` / `OpenEncodeSessionEx failed`。

### VAAPI（Intel/AMD on Linux）

```bash
ffmpeg -vaapi_device /dev/dri/renderD128 -hwaccel vaapi -hwaccel_output_format vaapi \
  -i in.mp4 -vf "scale_vaapi=w=1280:h=720:format=nv12" \
  -c:v h264_vaapi -qp 23 -g 60 out.mp4
# 软件解码 + 硬件编码
ffmpeg -vaapi_device /dev/dri/renderD128 -i in.mp4 -vf "format=nv12,hwupload" -c:v hevc_vaapi -b:v 3M out.mp4
```

- 坑：进程用户需在 `render`/`video` 组；`vainfo` 检查驱动（Intel 新卡用 `iHD`，
  `LIBVA_DRIVER_NAME=iHD`）；VAAPI 编码器对 B 帧、码控模式支持因驱动而异（`-rc_mode CBR/VBR/CQP`）。

### Intel QSV

```bash
ffmpeg -hwaccel qsv -hwaccel_output_format qsv -c:v h264_qsv -i in.mp4 \
  -vf "scale_qsv=w=1280:h=720" -c:v h264_qsv -preset medium -global_quality 23 -look_ahead 1 out.mp4
```

- 坑：QSV 解码要显式写 `-c:v h264_qsv` 在 `-i` 之前；新版用 oneVPL（`libvpl`）；
  容器/Docker 里要映射 `/dev/dri`；`-global_quality` 是 ICQ 质量模式。

### 硬件编码通用注意

- 同码率下硬件编码质量一般不如 x264 slow；需要质量时提高码率或用 `-preset` 慢档。
- 多路并发时瓶颈常在解码或 CPU 侧滤镜，`nvidia-smi dmon` / `intel_gpu_top` 观察占用。
- 输出给浏览器同样要 `yuv420p`/`nv12` 8bit、合适的 profile。

## 5. HLS / DASH 切片

```bash
# 单码率 HLS（TS 分片，6 秒，点播）
ffmpeg -i in.mp4 -c:v libx264 -crf 21 -g 48 -keyint_min 48 -sc_threshold 0 \
  -c:a aac -b:a 128k -f hls -hls_time 6 -hls_playlist_type vod \
  -hls_segment_filename "seg_%05d.ts" index.m3u8

# fMP4 分片（CMAF，HEVC 必须用 fMP4）
-f hls -hls_segment_type fmp4 -hls_fmp4_init_filename init.mp4 -hls_time 4

# 多码率阶梯 + master playlist
ffmpeg -i in.mp4 -filter_complex "[0:v]split=2[v1][v2];[v1]scale=-2:1080[v1o];[v2]scale=-2:720[v2o]" \
  -map "[v1o]" -c:v:0 libx264 -b:v:0 5M -maxrate:v:0 5.5M -bufsize:v:0 10M \
  -map "[v2o]" -c:v:1 libx264 -b:v:1 3M -maxrate:v:1 3.3M -bufsize:v:1 6M \
  -map 0:a -map 0:a -c:a aac -b:a 128k \
  -g 48 -keyint_min 48 -sc_threshold 0 \
  -f hls -hls_time 4 -hls_playlist_type vod -master_pl_name master.m3u8 \
  -var_stream_map "v:0,a:0 v:1,a:1" -hls_segment_filename "v%v/seg_%05d.ts" "v%v/index.m3u8"

# 直播滚动窗口
-f hls -hls_time 2 -hls_list_size 6 -hls_flags delete_segments+independent_segments

# DASH
ffmpeg -i in.mp4 -map 0:v -map 0:a -c:v libx264 -g 48 -keyint_min 48 -sc_threshold 0 -c:a aac \
  -f dash -seg_duration 4 -use_template 1 -use_timeline 1 -adaptation_sets "id=0,streams=v id=1,streams=a" out.mpd
```

- 分片只能在关键帧处切：GOP 必须整除分片时长（2 秒 GOP + 4/6 秒分片），各码率 GOP 对齐，
  否则分片时长不均、切换码率时卡顿或花屏。
- `-hls_time` 是目标值，实际分片时长取决于关键帧位置；`media_frames` 检查关键帧间隔。
- `-c copy` 重切片时源 GOP 决定分片边界。

## 6. 音画不同步 / 花屏 / 卡顿排查清单

1. **测量**：`media_probe` 看每路 `start_pts`、音视频起始差、`r_frame_rate` 与
   `avg_frame_rate` 是否一致（不一致常是 VFR 或时间戳异常）；`media_frames` 分别看
   `v:0` 和 `a:0` 的跳变/回退/缺失区间与位置。
2. **时间戳不连续**（拼接、推流断线重连、TS 回绕 2^33/90kHz ≈ 26.5 小时）：
   - 输入加 `-fflags +genpts`（缺 PTS 时生成）、`+igndts`、`+discardcorrupt`；
   - 拼接后各路 `setpts=PTS-STARTPTS` / `asetpts=PTS-STARTPTS`；
   - `-copyts` 保留原始时间戳（多文件/直播对齐时用），配合 `-start_at_zero` 让输出从 0 起；
     不加 `-copyts` 时 ffmpeg 会把第一个时间戳减到 0；
   - `-avoid_negative_ts make_zero` 处理 B 帧导致的负 DTS（copy 到 MP4 时常见）。
3. **帧率/同步模式**：`-fps_mode`（旧名 `-vsync`）`cfr` 复制/丢帧凑恒定帧率，`vfr`
   保留原时间戳，`passthrough` 原样；VFR 源转 CFR 要显式 `-fps_mode cfr -r 30` 或 `fps=30` 滤镜。
4. **音频漂移**：`-af aresample=async=1000`（按时间戳拉伸/补静音，最多每秒 1000 样本）
   或 `aresample=async=1:first_pts=0`；采集设备时钟漂移也用它。
   整体偏移用 `-itsoffset 0.3 -i a.wav`（对该输入生效）或 `adelay=300|300`。
5. **花屏/绿屏**：
   - copy 截取起点不在关键帧 → 改为转码或把 `-ss` 对齐到关键帧（`media_frames` 找关键帧时间）；
   - 丢包（UDP/RTP/SRT）→ 日志里 `non-existing PPS`、`decode_slice_header error`、
     `concealing N errors`：调大接收缓冲 `?fifo_size=...&overrun_nonfatal=1`、
     `-rtsp_transport tcp`、SRT 增大 `latency`；
   - 开放 GOP 被切开、参考帧丢失 → 关闭 open-gop，分片在 IDR 处；
   - 像素格式/色彩不匹配（偏色、发灰）→ 检查 `color_range` tv/pc、`colorspace` 滤镜或
     `-color_primaries/-color_trc/-colorspace` 标注；硬件路径检查 `format=nv12`。
6. **卡顿**：GOP 太长 + 低码率 VBV 欠载、分片时长不均、推流端 `-re` 缺失（文件推流需 `-re`
   按原速读取）、编码速度 < 1x（看 `speed=`）。
7. **定位到具体时间**：把 `media_frames` 给出的 tick 用 `calculate` 的 `pts_to_seconds`
   换算，再用 `-ss <秒> -t 2` 截出该段复现。

## 7. 读懂 ffprobe 输出

- `time_base`：时间戳单位（TS 为 1/90000，ffmpeg 写 MP4 时把帧率不断乘 2 直到 ≥ 10000，如 30fps 为 1/15360、10fps 为 1/10240）；
  秒 = pts × time_base。
- `r_frame_rate`：能精确表示所有时间戳的最小帧率（“基础帧率”）；`avg_frame_rate`：
  总帧数 / 时长。两者不同 → 可能是 VFR、丢帧或时间戳不规整。29.97 实际是 30000/1001。
- `start_pts` / `start_time`：流的第一个时间戳；音视频差值就是起始偏移（MP4 里还可能有
  edit list，`-ignore_editlist 1` 查看原始值）。
- `has_b_frames`：重排序延迟（帧），>0 说明有 B 帧，DTS < PTS。
- `level`：H.264 为 level×10（41 = 4.1），HEVC 为 level×30（123 = 4.1）。
- `nb_frames`：容器头里记录的帧数（MP4 可靠，TS/MKV 常为空）；准确帧数用
  `media_frames` 或 `ffprobe -count_packets`。
- `bit_rate` 缺失时用 `bitrate(size, duration)` 估算。
- `sample_aspect_ratio` 不是 1:1 时显示尺寸 = 宽 × SAR；输出前常加 `setsar=1`。
- `-show_frames` 的 `key_frame=1` 是关键帧，`pict_type` I/P/B；`-show_packets` 的
  `flags` 含 `K` 为关键包，`D` 为丢弃，`C` 为损坏。

## 8. 交付前检查

- 输出文件再跑一次 `media_probe`：编码/profile/像素格式/分辨率/帧率/声道是否符合预期。
- 流媒体/切片输出跑 `media_frames` 确认 GOP 固定、无时间戳跳变。
- 命令写进脚本时：变量加引号、`-nostdin`、`-hide_banner -v warning -stats`，检查退出码。
