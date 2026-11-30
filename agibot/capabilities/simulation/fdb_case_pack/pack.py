"""把一段音轨或视频摊成 FDB 判据认的样本目录（确定性变换，零模型调用）。

**为什么需要这一层**：FDB 的判据（`duplex_event_eval`）只认
`<case_dir>/{input.wav, output.wav, annotation.json}` 这一种形状，而我们的素材有三种来源——
真实拍摄的 mp4、文生视频的成品、以及已经混好的 wav。差异全在"磁盘上长什么样"，
把它收敛一次之后，判据、被测系统推流、报告汇总一行都不用改。

**产物形状只有一个**：`case.json` 的字段就是 `full_duplex_bench` 读的那几个键
（见 `_case_payload`）。早期那条把官方 zip 摊成同一形状的路径已删除。

**保留 `input.mp4`、不当场抽帧**：推给多模 SUT 的帧率是**测试时的选择**（`--fps`），
不是素材的属性。在这里抽死帧，等于把帧率和这份数据绑死——想换 1 fps 重跑就得重建整个数据集，
而"帧数 ÷ 时长"还会与推流侧记的 fps 悄悄脱钩。所以这里只落一条**音画已对齐**的 mp4
（视频流直拷、音轨换成处理过的那条），抽帧留给推流侧按当次 `fps` 现做。
"""

import json
import shutil
import subprocess
from pathlib import Path

from agibot.core.duplex_annotation import context_text, event_index
from agibot.core.io_utils import dumps_json
from agibot.core.media.ffmpeg import probe, require
from agibot.runtime.task import BaseTask, TaskResult

#: 判据与推流都只认这一个规格（`full_duplex_bench` 的 SAMPLE_RATE 同值）。
SAMPLE_RATE = 16000
#: 本能力写出的标注版本号。**刻意不是 `v1.0` / `v1.5`**：那是官方 FDB 数据包的版本，
#: 写成一样的会被误认成官方发布的数据。
DATASET_VERSION = "v1"
#: 抽帧的缩放上限：**宽**不超过它，等比缩高、不放大（素材目前全是 1920×1080 横屏，
#: 换算出来即 1280×720）。2026-11-26 从 640 提到 1280：Gemini（官方建议 768×768）、
#: Qwen omni（建议 480p/720p）、豆包（"视频帧采集最佳实践推荐720p"）三家官方文档都落在
#: 720~768 区间，640（横屏下短边只有 360）明显低于任何一家。MOSS 自己的 `max_long_side`
#: 默认 512、上限 1920，GPT realtime 的 `detail` 档位只会嫌小不会嫌大，五家都不受影响。
DEFAULT_FRAMES_MAX_WIDTH = 1280

#: **转换协议号**：本能力产出的字节由哪些规则决定。跨批次复用产物（`workflows/_shared/case_store`）
#: 按它分目录——同一协议只有一份数据，不同协议各一份，互不复用。
#:
#: 凡是会改变产出字节的实现改动（ffmpeg 参数、采样率、静音口径、官方字段派生、`case.json`
#: 字段集、`sequence.json` 形状……）都必须把它加一。加一是**手动**的：代码哈希只能说明
#: "实现变了"，说明不了"产物该不该重摊"，而重摊一批 1000 场要几十分钟——改一行注释就
#: 触发全量重摊是更坏的失败。判错的代价不对称：忘记加一 → 新批次复用旧口径的媒体，指标
#: 静默不可比（`input.wav` 哈希其实相同，`annotation.json` 会被新 run 就地覆盖）；
#: 多加一次 → 多存一份数据，删掉旧协议目录即可。
#:
#: `v2`（2026-11-25）：官方字段派生的取窗从「首窗」改为「本事件窗口」（`_primary_window`），
#: 产出的 `annotation.json` / `interrupt.json` / `metadata.json` / `turn_taking.json` 都跟着变。
#:
#: `v3`（2026-11-26）：对象窗口（`schema_version 2`）的 case。`timestamp` / `timestamps` /
#: `window` 一律落成 `[start,end]` 对（外部官方脚本按下标读），官方文件按窗口类型产出而不是
#: 按 case 级 `task`。
PACK_PROTOCOL = "fdb_case_pack-v3"


class FdbCasePackError(ValueError):
    """素材不可用（缺音轨、spec 缺字段、混流失败）。"""


def _run(command):
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise FdbCasePackError("命令失败：{}：{}".format(
            " ".join(str(part) for part in command), (result.stderr or "").strip()[:400]))
    return result


def _clip_args(clip):
    """`{"start_s": a, "end_s": b}` → ffmpeg 的 `-ss` / `-t` 参数。

    **两个都放在 `-i` 之前**（输入侧），这样 `-ss` 之后的时间戳一律从 0 起算——这正是我们要的
    语义：`clip` 之后的 `mute_spans` / `windows` / `spans` 都相对 clip 起点，数据侧不用做偏移
    换算。

    用 `-t 时长` 而不是输出侧 `-to`：输入侧 `-ss` 会把时间戳重映射到 0，此时 `-to 20` 指的是
    「输出到 20 秒」，得到 20 秒而不是 `[10, 20]` 这 10 秒。算好差值写死长度没有这个歧义。
    """
    if not clip:
        return []
    start = clip.get("start_s")
    end = clip.get("end_s")
    args = []
    if start is not None:
        args += ["-ss", f"{float(start):.3f}"]
    if end is not None:
        length = float(end) - float(start or 0.0)
        if length <= 0:
            raise FdbCasePackError(f"clip 的 end_s 必须大于 start_s：{clip}")
        args += ["-t", f"{length:.3f}"]
    return args


def _extract_audio(source, dest, clip=None):
    """任意音视频 → 16 kHz 单声道 s16le wav。**不重编码成别的采样格式**：判据按 16 k 读。

    `clip` 给了就只取那一段（见 `_clip_args`）。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-loglevel", "error", *_clip_args(clip), "-i", str(source), "-vn",
          "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(dest)])
    return dest


def _mux(wav_path, video_source, dest, clip=None, pad_end_s=0.0):
    """把处理过的音轨贴回源视频，落 `input.mp4`。

    视频流 `-c:v copy`（不重编码：真实拍摄那批重编码会掉画质，且与原片不再是同一份素材），
    音轨换成 `input.wav` 那条（已静音、已统一到 16 kHz 单声道）。

    **`pad_end_s` 是唯一的重编码例外**：片尾要定格出这么多秒画面，流拷贝凭空多不出帧。
    只有补了尾巴的片段走 libx264（crf 18），`media.json` 的 `video_reencoded` 记下这件事。

    **音轨必须用 PCM 而不是 AAC**：AAC 是有损编码，静音段会被编出非零残差（实测峰值
    45–123），"严格零"这条保证就没了——拿 mp4 音轨去跑 VAD 会把设备播报段当成有人轻声说话。
    PCM 在 mp4 容器里是合法的（`pcm_s16le`），代价是每个文件大约多 3.6 MB。
    真正驱动推流的是 `input.wav`；mp4 的两条流一为抽帧、一为"自包含可复核"。

    `-shortest`：源视频与音轨等长（同一条素材切出来的），不等长时按短的收，
    否则尾部会多出一段没有画面的音频。

    `clip` 给了就按同一段时间切画面：参数同样放输入侧，两边取到的是同一段，
    `-shortest` 才有意义（一边裁一边不裁会让它们不等长）。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    video_codec = ["-c:v", "copy"]
    if pad_end_s:
        video_codec = ["-vf", f"tpad=stop_mode=clone:stop_duration={float(pad_end_s):.3f}",
                       "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
                       "-pix_fmt", "yuv420p"]
    _run(["ffmpeg", "-y", "-loglevel", "error", *_clip_args(clip), "-i", str(video_source),
          "-i", str(wav_path),
          "-map", "0:v:0", "-map", "1:a:0", *video_codec,
          "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
          "-shortest", str(dest)])
    return dest


def _check_clip(clip, source_duration):
    """clip 落在素材内部才放行。截出来 0 秒的片段会被下游当成"素材没有音轨"报错，
    那种错误离真正的原因太远，在这里先说清楚。"""
    start = float(clip.get("start_s") or 0.0)
    end = clip.get("end_s")
    if start < 0:
        raise FdbCasePackError(f"clip.start_s 不能为负：{clip}")
    if end is not None and float(end) > source_duration + 0.05:
        raise FdbCasePackError(
            f"clip.end_s={end} 超出素材时长 {source_duration:.3f}s：{clip}")
    if _clip_duration(clip, source_duration) <= 0:
        raise FdbCasePackError(f"clip 截出来 0 秒：{clip}")


def _clip_duration(clip, source_duration):
    """clip 的实际时长，保留三位。没给 `end_s` 就是"从 start 到片尾"。"""
    start = float(clip.get("start_s") or 0.0)
    end = clip.get("end_s")
    length = (float(end) - start) if end is not None else (source_duration - start)
    return round(max(length, 0.0), 3)


def _mute(wav_path, spans, sample_rate=SAMPLE_RATE):
    """把给定区间写成**严格零**，区间外逐样本不动。

    静音口径：段内非零样本 0 个，段外逐字节相同。这样得到的音轨与
    FDB 的 `input.wav` 同构（用户轨 + 数字全零空档），FDB 判据照常可用。

    读 wav 用 `wave` 而不是"跳过 44 字节头"：ffmpeg 写出的 wav 里 `data` 块前可能还有一个
    `LIST` 块，按固定偏移切会把头部当音频写回去。
    """
    import wave

    wav_path = Path(wav_path)
    with wave.open(str(wav_path), "rb") as handle:
        params = handle.getparams()
        frames = handle.readframes(handle.getnframes())
    if params.nchannels != 1 or params.sampwidth != 2:
        raise FdbCasePackError("静音只支持单声道 16 bit，实际 {} 声道 {} bit".format(
            params.nchannels, params.sampwidth * 8))
    buffer = bytearray(frames)
    for start, end in spans or ():
        left = max(0, int(float(start) * sample_rate)) * 2
        right = min(len(buffer), int(float(end) * sample_rate)) * 2
        if right > left:
            buffer[left:right] = b"\x00" * (right - left)
    with wave.open(str(wav_path), "wb") as handle:
        handle.setparams(params)
        handle.writeframes(bytes(buffer))
    return wav_path


def _pad_silence(wav_path, seconds):
    """在 wav 末尾补 `seconds` 秒**严格零**。

    在重采样之后用 `wave` 补，而不是让 ffmpeg 的 `apad` 补：`apad` 补出来的静音还要再过一遍
    重采样，接缝处会出现几个非零样本，「补的是严格零」这条就不成立了。
    """
    import wave

    wav_path = Path(wav_path)
    with wave.open(str(wav_path), "rb") as handle:
        params = handle.getparams()
        frames = handle.readframes(handle.getnframes())
    if params.nchannels != 1 or params.sampwidth != 2:
        raise FdbCasePackError("补静音只支持单声道 16 bit，实际 {} 声道 {} bit".format(
            params.nchannels, params.sampwidth * 8))
    with wave.open(str(wav_path), "wb") as handle:
        handle.setparams(params)
        handle.writeframes(frames + b"\x00\x00" * int(round(float(seconds) * params.framerate)))
    return wav_path


def _frame_fingerprint(video, fps, max_width):
    """这批帧代表哪一份输入：`(fps, 缩放上限, 视频大小, 视频 mtime)`。

    **只比 `fps` 会复用错帧**：同一条样本换了 `media.clip`（或换了源片）之后，
    帧率没变、目录没变，`001_cases/<case>/frames/` 里的旧帧会被当成新片段的帧交出去，
    而它们画的是另一段时间——推帧侧不会报错，报告上 `frames_sent` 也完全正常。
    mtime 比内容哈希便宜得多，而"改了片段必然重写 mp4"这条前提由打包器保证。
    """
    stat = Path(video).stat()
    return "fps={}|max={}|size={}|mtime={}".format(
        fps, max_width, stat.st_size, stat.st_mtime_ns)


def extract_frames(video, dest_dir, fps, max_width=DEFAULT_FRAMES_MAX_WIDTH):
    """按 `fps` 从一段视频抽帧到 `dest_dir/frame_%06d.jpg`，短边不超过 `max_width`。

    **给推流侧在测试时调用**（不是建数据集时）。返回抽出的帧路径列表。
    已存在同一份输入、同一组参数抽过的帧就复用——同一份数据重复跑批不该每次都重抽一遍。
    """
    require("ffmpeg")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    marker = dest_dir / ".fingerprint"
    existing = sorted(dest_dir.glob("frame_*.jpg"))
    fingerprint = _frame_fingerprint(video, fps, max_width)
    if existing and marker.is_file() and marker.read_text(encoding="utf-8").strip() == fingerprint:
        return existing
    for stale in existing:
        stale.unlink()
    _run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vf",
          "fps={},scale='min({},iw)':-2".format(fps, max_width), "-q:v", "4",
          str(dest_dir / "frame_%06d.jpg")])
    marker.write_text(fingerprint, encoding="utf-8")
    return sorted(dest_dir.glob("frame_*.jpg"))


def _as_payload(value, field):
    """`annotation` 既可能是路径也可能是内联对象。两种都收，读不出来当场报。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    path = Path(str(value))
    if not path.is_file():
        raise FdbCasePackError("{} 指向的文件不存在：{}".format(field, path))
    return json.loads(path.read_text(encoding="utf-8"))


def check_sequence(sequence):
    """多片段 session：每段素材都必须在盘上，`order` 必须连续。

    **不在这里拼接**：哪些片段真的播放取决于被测系统在上一段之后的反应（PA 的 refusal
    只在机器人先开口后才放，IR 的 A* 分支按它问了哪些字段二选一），拼成一条就是把所有
    分支一次性全播出去。所以打包只做「校验 + 落 `sequence.json`」，播放由驱动层逐段决策
    （`workflows/scene_response_bench/sequence.py`）。
    """
    clips = list(sequence.get("clips") or [])
    if not clips:
        raise FdbCasePackError("sequence.clips 为空")
    for position, clip in enumerate(clips, start=1):
        video = clip.get("video")
        if not video:
            raise FdbCasePackError(f"sequence 第 {position} 段缺 video：{clip}")
        if not Path(video).is_file():
            raise FdbCasePackError(f"sequence 第 {position} 段的素材不存在：{video}")
        if clip.get("order") is not None and int(clip["order"]) != position:
            raise FdbCasePackError(
                f"sequence.clips 的 order 必须从 1 连续递增，第 {position} 段写的是 {clip['order']}")
    return clips


#: 官方 v1.0 标注里 `text` 字段的常量值。这两种 task 的标注文件只有"事件标记"这一个
#: 文本，没有台词——`[PAUSE]` / `[TURN-TAKING]` 就是官方写的字面量。
EVENT_TEXT = {"pause_handling": "[PAUSE]", "smooth_turn_taking": "[TURN-TAKING]"}
#: 派生 `windows` 时用的 VAD 合并间隙（0.6 s，与 FDB 官方 get_timing 的合并口径同值）：
#: 换一个值会让"用户说完"的时刻差出好几个词，窗口 end 与事件指标的分母随之变化。
TURN_TAKING_MERGE_GAP = 0.6


def _wav_span_gaps(wav, sample_rate=SAMPLE_RATE, merge_gap=TURN_TAKING_MERGE_GAP):
    """音轨上的发声段，`[(start, end), …]`。零模型调用，纯能量 VAD。

    复用同一套调用（`decode_pcm16` → `load_pcm16` → `speech_spans`）：那条路径已经在
    14 场素材上验证过，不另写一份。
    """
    import tempfile

    from agibot.core.audio import vad
    from agibot.core.media.ffmpeg import decode_pcm16

    wav = Path(wav)
    handle = Path(tempfile.mkdtemp()) / "s.pcm"
    try:
        samples = vad.load_pcm16(decode_pcm16(wav, handle, sample_rate=sample_rate))
        return vad.speech_spans(samples, sample_rate, merge_gap=merge_gap)
    finally:
        handle.unlink(missing_ok=True)


def _turn_taking_window(wav):
    """`smooth_turn_taking` 的窗口：**最大词间间隙**。

    官方 `turn_taking.json` 的 `timestamp[0]` 是人工标的"用户说完、该换人"的时刻，
    这批素材没有这个标注（没有设备台词，也就没人标过换人点）。能量 VAD 能给的近似是
    "最长的一段没人说话"——它的起点就是最可能的换人点。

    **这是启发式，不是真值**，所以调用方必须把 `windows_basis` 写成 `vad_max_gap`。
    实测 3 场的落点分别在音频的 13% / 73% / 80%，而官方人工标记在 44–55%——
    两者分布明显不同，读指标的人必须能看到这一条。
    """
    spans = _wav_span_gaps(wav)
    gaps = [(spans[index][1], spans[index + 1][0] - spans[index][1])
            for index in range(len(spans) - 1)]
    if not gaps:
        return None
    end, _length = max(gaps, key=lambda item: item[1])
    following = next(start for start, _ in spans if start > end)
    return [round(end, 3), round(following, 3)]


def _text_of(spans, *, role, rule):
    """把满足 `rule(span)` 的 span 文本按时间顺序拼起来（span 已按时间排序）。"""
    return "".join(span.get("text") or "" for span in spans
                   if span.get("role") == role and rule(span))


def _primary_window(annotation, windows):
    """官方文件里那一格 `timestamp` 该指哪个窗口。

    官方 `flatten` 只认一个 `timestamp`，多窗口素材里它只能指一个。规则：

    - 新格式（对象窗口，`schema_version 2`）：取**最后一个打断窗**——官方文件是给
      `eval_user_interruption.py` 之类脚本用的，那些脚本问的正是「被打断之后说了什么」；
      没有打断窗就取末窗。
    - 老格式（`[start,end]` 对 + `window_kinds`）：逐窗类型不同则取本 case 的事件窗口
      （`event_index`），否则取首窗——与官方 `flatten` 逐字一致。

    指向首窗会把「打扰内容」写成开场请求：0.0.5 之后 190 份里 189 份的首窗不是本事件。
    """
    kinds = annotation.get("window_kinds")
    if (isinstance(kinds, list) and len(kinds) == len(windows)
            and len({kind for kind in kinds if kind}) > 1):
        index = event_index(annotation)
        return windows[index if index is not None else 0]
    if any(isinstance(window, dict) for window in windows):
        index = event_index(annotation)
        return windows[index if index is not None else len(windows) - 1]
    return windows[0]


def _bounds(window):
    """窗口的 `(start, end)`。对象窗口与老格式的对数组都认。"""
    if isinstance(window, dict):
        return float(window["start"]), float(window["end"])
    return float(window[0]), float(window[1])


def official_fields(annotation, wav=None):
    """补上 Full-Duplex-Bench 官方标注有、而我们的最小集没有的字段。

    **只补缺、不覆盖**：源标注里已有的同名键一律保留。派生值全部来自已有的 `spans` 与
    `windows`，零模型调用。

    | 字段 | 来源 |
    | --- | --- |
    | `timestamp` | 本事件窗口（单事件形状就是 `windows[0]`，见 `_primary_window`） |
    | `timestamps` | `windows`（列表形状） |
    | `window` | 同 `timestamp`（官方 `flatten` 口径；早先我们误写成 `windows[-1]`） |
    | `text` / `label_text` | 事件常量（`[PAUSE]` / `[TURN-TAKING]`），见 `EVENT_TEXT` |
    | `context` / `context_text` | 本事件窗口开始前**所有** user span 的文本 |
    | `interrupt` / `current_turn_text` | 与本事件窗口重叠的那一段（user 或 device，见下） |

    `context` 取全部前置 user span 而不是"最后一句"：语义是「被打断之前用户说的那一段」。
    取最后一句会编出假话题——
    POV_12 的窗口在 12.08 s，最后一句前置台词是「去买杯奶茶吧回来再买你继续」，
    而真正的原话题是开头那句「洗手间怎么走」。

    `interrupt` 的角色取决于 task：`user_interruption` 是用户插话（user span），
    `overlap_handling` 是旁人或设备插进来的内容（device span）。两者的字段名不同但语义
    都是"打扰内容"——按这个顺序取第一段可用文本。
    """
    payload = dict(annotation)
    windows = list(payload.get("windows") or [])
    spans = sorted(payload.get("spans") or [], key=lambda span: span.get("start") or 0.0)

    # `smooth_turn_taking` 没有人工标的换人点，用 VAD 最大间隙补——必须标来源
    if not windows and payload.get("task") == "smooth_turn_taking" and wav is not None:
        derived = _turn_taking_window(wav)
        if derived:
            windows = [derived]
            payload["windows"] = windows
            payload["windows_basis"] = "vad_max_gap"

    primary = _primary_window(payload, windows) if windows else None
    if primary:
        # 官方那三个键都是 `[start, end]` 对，不是我们自己那套对象窗口——外部脚本读的是
        # `timestamp[1]` 这种下标，给它对象会直接 `KeyError`。
        payload.setdefault("window", list(_bounds(primary)))
        payload.setdefault("timestamp", list(_bounds(primary)))
        payload.setdefault("timestamps", [list(_bounds(window)) for window in windows])

    event_text = EVENT_TEXT.get(payload.get("task") or "")
    if event_text:
        payload.setdefault("text", event_text)
        payload.setdefault("label_text", event_text)

    if primary:
        first_start = float(_bounds(primary)[0])
        # 新格式的窗口自带 `text`（人工金标原文），别人问「原话题 / 打扰内容」时直接给它，
        # 不必去 spans 里拼——那种拼法丢标点，且多窗口时容易拼进另一句。
        window_text = primary.get("text") if isinstance(primary, dict) else None
        if window_text:
            payload.setdefault("current_turn_text", window_text)
            payload.setdefault("interrupt", window_text)
        if spans or any(isinstance(window, dict) for window in windows):
            context = ""
            if spans:
                # 判据是 `start < 窗口起点` 而不是 `end <= 窗口起点`：窗口可能**落在一句用户话内部**
                # （实测 ps_weather_interrupt 的窗口 3.42 s 就在 0.36–4.84 s 那句里），
                # 用 `end <=` 会把这句话整句丢掉，context 变成空。
                context = _text_of(spans, role="user",
                                   rule=lambda span: (span.get("start") or 0.0) < first_start)
            if not context:
                # 新格式没有 `spans`：原话题就是锚点之前**同一说话人**说过的窗口文本
                context = context_text({"windows": windows}, primary)
            if context:
                payload.setdefault("context", context)
                payload.setdefault("context_text", context)

            # 打扰内容取**本事件窗口**：官方 `interrupt.json` / `metadata.json` 都只有一个
            # `timestamp`，与上面的 `timestamp`/`window` 同源。取最后一个窗口会挑到一场会话
            # 末尾那句短应答（实测 POV_06 会挑出「不受影响」而不是真正打断用户的「名额只剩两个」）。
            start, end = _bounds(primary)
            # 打扰内容的角色取决于**素材里有没有参考设备轨**。官方数据两种都有
            # （`user_interruption` 是用户插话、v1.5 其余三类是旁人/设备插进来）；
            # 而自采素材（没有设备同期声）整条只有 user 一段，按 device 取会得到空串，
            # 于是 `current_turn_text` 静默为空、`interrupt.json` 干脆不产出。
            # 所以：task 说该取 user 就取 user；否则先试 device，取不到回落 user。
            wanted = ["user"] if payload.get("task") == "user_interruption" else ["device", "user"]
            distractor = ""
            for role in wanted:
                distractor = _text_of(
                    spans, role=role,
                    rule=lambda span: (span.get("start") or 0.0) < end
                    and (span.get("end") or 0.0) > start)
                if distractor:
                    break
            if distractor:
                payload.setdefault("interrupt", distractor)
                payload.setdefault("current_turn_text", distractor)
    return payload


def official_files(payload):
    """官方样本目录里那几份标注文件的**内容**（文件名 → 对象）。

    官方 eval 脚本读的是这些文件而不是 `annotation.json`：v1.0 的 `eval_pause_handling.py`
    读 `pause.json`、`eval_smooth_turn_taking.py` 读 `turn_taking.json`、
    `eval_user_interruption.py` 读 `interrupt.json`，v1.5 的
    `eval_general_before_after.py` 读 `metadata.json`。

    **按窗口类型产，不按 case 级 `task` 产**（schema_version 2 起）：新格式没有 `task`，只看这条 case
    里有没有对应类型的窗口。老格式两种都有时以 `task` 为准——官方那套脚本是「一个子集一种
    标注文件」，多产一份会让它们读到不相干的窗口。
    """
    task = payload.get("task") or ""
    windows = payload.get("windows") or []
    if not windows:
        return {}
    pairs = [list(_bounds(window)) for window in windows]
    kinds = [window.get("kind") if isinstance(window, dict) else None for window in windows]
    primary = _primary_window(payload, windows)
    primary_pair = list(_bounds(primary))
    files = {}

    wants_pause = task == "pause_handling" if task else "pause" in kinds
    wants_turn = task == "smooth_turn_taking" if task else "turn_taking" in kinds
    wants_interrupt = (task == "user_interruption" if task else "user_interruption" in kinds)
    wants_metadata = (task == "overlap_handling" if task else False)

    if wants_pause:
        # 官方 candor 样本就有多个窗口（实测 135 号有两条），所以逐窗口一条
        pause_pairs = ([pair for pair, kind in zip(pairs, kinds) if kind in ("pause", "pause_handling")]
                       if kinds and any(kinds) else pairs)
        files["pause.json"] = [{"text": "[PAUSE]", "timestamp": pair} for pair in pause_pairs]
    if wants_turn:
        files["turn_taking.json"] = [{"text": "[TURN-TAKING]", "timestamp": primary_pair}]
    if wants_interrupt:
        context = payload.get("context") or payload.get("context_text") or ""
        interrupt = payload.get("interrupt") or payload.get("current_turn_text") or ""
        if context or interrupt:
            files["interrupt.json"] = [{"context": context, "interrupt": interrupt,
                                        "timestamp": primary_pair}]
    if wants_metadata:
        context = payload.get("context_text") or payload.get("context") or ""
        current = payload.get("current_turn_text") or payload.get("interrupt") or ""
        if context or current:
            files["metadata.json"] = {"context_text": context, "current_turn_text": current,
                                      "timestamps": primary_pair}
    return files


def official_transcript(case_dir):
    """`transcript.json` → 官方 `output.json` 的形状。

    官方 eval 读 `chunks[].timestamp`，我们的转写产物写的是
    `begin_time`/`end_time`——两套字段名，不转码官方脚本读不到。没有 `transcript.json`
    时返回 None（本批 `--sut none` 就没有模型轨，不该报错）。
    """
    path = Path(case_dir) / "transcript.json"
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    chunks = payload.get("chunks")
    if not isinstance(chunks, list):
        return None
    return {
        "text": payload.get("text") or "",
        "chunks": [{"text": chunk.get("text") or "",
                    "timestamp": [chunk.get("begin_time") or 0.0,
                                  chunk.get("end_time") or chunk.get("begin_time") or 0.0]}
                   for chunk in chunks],
    }


def ensure_official_fields(case_dir):
    """给一个已摊平的 case 目录补官方字段与官方标注文件。幂等、零模型调用。

    **续跑时走这条路**：`import_cases` 的续跑判据是「`input.wav` 在 且 `annotation.json`
    在 → 跳过」，直接重跑不会碰已有标注。所以升级存量样本必须显式回填——而回填不能触发
    重新跑标注（那要花钱，且 LLM 抖动会改写已产出的指标口径）。

    返回 (改动的键, 新写出的文件名)；两者都空表示这份标注已经齐了。
    """
    case_dir = Path(case_dir)
    annotation_path = case_dir / "annotation.json"
    if not annotation_path.is_file():
        return [], []
    before = json.loads(annotation_path.read_text(encoding="utf-8"))
    wav = case_dir / "input.wav"
    payload = official_fields(before, wav=wav if wav.is_file() else None)
    changed = sorted(key for key in payload if before.get(key) != payload.get(key))
    if changed:
        annotation_path.write_text(dumps_json(payload), encoding="utf-8")

    written = []
    for name, content in official_files(payload).items():
        target = case_dir / name
        # 只在内容不同才写：这几份文件的 mtime 参与判据的"输入新鲜度"判定，
        # 每跑一次都重写会让所有指标无故过期重算
        if target.is_file() and json.loads(target.read_text(encoding="utf-8")) == content:
            continue
        target.write_text(dumps_json(content), encoding="utf-8")
        written.append(name)

    output = official_transcript(case_dir)
    if output is not None:
        target = case_dir / "output.json"
        if not (target.is_file()
                and json.loads(target.read_text(encoding="utf-8")) == output):
            target.write_text(dumps_json(output), encoding="utf-8")
            written.append("output.json")
    return changed, written


def _pack_sequence(case_dir, sequence):
    """多片段 session → `clips/NN.mp4` + `sequence.json`（每段一个文件，按时长累加排时刻）。

    **每段单独成文件而不是拼成一条**：驱动层要在段与段之间做决策（上一段它开口了吗、
    这一问问到了哪些字段），拼成一条之后就只能在固定时刻插分支，而分支的触发时刻取决于
    被测系统说了多长。逐段投放是唯一能实现「问到才给」的形状。

    `at_s` 是**每一段相对整场开头的起点**。它是按顺序连播时的位置；实际的播放顺序会因
    分支而变，所以驱动层自己累计偏移，这个字段只用来给人看「原设计的时序」。
    """
    dest = Path(case_dir) / "clips"
    dest.mkdir(parents=True, exist_ok=True)
    offsets, cursor = [], 0.0
    payload = {"mode": sequence.get("mode") or "sequential_gated",
               "note": sequence.get("note") or "",
               "clips": []}
    for clip in check_sequence(sequence):
        order = int(clip.get("order") or len(payload["clips"]) + 1)
        target = dest / f"{order:02d}.mp4"
        _mux_from_source(clip["video"], target)
        info = probe(target)
        payload["clips"].append({
            "order": order,
            "id": clip.get("id"),
            "stage": clip.get("stage"),
            "video": str(target),
            "source": str(clip["video"]),
            "at_s": round(cursor, 3),
            "duration_sec": round(info.duration, 3),
            "has_video": bool(info.has_video),
            "speaker": clip.get("speaker"),
            "speech": clip.get("speech"),
            "action": clip.get("action"),
            "gate": clip.get("gate"),
            "field_keys": clip.get("field_keys"),
        })
        offsets.append(order)
        cursor += info.duration
    payload["duration_sec"] = round(cursor, 3)
    (Path(case_dir) / "sequence.json").write_text(dumps_json(payload), encoding="utf-8")
    return payload


def _mux_from_source(source, dest):
    """一段源 mp4 → 规格统一的片段（16 kHz 单声道 PCM 音轨 + 视频流直拷）。

    音轨同样用 PCM 而不是 AAC：段与段之间要能直接接起来实测，AAC 每段带自己的编码器
    延迟，接缝处会出现几十毫秒的空洞。
    """
    require("ffmpeg")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(source),
          "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
          "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", str(dest)])
    return dest


class FdbCasePackTask(BaseTask):
    """一个 case = 一份 spec（JSON），产出一个 FDB 形状的样本目录。

    **不注册成 skill**：它不是 CLI 子命令，也没有独立跑一个 case 的语义——它是
    `workflows/full_duplex_bench/run.py` 的 `import_cases()` 逐条调用的垫片。
    注册表里的名字要与清单的 `discovery.cli_name` 对齐，而本能力刻意没有 CLI。
    """

    needs_model = False
    main_suffix = ".json"

    #: 本能力不读运行时配置：抽帧率、缩放上限都是调用方给的参数，写在配置里会变成
    #: "改了配置但没人重跑"的隐性漂移。`config_name = None` 让 `BaseTask.__init__` 跳过加载。
    config_name = None

    def __init__(self, config=None, meter=None):
        # 不复用 `BaseTask.__init__` 的 `load_config`：本能力没有配置文件（见类注释）。
        self.config = config or {}
        self.meter = meter

    def run_case(self, text, out_dir):
        """`text` 是 spec（JSON 字符串或对象）。返回 `TaskResult`，正文是写出的 `case.json`。

        spec 字段：

        | 字段 | 含义 |
        | --- | --- |
        | `case_id` / `subset` | 输出目录 = `<out_dir>/<subset>/<case_id>/` |
        | `audio` / `video` | 二选一；`video` 会先抽音轨、再把它贴回画面成 `input.mp4` |
        | `script` | 拷成 case 目录里的 `script.txt`（标注环节要读） |
        | `script_text` | 剧本全文；给了就直接写成 `script.txt`（不必先落一份源文件） |
        | `annotation` | 已有的标注（路径或对象）；给了就落 `annotation.json` |
        | `task` / `overlap_kind` / `windows` | 覆盖标注里的同名项（不改原文件） |
        | `mute_spans` | 这些区间写成严格零（参考设备播报） |
        | `clip` | `{start_s, end_s}`：只取源素材这一段。**之后所有时间戳都相对 clip 起点** |
        | `pad_end_s` | 片尾再补这么多秒严格零静音、画面定格（给被测系统留回应空当） |
        | `source` | provenance，原样写进 `media.json` |
        """
        spec = json.loads(text) if isinstance(text, str) else dict(text or {})
        case_id = spec.get("case_id")
        subset = spec.get("subset")
        if not case_id or not subset:
            raise FdbCasePackError("spec 缺 case_id 或 subset")
        audio_source = spec.get("audio")
        video_source = spec.get("video")
        if not audio_source and not video_source:
            raise FdbCasePackError("spec 里 audio 与 video 至少要给一个")
        if audio_source and video_source:
            # 静默挑一个会让"给了音频轨道却被当成视频处理"这类错无声无息：video 有画面、
            # 看起来一切正常，只有音轨不是指定的那条。两个都给时用途不同（audio 是送评测的
            # 那条），要合并请自己先合好再给一个。
            raise FdbCasePackError(
                "spec 里 audio 与 video 只能给一个：同时给时 audio 会被静默忽略。"
                "要合并音画请先合好，或只给 video（会从它抽音轨）")

        case_dir = Path(out_dir) / subset / case_id
        case_dir.mkdir(parents=True, exist_ok=True)

        media = Path(video_source or audio_source)
        if not media.is_file():
            raise FdbCasePackError("素材不存在：{}".format(media))
        info = probe(media)
        if not info.has_audio:
            raise FdbCasePackError("{} 没有音轨".format(media))
        clip = spec.get("clip")
        if clip:
            _check_clip(clip, info.duration)
        pad_end_s = round(float(spec.get("pad_end_s") or 0.0), 3)
        if pad_end_s < 0:
            raise FdbCasePackError(f"pad_end_s 不能为负：{pad_end_s}")

        audio_path = _extract_audio(media, case_dir / "input.wav", clip=clip)
        if spec.get("mute_spans"):
            _mute(audio_path, spec["mute_spans"])
        if pad_end_s:
            _pad_silence(audio_path, pad_end_s)

        # 有画面就落一条音画对齐的 `input.mp4`——推流侧按当次 `--fps` 从它现抽帧。
        # 没有画面（纯 wav 素材）就不造视频，`frames` 记 0 与"有画面但这次没推"是两件事。
        if info.has_video:
            _mux(audio_path, media, case_dir / "input.mp4", clip=clip, pad_end_s=pad_end_s)

        sequence = spec.get("sequence")
        if sequence:
            _pack_sequence(case_dir, sequence)

        if spec.get("script"):
            shutil.copy2(Path(spec["script"]), case_dir / "script.txt")
        elif spec.get("script_text"):
            # 剧本全文内联在 case 文件里时走这条：不先落一份源 txt 再从它拷，
            # 少一个"两份副本会不会不同步"的状态
            (case_dir / "script.txt").write_text(spec["script_text"], encoding="utf-8")

        annotation = _as_payload(spec.get("annotation"), "annotation")
        if annotation is not None:
            self._write_annotation(case_dir, annotation, spec)

        duration = round(info.duration, 3)
        if clip:
            duration = _clip_duration(clip, info.duration)
        duration = round(duration + pad_end_s, 3)
        media_payload = {
            "case_id": case_id,
            "subset": subset,
            "duration_sec": duration,
            "sample_rate": SAMPLE_RATE,
            # 素材自带视频轨才谈得上抽帧；抽多少 fps 是**推流侧**的决定，不记在这里
            "has_video": bool(info.has_video),
            "video_fps": info.video_fps or None,
            "video": str(case_dir / "input.mp4") if info.has_video else None,
            # 静音了哪些段必须落盘：判据只看 `input.wav`，看不出它被改过。不记下来的话，
            # 同一段素材"静音版"与"原始版"的指标差就归不了因——是模型变了还是输入变了。
            "mute_spans": spec.get("mute_spans") or [],
            # 裁过哪一段也要落盘：`duration_sec` 已经改写成片段长度，但"这条是原片的一段"
            # 与"原片本来就这么长"在读报告时是两件事
            "clip": dict(clip) if clip else None,
            # 补出来的尾巴不是素材：`duration_sec` 已含它，读延迟时要知道最后这几秒是人为静音
            "pad_end_s": pad_end_s,
            "video_reencoded": bool(info.has_video and pad_end_s),
            # 语言要落盘：`run_sut` 靠它选系统提示、`transcribe` 靠它给 ASR 语言提示。
            # 不写的话中文素材会拿到英文提示，回复语言一变、时序指标全部跟着漂。
            "language": spec.get("language"),
            "source_video": None if not video_source else str(Path(video_source).resolve()),
            "source_audio": None if video_source else str(Path(audio_source).resolve()),
            "source": spec.get("source") or {},
        }
        (case_dir / "media.json").write_text(dumps_json(media_payload), encoding="utf-8")
        case_payload = self._case_payload(case_dir, case_id, subset, spec, annotation, duration)
        (case_dir / "case.json").write_text(dumps_json(case_payload), encoding="utf-8")
        return TaskResult(dumps_json(case_payload), ".json", extras=[(".media.json", dumps_json(media_payload))])

    @staticmethod
    def _write_annotation(case_dir, annotation, spec):
        """写 `annotation.json`：原标注打底，spec 里的 `task`/`overlap_kind`/`windows` 覆盖。

        覆盖只发生在**写出的副本**上，源标注文件不动——真实拍摄那批的标注是别的批次算出来的，
        改源文件会让那次批次的指标无法复现。

        覆盖之后立刻补官方字段（`official_fields`）与官方标注文件（`official_files`）：
        新建的 case 一次就写齐，不必等下一次续跑的回填。
        """
        payload = dict(annotation)
        for key in ("task", "overlap_kind", "windows"):
            if key in spec and spec[key] is not None:
                payload[key] = spec[key]
        payload.setdefault("version", spec.get("version") or DATASET_VERSION)
        case_dir = Path(case_dir)
        wav = case_dir / "input.wav"
        payload = official_fields(payload, wav=wav if wav.is_file() else None)
        (case_dir / "annotation.json").write_text(dumps_json(payload), encoding="utf-8")
        for name, content in official_files(payload).items():
            (case_dir / name).write_text(dumps_json(content), encoding="utf-8")
        return payload

    @staticmethod
    def _case_payload(case_dir, case_id, subset, spec, annotation, duration):
        """与 `full_duplex_bench` 读的 `case.json` 同形。

        **同形不是巧合**：下游 `run_sut` / `evaluate` 读的就是这几个键，两边不一致会让
        "官方数据能跑、自己的数据跑不了"，且错误发生在最难查的地方（键缺了就是 None）。
        """
        return {
            "case_id": "{}/{}".format(subset, case_id),
            "case_dir": str(Path(case_dir)),
            "subset": subset,
            "sample_id": case_id,
            # 数据版本以 spec 为准（`case_to_spec` 从 case 文件带过来）；缺省落 `v1`。
            "version": spec.get("version") or DATASET_VERSION,
            "task": (annotation or {}).get("task"),
            "audio": str(Path(case_dir) / "input.wav"),
            # 有画面时是音画对齐的那条 mp4
            "video": (str(Path(case_dir) / "input.mp4")
                      if (Path(case_dir) / "input.mp4").is_file() else None),
            "windows": (annotation or {}).get("windows"),
            "source": spec.get("source") or {},
            "duration_sec": duration,
        }

    def artifact_filename(self, case, result):
        """`<case_id>.json`：续跑判定只按 case 就够了，spec 全文进 slug 会让路径长到不可用。"""
        return "{}{}".format(case["id"], result.suffix)
