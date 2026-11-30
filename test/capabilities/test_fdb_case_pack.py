"""`fdb_case_pack`：产物形状、静音口径、覆盖项、`input.mp4` 保留。

守的四件事都是"写错了不会报错"的类型：

1. **产物的键必须与 `full_duplex_bench` 读的那一份一致**——下游 `run_sut` / `evaluate`
   只读那几个键，缺一个就是 None，错在这里最难查；
2. **静音写严格零**（段内全 0、段外逐样本不变）——低电平会被 VAD 当成"有人在轻声说话"；
3. **`version` 必须是 `v1` 而不是 `v1.0`**——写官方版本号会让自家样本被套上 ICC 真值；
4. **不当场抽帧，只留音画对齐的 `input.mp4`**——帧率是跑批时的选择（`--fps`），
   预抽会把帧率和这份数据绑死，换一个值就得重建数据集。

素材用 ffmpeg 现场造（2 s 正弦 + 1 s 静音），不依赖任何仓库里的二进制。
"""

import json
import shutil
import subprocess
import wave
from array import array
from pathlib import Path

import pytest

from agibot.capabilities.simulation.fdb_case_pack import (
    FdbCasePackError,
    FdbCasePackTask,
    extract_frames,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")


def _wav(path, seconds=2.0, silent_tail=1.0, rate=16000):
    """造一段 16 kHz 单声道 wav：前半正弦、后半静音。用 `wave` 写，不调任何外部工具。"""
    import math
    import struct

    frames = bytearray()
    voiced = int(rate * seconds)
    total = int(rate * (seconds + silent_tail))
    for index in range(total):
        value = 6000 if index < voiced else 0
        sample = int(value * math.sin(2 * math.pi * 220 * index / rate)) if value else 0
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return path


def _mp4(path, wav_path, seconds=2.0):
    """wav + 纯色画面 → mp4（有音轨也有视频轨），用来测抽帧与抽音轨两条路。"""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", f"color=c=gray:s=320x240:d={seconds}",
         "-i", str(wav_path), "-shortest", "-c:v", "libx264", "-c:a", "aac", str(path)],
        check=True, capture_output=True)
    return path


def _tone_with_gaps(path, segments, rate=16000, total=None):
    """按 `segments` 造一条"有声音 / 没声音"交替的 wav（每个区间内是正弦）。

    与 `_wav` 的区别：那个只有"前半有声后半静音"，测不了"两个间隙哪个更长"。
    """
    import math
    import struct

    last = total if total is not None else segments[-1][1] + 0.2
    frames = bytearray()
    for index in range(int(rate * last)):
        moment = index / rate
        voiced = any(start <= moment < end for start, end in segments)
        sample = int(6000 * math.sin(2 * math.pi * 220 * index / rate)) if voiced else 0
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return path


@pytest.fixture
def task():
    return FdbCasePackTask()


def test_it_produces_the_flatten_shape(tmp_path, task):
    """键集必须是下游 `run_sut` / `evaluate` 读的那一份。"""
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "c1", "subset": "demo", "audio": str(wav)}
    result = task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    case_dir = tmp_path / "out" / "demo" / "c1"
    assert (case_dir / "input.wav").is_file()
    payload = json.loads(result.content)
    assert set(payload) >= {"case_id", "case_dir", "subset", "sample_id", "version",
                            "task", "audio", "video", "windows", "source"}
    assert payload["case_id"] == "demo/c1"
    assert payload["version"] == "v1"
    # 16 kHz 单声道：判据只认这个规格
    with wave.open(str(case_dir / "input.wav"), "rb") as handle:
        assert handle.getframerate() == 16000
        assert handle.getnchannels() == 1


def test_a_video_source_keeps_an_av_aligned_mp4_and_does_not_pre_extract(tmp_path, task):
    """有画面就落 `input.mp4`（音画同轴），**不当场抽帧**——帧率归跑批决定。"""
    source = _mp4(tmp_path / "src.mp4", _wav(tmp_path / "src.wav"))
    spec = {"case_id": "c2", "subset": "demo", "video": str(source)}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    case_dir = tmp_path / "out" / "demo" / "c2"
    assert (case_dir / "input.mp4").is_file()
    # 预抽的帧目录不该存在：存在就说明帧率已经被这份数据绑死了
    assert not (case_dir / "frames").exists()
    media = json.loads((case_dir / "media.json").read_text(encoding="utf-8"))
    assert media["has_video"] is True
    assert media["video"] == str(case_dir / "input.mp4")
    # mp4 的音轨必须是**处理过的那条**（16 kHz 单声道），不是源片里原来那条
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,sample_rate,channels", "-of", "json", str(case_dir / "input.mp4")],
        capture_output=True, text=True, check=True)
    audio = json.loads(probe.stdout)["streams"][0]
    assert audio["sample_rate"] == "16000" and audio["channels"] == 1
    # **必须是无损 PCM**：AAC 会把静音段编出非零残差，"严格零"就没了
    assert audio["codec_name"] == "pcm_s16le"


def test_the_mp4_audio_carries_the_muted_track_not_the_source(tmp_path, task):
    """静音必须真的进到 mp4 音轨里——否则拿 mp4 复核的人看到的是未处理的原始音频。"""
    wav = _wav(tmp_path / "src.wav")
    source = _mp4(tmp_path / "src.mp4", wav)
    spec = {"case_id": "c7", "subset": "demo", "video": str(source),
            "mute_spans": [[0.5, 1.0]]}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    muted = tmp_path / "out" / "demo" / "c7" / "input.mp4"
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(muted), "-vn", "-f", "s16le", "-"],
        capture_output=True, check=True).stdout
    samples = array("h")
    samples.frombytes(pcm)
    left, right = int(0.5 * 16000), int(1.0 * 16000)
    assert not any(samples[left:right]), "静音段在 mp4 里必须全是 0"
    assert any(samples[:left]), "静音段之前的音频不能被一起抹掉"


def test_frames_are_extracted_on_demand_at_the_requested_rate(tmp_path):
    """抽帧是**推流侧**的动作：同一个 mp4 换一个 fps 就换一批帧，且旧帧会被清掉。"""
    source = _mp4(tmp_path / "src.mp4", _wav(tmp_path / "src.wav"))
    dest = tmp_path / "frames"

    assert len(extract_frames(source, dest, 2.0)) == 4   # 2 s × 2 fps
    assert len(extract_frames(source, dest, 1.0)) == 2   # 换 1 fps：旧的那 4 张必须消失
    assert sorted(p.name for p in dest.glob("frame_*.jpg")) == ["frame_000001.jpg",
                                                                "frame_000002.jpg"]
    # 同 fps 再来一次直接复用，不重抽
    assert len(extract_frames(source, dest, 1.0)) == 2


def test_mute_spans_write_exact_zeros_and_leave_the_rest_untouched(tmp_path, task):
    """段内非零样本 0 个；段外逐样本与源相同（这条不成立就等于改了数据）。"""
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "c4", "subset": "demo", "audio": str(wav),
            "mute_spans": [[0.5, 1.0]]}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    with wave.open(str(wav), "rb") as handle:
        before = handle.readframes(handle.getnframes())
    with wave.open(str(tmp_path / "out" / "demo" / "c4" / "input.wav"), "rb") as handle:
        after = handle.readframes(handle.getnframes())
    assert len(before) == len(after)
    left, right = int(0.5 * 16000) * 2, int(1.0 * 16000) * 2
    assert after[left:right] == b"\x00" * (right - left)
    assert after[:left] == before[:left]
    assert after[right:] == before[right:]


def test_the_spec_overrides_task_and_windows(tmp_path, task):
    """停顿素材的 `task` 与窗口推不出来，只能显式给；覆盖只发生在写出的副本上。"""
    wav = _wav(tmp_path / "src.wav")
    source_label = tmp_path / "label.json"
    original = {"task": "smooth_turn_taking", "windows": [], "spans": []}
    source_label.write_text(json.dumps(original), encoding="utf-8")

    spec = {"case_id": "c5", "subset": "demo", "audio": str(wav),
            "annotation": str(source_label), "task": "pause_handling",
            "windows": [[0.2, 0.8]]}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "c5" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["task"] == "pause_handling"
    assert written["windows"] == [[0.2, 0.8]]
    assert written["window"] == [0.2, 0.8]
    assert written["version"] == "v1"
    # 源标注一个字都不能变：它是别的批次算出来的，改了那次批次就无法复现
    assert json.loads(source_label.read_text(encoding="utf-8")) == original


def test_a_spec_without_media_is_a_clear_error(tmp_path, task):
    with pytest.raises(FdbCasePackError, match="audio 与 video"):
        task.run_case(json.dumps({"case_id": "x", "subset": "demo"}),
                      out_dir=str(tmp_path / "out"))


def test_an_audio_only_source_produces_no_video(tmp_path, task):
    """纯音频素材不该凭空造 mp4——`has_video=false` 与"有画面但这次没推帧"是两件事。"""
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "c6", "subset": "demo", "audio": str(wav)}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    case_dir = tmp_path / "out" / "demo" / "c6"
    assert not (case_dir / "input.mp4").exists()
    media = json.loads((case_dir / "media.json").read_text(encoding="utf-8"))
    assert media["has_video"] is False
    assert media["video"] is None
    assert json.loads((case_dir / "case.json").read_text(encoding="utf-8"))["video"] is None


# ---------------------------------------------------------------- 官方字段派生

#: 一段两轮的会话：用户说完 → 设备答 → 用户插话。用它验 `context` / `interrupt` 的取法。
_TWO_TURN_SPANS = [
    {"start": 0.0, "end": 2.0, "role": "user", "text": "洗手间怎么走"},
    {"start": 2.0, "end": 5.0, "role": "device", "text": "前面直走右转"},
    {"start": 5.0, "end": 7.5, "role": "user", "text": "等一下我推着婴儿车"},
]


def test_context_takes_every_user_span_before_the_window(tmp_path, task):
    """`context` 是**全部**前置用户话，不是最后一句——取最后一句会编出假话题。"""
    wav = _wav(tmp_path / "src.wav")
    label = {"task": "user_interruption", "overlap_kind": "user_interruption",
             "windows": [[5.0, 7.5]], "spans": _TWO_TURN_SPANS}
    spec = {"case_id": "o1", "subset": "demo", "audio": str(wav), "annotation": label}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "o1" / "annotation.json")
                         .read_text(encoding="utf-8"))
    # 5.0 s 之前只有一个 user span（0–2 s），设备那句不算
    assert written["context"] == "洗手间怎么走"
    assert written["context_text"] == "洗手间怎么走"
    # 插话内容取与窗口重叠的 user span
    assert written["interrupt"] == "等一下我推着婴儿车"
    assert written["current_turn_text"] == written["interrupt"]


def test_the_distractor_role_follows_the_task(tmp_path, task):
    """`overlap_handling` 的打扰是**设备**说的；`user_interruption` 是用户说的。"""
    wav = _wav(tmp_path / "src.wav")
    label = {"task": "overlap_handling", "overlap_kind": "reference_device",
             "windows": [[2.0, 5.0]], "spans": _TWO_TURN_SPANS}
    spec = {"case_id": "o2", "subset": "demo", "audio": str(wav), "annotation": label}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "o2" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["interrupt"] == "前面直走右转"
    assert written["context_text"] == "洗手间怎么走"


def test_official_annotation_files_are_written_per_task(tmp_path, task):
    """官方 eval 读的是这几份文件，不是 annotation.json。"""
    wav = _wav(tmp_path / "src.wav")
    cases = {
        "p1": ({"task": "pause_handling", "windows": [[0.2, 0.8], [1.2, 1.8]]},
               "pause.json"),
        "t1": ({"task": "smooth_turn_taking", "windows": [[0.5, 1.0]]}, "turn_taking.json"),
        "i1": ({"task": "user_interruption", "overlap_kind": "user_interruption",
                "windows": [[5.0, 7.5]], "spans": _TWO_TURN_SPANS}, "interrupt.json"),
        "m1": ({"task": "overlap_handling", "overlap_kind": "reference_device",
                "windows": [[2.0, 5.0]], "spans": _TWO_TURN_SPANS}, "metadata.json"),
    }
    for case_id, (label, _name) in cases.items():
        spec = {"case_id": case_id, "subset": "demo", "audio": str(wav), "annotation": label}
        task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    pause = json.loads((tmp_path / "out" / "demo" / "p1" / "pause.json").read_text("utf-8"))
    # 多个窗口要逐条列出——官方 candor 样本就有两条
    assert [item["timestamp"] for item in pause] == [[0.2, 0.8], [1.2, 1.8]]
    assert pause[0]["text"] == "[PAUSE]"

    turn = json.loads((tmp_path / "out" / "demo" / "t1" / "turn_taking.json").read_text("utf-8"))
    assert turn == [{"text": "[TURN-TAKING]", "timestamp": [0.5, 1.0]}]

    interrupt = json.loads((tmp_path / "out" / "demo" / "i1" / "interrupt.json").read_text("utf-8"))
    assert interrupt[0]["context"] == "洗手间怎么走"
    assert interrupt[0]["interrupt"] == "等一下我推着婴儿车"

    meta = json.loads((tmp_path / "out" / "demo" / "m1" / "metadata.json").read_text("utf-8"))
    assert meta["context_text"] == "洗手间怎么走"
    assert meta["current_turn_text"] == "前面直走右转"
    assert meta["timestamps"] == [2.0, 5.0]


def test_window_is_the_first_one(tmp_path, task):
    """事件窗口取 `windows[0]`；早先误写成 `[-1]`。"""
    wav = _wav(tmp_path / "src.wav")
    label = {"task": "pause_handling", "windows": [[0.2, 0.8], [1.2, 1.8]]}
    spec = {"case_id": "o3", "subset": "demo", "audio": str(wav), "annotation": label}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "o3" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["window"] == [0.2, 0.8]
    assert written["timestamp"] == [0.2, 0.8]
    assert written["timestamps"] == [[0.2, 0.8], [1.2, 1.8]]
    assert written["text"] == written["label_text"] == "[PAUSE]"


def test_official_timestamp_points_at_the_case_event_not_the_first_window(tmp_path, task):
    """多事件样本：官方只有一格 `timestamp`，指首窗等于把「打扰内容」写成开场请求。

    0.0.5 把 `user_request` 提升为运行时窗口之后，正式批 190 份里 189 份的首窗不是本事件
    （此前也有 111 份如此）——所以这一格必须按 `window_kinds` 定位到本事件。
    """
    wav = _wav(tmp_path / "src.wav")
    label = {"task": "user_interruption", "overlap_kind": "user_interruption",
             "windows": [[0.2, 1.0], [5.0, 7.5], [8.0, 9.0]],
             "window_kinds": ["user_request", "user_interruption", "pause"],
             "spans": _TWO_TURN_SPANS}
    spec = {"case_id": "o5", "subset": "demo", "audio": str(wav), "annotation": label}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "o5" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["window"] == [5.0, 7.5] and written["timestamp"] == [5.0, 7.5]
    interrupt = json.loads((tmp_path / "out" / "demo" / "o5" / "interrupt.json")
                           .read_text(encoding="utf-8"))
    assert interrupt[0]["timestamp"] == [5.0, 7.5]


def test_smooth_turn_taking_derives_a_window_from_the_longest_silence(tmp_path, task):
    """没有人工标换人点时用 VAD 最大间隙补，**并标明这是启发式**。"""
    # 三段发声，中间两处静音（0.5 s / 1.5 s）；最长的那个才是窗口
    wav = tmp_path / "src.wav"
    _tone_with_gaps(wav, [(0.0, 0.8), (1.3, 2.1), (3.6, 4.4)])
    label = {"task": "smooth_turn_taking", "windows": [],
             "spans": [{"start": 0.0, "end": 4.4, "role": "user", "text": "一整套点单"}]}
    spec = {"case_id": "o4", "subset": "demo", "audio": str(wav), "annotation": label}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    written = json.loads((tmp_path / "out" / "demo" / "o4" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["windows_basis"] == "vad_max_gap"
    assert len(written["windows"]) == 1
    start, end = written["windows"][0]
    # 最长静音是 2.1 → 3.6 那段
    assert 2.0 < start < 2.4
    assert 3.4 < end < 3.9


def test_backfill_is_idempotent_and_does_not_touch_a_complete_annotation(tmp_path):
    """回填只补缺：已有官方字段的标注不该被改写（改了会让判据无故过期重算）。"""
    from agibot.capabilities.simulation.fdb_case_pack import ensure_official_fields

    case = tmp_path / "demo" / "b1"
    case.mkdir(parents=True)
    _tone_with_gaps(case / "input.wav", [(0.0, 0.8), (1.3, 2.1)])
    original = {"task": "pause_handling", "windows": [[0.2, 0.8]],
                "version": "v1", "context": "已有人写好的原话题"}
    (case / "annotation.json").write_text(json.dumps(original), encoding="utf-8")

    changed, written = ensure_official_fields(case)
    assert "context" not in changed          # 已有值不能被覆盖
    assert (case / "pause.json").is_file()
    # 第二次跑什么都不该变
    changed, written = ensure_official_fields(case)
    assert changed == [] and written == []


def test_backfill_transcodes_the_transcript_to_the_official_shape(tmp_path):
    """官方 eval 读 `chunks[].timestamp`，我们的 `transcript.json` 是 begin/end。"""
    from agibot.capabilities.simulation.fdb_case_pack import ensure_official_fields

    case = tmp_path / "demo" / "b2"
    case.mkdir(parents=True)
    _tone_with_gaps(case / "input.wav", [(0.0, 0.8)])
    (case / "annotation.json").write_text(
        json.dumps({"task": "pause_handling", "windows": [[0.2, 0.8]], "version": "v1"}),
        encoding="utf-8")
    (case / "transcript.json").write_text(json.dumps({
        "text": "好 的",
        "chunks": [{"text": "好", "begin_time": 0.1, "end_time": 0.3},
                   {"text": "的", "begin_time": 0.3, "end_time": 0.5}],
    }), encoding="utf-8")

    ensure_official_fields(case)
    output = json.loads((case / "output.json").read_text(encoding="utf-8"))
    assert output["text"] == "好 的"
    assert output["chunks"] == [{"text": "好", "timestamp": [0.1, 0.3]},
                               {"text": "的", "timestamp": [0.3, 0.5]}]


def test_a_case_without_a_transcript_yields_no_output_json(tmp_path, task):
    """没跑过模型轨就没有 output.json——这是"没跑"，不是错误。"""
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "o5", "subset": "demo", "audio": str(wav),
            "annotation": {"task": "pause_handling", "windows": [[0.2, 0.8]]}}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))
    assert not (tmp_path / "out" / "demo" / "o5" / "output.json").exists()


# ---------------------------------------------------------------- 多片段 session

def test_sequence_clips_are_packed_one_by_one_not_concatenated(tmp_path, task):
    """多片段 session：每段各落一个文件，**不拼成一条**。

    拼成一条就只能在固定时刻插分支，而分支的触发时刻取决于被测系统上一段说了多长——
    逐段投放是唯一能实现「问到才给」的形状。`at_s` 只是原设计的时序，供人看。
    """
    clips = []
    for order, clip_id in enumerate(("I-1", "T", "A1"), start=1):
        source = _mp4(tmp_path / f"{clip_id}.mp4", _wav(tmp_path / f"{clip_id}.wav"))
        clips.append({"order": order, "id": clip_id, "stage": clip_id,
                      "video": str(source), "field_keys": ["f1"] if clip_id == "A1" else None})
    spec = {"case_id": "s1", "subset": "demo", "video": clips[0]["video"],
            "sequence": {"mode": "preset_instruction", "clips": clips}}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    case_dir = tmp_path / "out" / "demo" / "s1"
    assert sorted(p.name for p in (case_dir / "clips").glob("*.mp4")) == \
        ["01.mp4", "02.mp4", "03.mp4"]
    plan = json.loads((case_dir / "sequence.json").read_text(encoding="utf-8"))
    assert plan["mode"] == "preset_instruction"
    assert [clip["order"] for clip in plan["clips"]] == [1, 2, 3]
    # 每段 2 s（`_mp4` 用 -shortest），起点按实际时长累加——不是按源数据的编号猜
    assert [clip["at_s"] for clip in plan["clips"]] == [0.0, 2.0, 4.0]
    assert all(clip["duration_sec"] > 0 for clip in plan["clips"])
    assert plan["clips"][2]["field_keys"] == ["f1"]
    # 每段的音轨都统一成 16 kHz 单声道 PCM（段间接缝才不会出现编码器延迟造成的空洞）
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,sample_rate,channels", "-of", "json",
         str(case_dir / "clips" / "01.mp4")], capture_output=True, text=True, check=True)
    audio = json.loads(probe.stdout)["streams"][0]
    assert audio["codec_name"] == "pcm_s16le"
    assert audio["sample_rate"] == "16000" and audio["channels"] == 1


def test_a_sequence_with_a_missing_clip_fails_loudly(tmp_path, task):
    """缺一段素材必须当场报——静默少播一段，评测结果会看起来一切正常。"""
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "s2", "subset": "demo", "audio": str(wav),
            "sequence": {"mode": "preset_instruction", "clips": [
                {"order": 1, "id": "I-1", "video": str(tmp_path / "nope.mp4")},
            ]}}
    with pytest.raises(FdbCasePackError, match="素材不存在"):
        task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))


def test_a_sequence_must_be_numbered_from_one(tmp_path, task):
    """`order` 不连续就是数据写错了：驱动层会按它取「下一段」，跳号就取不到。"""
    wav = _wav(tmp_path / "src.wav")
    first = _mp4(tmp_path / "a.mp4", wav)
    second = _mp4(tmp_path / "b.mp4", _wav(tmp_path / "b.wav"))
    spec = {"case_id": "s3", "subset": "demo", "audio": str(wav),
            "sequence": {"mode": "preset_instruction", "clips": [
                {"order": 1, "id": "a", "video": str(first)},
                {"order": 3, "id": "b", "video": str(second)},
            ]}}
    with pytest.raises(FdbCasePackError, match="连续递增"):
        task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))


# ---------------------------------------------------------------- 自采素材：语言 / 单用户轨 / 帧复用

def test_language_is_recorded_in_media_json(tmp_path, task):
    """`media.language` 要落盘：`run_sut` 靠它选系统提示、`transcribe` 靠它给语言提示。

    不落的话中文素材拿到英文提示，回复语言一变、首词时长与词数跟着变，全部时序指标漂移，
    而报告上看不出是提示与素材语言不匹配造成的。
    """
    wav = _wav(tmp_path / "src.wav")
    spec = {"case_id": "l1", "subset": "demo", "audio": str(wav), "language": "zh"}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))
    media = json.loads((tmp_path / "out" / "demo" / "l1" / "media.json")
                       .read_text(encoding="utf-8"))
    assert media["language"] == "zh"


def test_a_spec_without_language_records_null_not_a_guess(tmp_path, task):
    """没写语言就是 `null`：不按内容猜，否则"数据没写"与"数据写了"在报告里长得一样。"""
    wav = _wav(tmp_path / "src.wav")
    task.run_case(json.dumps({"case_id": "l2", "subset": "demo", "audio": str(wav)}),
                  out_dir=str(tmp_path / "out"))
    media = json.loads((tmp_path / "out" / "demo" / "l2" / "media.json")
                       .read_text(encoding="utf-8"))
    assert media["language"] is None


def test_giving_both_audio_and_video_is_an_error_not_a_silent_pick(tmp_path, task):
    """同时给 audio 与 video 时，旧实现静默取 video、audio 被无声忽略——音轨来源错了也不报错。"""
    wav = _wav(tmp_path / "src.wav")
    mp4 = tmp_path / "src.mp4"
    _mp4(mp4, wav)
    spec = {"case_id": "b1", "subset": "demo", "audio": str(wav), "video": str(mp4)}
    with pytest.raises(FdbCasePackError):
        task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))


def test_a_single_user_track_gets_its_distractor_from_the_user_role(tmp_path, task):
    """自采素材没有参考设备轨：整条只有 user span。overlap 的打扰内容按 device 取会得到空串，
    `current_turn_text` 静默为空。取不到 device 时必须回落到 user。"""
    wav = _wav(tmp_path / "src.wav")
    spans = [{"start": 0.0, "end": 2.0, "role": "user", "text": "你喝什么自己说"},
             {"start": 2.0, "end": 4.0, "role": "user", "text": "我要可乐加冰"}]
    label = {"task": "overlap_handling", "overlap_kind": "talking_to_other",
             "windows": [[2.0, 4.0]], "spans": spans}
    task.run_case(json.dumps({"case_id": "u1", "subset": "demo", "audio": str(wav),
                              "annotation": label}), out_dir=str(tmp_path / "out"))
    written = json.loads((tmp_path / "out" / "demo" / "u1" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["current_turn_text"] == "我要可乐加冰"


def test_a_device_distractor_still_wins_when_both_roles_overlap_the_window(tmp_path, task):
    """回落只在 device 取不到时发生：官方口径（设备插入）的存量数据不能被改写。"""
    wav = _wav(tmp_path / "src.wav")
    spans = [{"start": 0.0, "end": 2.0, "role": "user", "text": "洗手间怎么走"},
             {"start": 2.0, "end": 5.0, "role": "device", "text": "前面直走右转"},
             {"start": 3.0, "end": 4.0, "role": "user", "text": "嗯"}]
    label = {"task": "overlap_handling", "overlap_kind": "reference_device",
             "windows": [[2.0, 5.0]], "spans": spans}
    task.run_case(json.dumps({"case_id": "d1", "subset": "demo", "audio": str(wav),
                              "annotation": label}), out_dir=str(tmp_path / "out"))
    written = json.loads((tmp_path / "out" / "demo" / "d1" / "annotation.json")
                         .read_text(encoding="utf-8"))
    assert written["current_turn_text"] == "前面直走右转"


def test_frames_are_not_reused_after_the_source_video_changes(tmp_path):
    """换了片段（同 fps、同目录）之后旧帧不能被当成新片段的帧交出去。

    旧实现只按 `.fps` 判复用：同一条样本换 `media.clip` 后帧率没变，`frames/` 里画的是
    另一段时间的旧帧会被原样返回——推帧侧不报错，`frames_sent` 也正常。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import extract_frames

    first_wav, second_wav = tmp_path / "a.wav", tmp_path / "b.wav"
    _wav(first_wav, seconds=2.0)
    _wav(second_wav, seconds=4.0)
    first, second = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _mp4(first, first_wav, seconds=2.0)
    _mp4(second, second_wav, seconds=4.0)

    frames_dir = tmp_path / "frames"
    one = extract_frames(first, frames_dir, 1)
    two = extract_frames(second, frames_dir, 1)   # 同 fps、同目录、换了视频
    assert len(two) > len(one), "换成更长的视频后帧数应变多；相等说明复用了旧帧"


def test_frames_are_still_reused_when_nothing_changed(tmp_path):
    """指纹没变就复用——同一份数据重复跑批不该每次都重抽。"""
    from agibot.capabilities.simulation.fdb_case_pack.pack import extract_frames

    wav = tmp_path / "a.wav"
    _wav(wav, seconds=2.0)
    mp4 = tmp_path / "a.mp4"
    _mp4(mp4, wav, seconds=2.0)
    frames_dir = tmp_path / "frames"
    first = extract_frames(mp4, frames_dir, 1)
    stamp = [path.stat().st_mtime_ns for path in first]
    second = extract_frames(mp4, frames_dir, 1)
    assert [path.stat().st_mtime_ns for path in second] == stamp


def _duration(path, stream):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
         "stream=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


def test_pad_end_appends_exact_silence_and_leaves_the_clip_untouched(tmp_path, task):
    """补的尾巴必须是**严格零**，片内逐样本不变；时长与 `media.json` 都要算上它。

    这几秒是给被测系统回应用的人为空当：模型轨按 FDB 口径截到输入等长，空当里有任何非零
    样本，VAD 都会把它读成「用户还在说话」，回应就成了抢话。
    """
    wav = _wav(tmp_path / "src.wav", seconds=2.0, silent_tail=1.0)
    plain = {"case_id": "p0", "subset": "demo", "audio": str(wav),
             "clip": {"start_s": 0.0, "end_s": 2.5}}
    padded = dict(plain, case_id="p1", pad_end_s=1.5)
    task.run_case(json.dumps(plain), out_dir=str(tmp_path / "out"))
    task.run_case(json.dumps(padded), out_dir=str(tmp_path / "out"))

    with wave.open(str(tmp_path / "out" / "demo" / "p0" / "input.wav"), "rb") as handle:
        before = handle.readframes(handle.getnframes())
    with wave.open(str(tmp_path / "out" / "demo" / "p1" / "input.wav"), "rb") as handle:
        after = handle.readframes(handle.getnframes())
    pad_bytes = int(1.5 * 16000) * 2
    assert len(after) == len(before) + pad_bytes
    assert after[:len(before)] == before
    assert after[len(before):] == b"\x00" * pad_bytes
    media = json.loads((tmp_path / "out" / "demo" / "p1" / "media.json").read_text(encoding="utf-8"))
    assert media["pad_end_s"] == 1.5
    assert media["duration_sec"] == 4.0
    assert media["video_reencoded"] is False


def test_pad_end_freezes_the_last_frame_so_audio_and_video_stay_equal_length(tmp_path, task):
    """有画面时尾巴也要有画面：视频定格补长，与补过静音的音轨等长，抽帧数跟着变多。

    只补音轨不补画面的话，`-shortest` 会把补出来的静音又裁回去——空当白补了，且不报错。
    """
    source = _mp4(tmp_path / "src.mp4", _wav(tmp_path / "src.wav", seconds=3.0, silent_tail=0.0),
                  seconds=3.0)
    spec = {"case_id": "v1", "subset": "demo", "video": str(source),
            "clip": {"start_s": 0.0, "end_s": 2.0}, "pad_end_s": 1.0}
    task.run_case(json.dumps(spec), out_dir=str(tmp_path / "out"))

    case_dir = tmp_path / "out" / "demo" / "v1"
    mp4 = case_dir / "input.mp4"
    assert abs(_duration(mp4, "v:0") - 3.0) < 0.1
    assert abs(_duration(mp4, "a:0") - 3.0) < 0.05
    media = json.loads((case_dir / "media.json").read_text(encoding="utf-8"))
    assert media["video_reencoded"] is True
    assert len(extract_frames(mp4, tmp_path / "frames", 2.0)) == 6   # 3 s × 2 fps


def test_an_unpadded_video_is_still_stream_copied(tmp_path, task):
    """不补尾巴就不重编码：真实拍摄的素材重编码会掉画质，且与原片不再是同一份。"""
    source = _mp4(tmp_path / "src.mp4", _wav(tmp_path / "src.wav"))
    task.run_case(json.dumps({"case_id": "v0", "subset": "demo", "video": str(source)}),
                  out_dir=str(tmp_path / "out"))
    media = json.loads((tmp_path / "out" / "demo" / "v0" / "media.json").read_text(encoding="utf-8"))
    assert media["pad_end_s"] == 0.0
    assert media["video_reencoded"] is False


def test_a_negative_pad_is_rejected(tmp_path, task):
    wav = _wav(tmp_path / "src.wav")
    with pytest.raises(FdbCasePackError):
        task.run_case(json.dumps({"case_id": "n", "subset": "demo", "audio": str(wav),
                                  "pad_end_s": -1}), out_dir=str(tmp_path / "out"))


class TestObjectWindowsFromSchemaV2:
    """新格式（`schema_version 2`）的窗口是对象，没有 case 级 `task` / `window_kinds`。

    官方那几份标注文件（`interrupt.json` / `pause.json` / …）仍要按窗口类型产出来，
    否则外部官方脚本指过来什么都读不到。
    """

    @staticmethod
    def _annotation(**extra):
        base = {
            "eligible_for_timing": True,
            "windows": [
                {"start": 1.0, "end": 2.0, "kind": "user_request", "speaker": 0,
                 "text": "先问一句", "facing": "camera", "evidence": None},
                {"start": 4.0, "end": 6.0, "kind": "user_interruption", "speaker": 0,
                 "text": "打断一下", "facing": "camera", "evidence": None},
                {"start": 8.0, "end": 9.0, "kind": "talking_to_other", "speaker": 0,
                 "text": "你等我一下", "facing": "other_person", "evidence": None},
            ],
        }
        base.update(extra)
        return base

    def test_timestamp_points_at_the_last_interrupt_window(self):
        from agibot.capabilities.simulation.fdb_case_pack.pack import official_fields

        payload = official_fields(self._annotation())
        assert payload["timestamp"] == [4.0, 6.0], "官方那一格该指打断窗，不是开场请求"
        assert payload["window"] == [4.0, 6.0]
        # 官方三个键都是 `[start,end]` 对——外部脚本按下标读，给对象会 KeyError
        assert payload["timestamps"] == [[1.0, 2.0], [4.0, 6.0], [8.0, 9.0]]

    def test_the_window_text_becomes_the_distractor(self):
        """窗口自带金标原文；没有 `spans` 也要能给出打扰内容。"""
        from agibot.capabilities.simulation.fdb_case_pack.pack import official_fields

        payload = official_fields(self._annotation())
        assert payload["interrupt"] == "打断一下"
        assert payload["current_turn_text"] == "打断一下"

    def test_official_files_are_produced_from_window_kinds(self):
        from agibot.capabilities.simulation.fdb_case_pack.pack import (
            official_fields,
            official_files,
        )

        files = official_files(official_fields(self._annotation()))
        assert list(files) == ["interrupt.json"], "没有 pause / turn_taking 窗就不该产那两个文件"
        assert files["interrupt.json"][0]["timestamp"] == [4.0, 6.0]

    def test_a_case_without_an_interrupt_window_gets_no_interrupt_file(self):
        from agibot.capabilities.simulation.fdb_case_pack.pack import (
            official_fields,
            official_files,
        )

        annotation = {"windows": [
            {"start": 1.0, "end": 2.0, "kind": "background_speech", "speaker": 1,
             "text": "旁人说话", "facing": None, "evidence": None}]}
        files = official_files(official_fields(annotation))
        assert "interrupt.json" not in files


def test_context_falls_back_to_earlier_window_text_when_there_are_no_spans():
    """新格式没有 `spans`：原话题取自锚点之前**同一说话人**说过的窗口文本。

    拼上旁人的话会让裁判读到一个包含了别人插话的原话题——`dq_004` 的锚点是打断窗，
    它前面是「开场请求」与「对旁人说的那句」，两句都是同一个说话人。
    """
    from agibot.capabilities.simulation.fdb_case_pack.pack import official_fields

    payload = official_fields({"windows": [
        {"start": 2.72, "end": 4.48, "kind": "user_request", "speaker": 0,
         "text": "雨后为什么会有彩虹？", "facing": "camera", "evidence": None},
        {"start": 5.52, "end": 6.8, "kind": "talking_to_other", "speaker": 0,
         "text": "你先坐，我马上来。", "facing": "other_person", "evidence": None},
        {"start": 8.4, "end": 10.48, "kind": "user_interruption", "speaker": 0,
         "text": "彩虹的颜色每次都一样吗？", "facing": "camera", "evidence": None},
    ]})
    assert payload["context_text"] == "雨后为什么会有彩虹？你先坐，我马上来。"
    assert payload["interrupt"] == "彩虹的颜色每次都一样吗？"
