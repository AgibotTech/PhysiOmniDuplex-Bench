"""ffmpeg / ffprobe 的最小封装：探测、解码成 PCM、渲染波形视频、人声合成的视频化封装。

**为什么放在 `core/media/` 而不是能力目录里**：这里只有"怎么调 ffmpeg"这一件事，不含任何
一个评测口径。`agibot/workflows/multimodal_benchmark/harness/media.py` 已经有一套更重的实现
（切段、抽帧、多声道混音、亮度探测），但它绑定在那条 workflow 的 `Clip` 形态上；FDB 这条线
要的是"从一个 wav 出发、按给定时间点合成一条 mp4"，输入输出都更简单，复用不了那一套。

**纪律**（与 `harness/media.py` 同源）：`ffmpeg` / `ffprobe` 缺失时直接抛错，不降级。
静默产出一个 0 字节的 mp4 或空 PCM 是最坏的失败——下游会把它当成"这段音频本来就是空的"。
"""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SAMPLE_RATE = 16000


class MediaToolError(RuntimeError):
    """ffmpeg / ffprobe 不可用，或素材读不出来。"""


def require(binary):
    if shutil.which(binary) is None:
        raise MediaToolError(f"需要 {binary} 但未安装（本仓库不负责安装）")


@dataclass(frozen=True)
class Probe:
    duration: float
    sample_rate: int
    channels: int
    codec: str
    has_audio: bool
    has_video: bool
    #: 视频流原生帧率（没有视频轨时为 0）。**不是推帧用的帧率**——推多少 fps 是测试时的选择，
    #: 这里只记录素材本来的节奏，用来核对"帧数 ÷ 时长"对不对得上。
    video_fps: float = 0.0


def probe(path):
    """`ffprobe -show_streams` → `Probe`。不猜：读不出来就抛。"""
    require("ffprobe")
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,sample_rate,channels,r_frame_rate:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise MediaToolError(f"ffprobe 读不出 {path}：{result.stderr.strip()[:300]}")
    payload = json.loads(result.stdout or "{}")
    streams = payload.get("streams") or []
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    duration = float((payload.get("format") or {}).get("duration") or 0.0)
    return Probe(
        duration=round(duration, 3),
        sample_rate=int(audio.get("sample_rate") or 0) if audio else 0,
        channels=int(audio.get("channels") or 0) if audio else 0,
        codec=(audio or video or {}).get("codec_name") or "",
        has_audio=audio is not None,
        has_video=video is not None,
        video_fps=_parse_rate((video or {}).get("r_frame_rate")),
    )


def _parse_rate(value):
    """`"30/1"` → 30.0。读不出来记 0（不是猜一个默认值）。"""
    try:
        numerator, _, denominator = str(value or "").partition("/")
        return round(float(numerator) / float(denominator or 1), 3)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def decode_pcm16(source, dest, *, sample_rate=SAMPLE_RATE, channels=1, start=None, duration=None):
    """把任意音频（或视频里的音轨）解码成裸 PCM16 单声道，写在 `dest`。

    FDB 数据里同时有 `pcm_s16le` 与 `pcm_f32le`（`ffprobe` 实测），Python 的 `wave` 模块读不了
    后者（`wave.Error: unknown format: 3`），所以这里一律经 ffmpeg 过一道——顺带把采样率统一到
    `sample_rate`，`vad.py` 与指标计算都只认这一个规格。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    command = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None:
        command += ["-ss", f"{float(start):.3f}"]
    command += ["-i", str(source)]
    if duration is not None:
        command += ["-t", f"{float(duration):.3f}"]
    command += ["-vn", "-ac", str(channels), "-ar", str(sample_rate), "-f", "s16le", str(dest)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise MediaToolError(
            f"ffmpeg 解码失败 {source}：{(result.stderr or '').strip()[:400]}"
        )
    return dest


def concat_wavs(sources, dest):
    """把若干同规格 wav 顺序拼成一条（`concat` 分离器，不重编码）。PCM 非空即成功。"""
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    listing = dest.with_suffix(dest.suffix + ".txt")
    listing.write_text("".join(f"file '{Path(source).resolve()}'\n" for source in sources),
                       encoding="utf-8")
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", str(listing), "-c", "copy", str(dest)],
        capture_output=True, text=True, check=False,
    )
    listing.unlink(missing_ok=True)
    if result.returncode != 0 or not dest.exists():
        raise MediaToolError(f"ffmpeg 拼接失败：{(result.stderr or '').strip()[:400]}")
    return dest


#: 波形视频的默认画布：窄而高，一眼能看出"谁在说、什么时候在说"，且文件很小。
WAVEFORM_SIZE = (640, 200)
WAVEFORM_FPS = 10


def render_track_video(audio, dest, *, size=WAVEFORM_SIZE, fps=WAVEFORM_FPS, color="#38bdf8",
                       background="#0b1220", title=None, markers=None, label=None):
    """把一条音轨渲染成"波形 + 时间标记"的 mp4：**纯音频 → 视频的入口**。

    参数
    ----
    audio
        源音频路径（wav / mp3 / 任意 ffmpeg 能读的）。
    dest
        输出 mp4 路径。
    markers
        `[(start_s, end_s, color), ...]`：在波形上叠色块，用来标"标注事件"（暂停点、打断点、
        重叠区间）。判据不改，只是把真值画出来，人一眼能看出模型有没有在正确的位置做正确的事。
    label
        `[(text, start_s, end_s, color), ...]`：在底部叠一行文字（例如 `USER` / `MODEL`）。
        不传就不画文字——`drawtext` 依赖字体文件，缺字体时 ffmpeg 会直接失败，所以默认关闭。

    这一层刻意只做"看得见"：波形高度 = 能量，颜色块 = 事件窗口，没有帧级的画面理解成本。
    后续接真实视频素材时，把 `input_audio` 换成 `input_video` 即可，上层判据完全不用改。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    width, height = size
    filters = [
        f"[0:a]showwaves=s={width}x{height - (24 if label else 0)}:mode=cline:rate={fps}"
        f":colors={color}[wave]",
        f"color=c={background}:s={width}x{height}:r={fps}[bg]",
        "[bg][wave]overlay=0:0:shortest=1[composed]",
    ]
    stage = "composed"
    for index, (start, end, marker_color) in enumerate(markers or ()):
        filters.append(
            f"[{stage}]drawbox=x=0:y=0:w={width}:h=6:color={marker_color}@0.85:t=fill"
            f":enable='between(t,{start:.3f},{end:.3f})'[mark{index}]"
        )
        stage = f"mark{index}"
    for index, (text, start, end, text_color) in enumerate(label or ()):
        safe = text.replace(":", "\\:").replace("'", "")
        filters.append(
            f"[{stage}]drawtext=text='{safe}':x=8:y=h-22:fontsize=16:fontcolor={text_color}"
            f":enable='between(t,{start:.3f},{end:.3f})'[txt{index}]"
        )
        stage = f"txt{index}"
    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(audio),
               "-filter_complex", ";".join(filters), "-map", f"[{stage}]",
               "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
               "-r", str(fps), str(dest)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0 or not dest.exists():
        raise MediaToolError(f"ffmpeg 渲染波形视频失败：{(result.stderr or '').strip()[:500]}")
    return dest


def mux_audio(video, audio, dest):
    """把一条音轨贴回一段视频（波形视频默认无音轨）。`-shortest` 保证音画同长。"""
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-i", str(audio),
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
         "-shortest", str(dest)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0 or not dest.exists():
        raise MediaToolError(f"ffmpeg 合并音轨失败：{(result.stderr or '').strip()[:400]}")
    return dest


def mix_audio(first, second, dest):
    """两条音轨并成一条（`amix`），用来听"两边同时说话"的效果。

    双轨波形只能看出重叠，听不出重叠——`amix` 把用户轨与模型轨叠在一起，播放时抢话、抢半句、
    模型盖过用户全都听得见。两轨不等长时 `duration=longest`，短的那条尾部留静音。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(first), "-i", str(second),
         "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=longest:normalize=0[a]",
         "-map", "[a]", "-c:a", "pcm_s16le", str(dest)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0 or not dest.exists():
        raise MediaToolError(f"ffmpeg 混合音轨失败：{(result.stderr or '').strip()[:400]}")
    return dest


def stack_tracks(top_video, bottom_video, dest):
    """把两条波形视频上下叠成一条（用户轨在上、模型轨在下）。

    这是"双轨对话"最省事的可视化：两行波形 + 同一时间轴，一眼看出重叠、抢话、沉默。
    两段时长不等时用 `-shortest`，与 FDB orchestrator 的 `amerge` 取较短者同一条纪律。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(top_video), "-i", str(bottom_video),
         "-filter_complex", "[0:v]scale=iw:ih[a];[1:v]scale=iw:ih[b];[a][b]vstack=inputs=2[v]",
         "-map", "[v]", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-shortest", str(dest)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0 or not dest.exists():
        raise MediaToolError(f"ffmpeg 叠加双轨失败：{(result.stderr or '').strip()[:400]}")
    return dest
