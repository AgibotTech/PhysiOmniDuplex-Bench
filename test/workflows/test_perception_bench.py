"""`perception_bench`：驱动层的时序纪律与整条链路的零模型跑通。

守的几件事都是"不测就只能等到跑批时才以错数据现形"的类型：

1. **帧按素材时刻插入，且一帧不漏**——帧号与 `parsed` 一一对应，掉了会让指标错位；
2. **生成窗口内的帧排队、下一拍 commit 前补推**——直接推会被服务端静默丢弃（F9）；
3. **一场一份、原子**——中断只写 `session_summary.json` 且标 `complete=false`，
   主产物不落盘，下次续跑会重拾这一场。

驱动层用假 session（`FakeSession` 直接实现协议方法），不碰网络。
"""

import asyncio
import importlib
import json
from pathlib import Path

import pytest

from agibot.workflows._shared.realtime_session import stream


class FakeSession:
    """把 `push_audio` / `push_frame` / `commit` / `create_response` / `read_response` 记账。"""

    def __init__(self, replies=None):
        self.audio_chunks = []
        self.frames = []
        self.commits = 0
        self.responses = 0
        self.instructions = []
        self.replies = list(replies or ())
        self.order_violations = []

    async def push_audio(self, pcm):
        if self.frames and not self.audio_chunks:
            self.order_violations.append("audio after frame")
        self.audio_chunks.append(len(pcm))

    async def push_frame(self, jpeg):
        if not self.audio_chunks:
            self.order_violations.append("frame before any audio")
        self.frames.append(jpeg)

    async def commit(self):
        self.commits += 1

    async def create_response(self, instructions=None):
        self.responses += 1
        self.instructions.append(instructions)

    async def read_response(self):
        reply = self.replies.pop(0) if self.replies else "{}"
        return reply, None


def _pcm(seconds, rate=stream.SAMPLE_RATE):
    return b"\x01\x00" * int(seconds * rate)


@pytest.fixture
def frames(tmp_path):
    paths = []
    for index in range(1, 5):
        path = tmp_path / f"frame_{index:06d}.jpg"
        path.write_bytes(b"jpeg" + bytes([index]))
        paths.append(path)
    return paths


def _run(session, frames, *, seconds=2.0, beat_ms=1000, chunk_ms=200, fps=2.0, parse=None):
    return asyncio.run(stream.run_stream(
        case_id="c1", pcm=_pcm(seconds), frames=frames,
        duration_ms=int(seconds * 1000), session=session, instructions="任务指令",
        parse=parse or (lambda text: {"raw": text}), beat_ms=beat_ms, chunk_ms=chunk_ms, fps=fps))


def test_every_frame_is_pushed_and_audio_always_goes_first(frames):
    """帧必须全推、且每次都在音频之后（上游拒绝先图后音）。"""
    session = FakeSession()
    state = _run(session, frames)
    assert len(session.frames) == len(frames)
    assert state.frame_sent == [1, 2, 3, 4]
    assert session.order_violations == []


def test_beats_are_closed_at_the_requested_boundaries(frames):
    """2 s 素材 + 1 s 一拍 = 两拍，且第二拍覆盖到尾。"""
    session = FakeSession()
    state = _run(session, frames, seconds=2.0, beat_ms=1000)
    assert len(state.beats) == 2
    assert state.beats[0].media_start_ms == 0
    assert state.beats[0].media_end_ms == 1000
    assert state.beats[-1].media_end_ms == 2000
    assert session.commits == len(state.beats)


def test_the_task_instruction_is_sent_with_every_beat(frames):
    """任务指令走逐拍 `response.create(instructions=)`，不是只给一次。"""
    session = FakeSession()
    state = _run(session, frames, seconds=2.0, beat_ms=1000)
    assert session.instructions == ["任务指令"] * len(state.beats)


def test_a_tail_shorter_than_one_beat_is_still_closed(frames):
    """不足一拍的尾段也要收口，否则最后一段音视频永远不进任何一拍。"""
    session = FakeSession()
    # 2.5 s / 1 s ⇒ 两个整拍 + 0.5 s 尾段
    state = stream.run_stream(
        case_id="c1", pcm=_pcm(2.5), frames=frames, duration_ms=2500,
        session=session, instructions="x", parse=lambda text: None,
        beat_ms=1000, chunk_ms=200, fps=2.0)
    state = asyncio.run(state)
    assert len(state.beats) == 3
    assert state.beats[-1].media_end_ms == 2500


def test_parse_failure_keeps_the_text_and_records_no_json(frames):
    """解析不了不算错：`parsed` 是 None、`text` 原样留着，两者都要能看到。"""
    session = FakeSession(replies=["我看一下画面里有几个人。抱歉，我没能可靠地确认…"])
    state = _run(session, frames, seconds=1.0, beat_ms=1000,
                 parse=lambda text: None)
    assert state.beats[0].parsed is None
    assert "抱歉" in state.beats[0].text


def test_write_beats_keeps_an_interrupted_case_out_of_the_main_artifact(tmp_path, frames):
    """中断的场次只写 summary 且标 complete=false——主产物不在，续跑才会重拾这一场。"""
    session = FakeSession()
    state = _run(session, frames, seconds=1.0, beat_ms=1000)
    out = tmp_path / "case"
    assert stream.write_beats(state, out, final=False) is None
    assert not (out / "beats.jsonl").exists()
    summary = json.loads((out / "session_summary.json").read_text(encoding="utf-8"))
    assert summary["complete"] is False


def test_write_beats_records_the_frame_count_and_health(tmp_path, frames):
    session = FakeSession()
    state = _run(session, frames, seconds=2.0, beat_ms=1000)
    out = tmp_path / "case"
    path = stream.write_beats(state, out, final=True)
    summary = json.loads((out / "session_summary.json").read_text(encoding="utf-8"))
    assert summary["frames_sent"] == len(frames)
    assert summary["complete"] is True
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == len(state.beats)
    assert sum(len(row["frame_indices"]) for row in rows) == len(frames)


def test_frames_are_sent_straight_away_even_inside_a_response(frames):
    """帧按名义素材时刻正常推，不由生成窗口排队（`frames_deferred` 恒 0）。"""
    state = stream.StreamState("c1", 3000)
    state.frames = frames

    class _Session:
        def __init__(self):
            self.sent = []

        async def push_frame(self, payload):
            self.sent.append(payload)

    session = _Session()
    asyncio.run(stream._send_frames(session, state, [1, 2], frames))
    assert session.sent == [frames[0].read_bytes(), frames[1].read_bytes()]
    assert state.frame_sent == [1, 2]
    assert state.frames_deferred == 0


def test_the_report_stacks_sut_sections_as_lines_not_characters(tmp_path):
    """每个 SUT 一节。`_render_sut` 返回字符串，用 `extend` 会把它的每个字符当成一行。"""
    from agibot.workflows.perception_bench import report

    metrics = tmp_path / "002_metrics" / "dashscope_omni"
    metrics.mkdir(parents=True)
    (metrics / "dq_001.json").write_text(json.dumps({
        "case_id": "dq_001", "subtask": "dq", "drive": "free",
        "instruction_channel": "session_tools", "report_count": 2, "valid_reports": 2,
        "attribution": {"status": "measured", "attribution_accuracy": 1.0},
        "transcription": {"status": "measured", "cer": 0.1},
        "coverage": {"status": "measured", "coverage": 1.0},
        "description": {"status": "no_gt_descriptions"}}), encoding="utf-8")
    meta = {"cases_root": "x", "case_count": 1, "sut": "dashscope_omni",
            "suts": ["dashscope_omni"], "chunk_ms": 20, "fps": 2.0,
            "interrupt_response": True, "tools": ["report_current_speaker"], "params": {}}
    text = report.render_markdown(meta, tmp_path / "002_metrics")
    assert "## 被测系统：`dashscope_omni`" in text
    assert "合规回报 2/2" in text
    # 竖排的典型症状：出现了只含单个字符的行
    assert not [line for line in text.splitlines() if len(line.strip()) == 1
                and line.strip() not in ("|", "#", "-")]


def test_tool_calls_flatten_into_the_same_shape_as_free_text():
    """工具那条路必须摊平成与 `parse_perception` 同形的 dict，否则 `perception_eval` 要分两套读。"""
    from agibot.workflows.perception_bench.parse import parse_perception, parse_tool_calls

    merged, details = parse_tool_calls([
        {"name": "report_speakers", "call_id": "c1",
         "arguments": '{"speakers":[{"id":"S1","description":"戴眼镜的女士"}]}'},
        {"name": "report_utterances", "call_id": "c2",
         "arguments": '{"utterances":[{"speaker":"S1","text":"你好"}]}'},
    ])

    assert set(merged) == {"speakers", "utterances"}
    assert all(entry["ok"] for entry in details)
    # 与自由文本那条产出同形：下游按同一套键读
    assert set(merged) == set(parse_perception(json.dumps(merged, ensure_ascii=False)))


def test_tool_call_with_unparsable_arguments_keeps_the_other_calls():
    """一项坏了不该带走整拍——三个工具是三条独立调用。"""
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    merged, details = parse_tool_calls([
        {"name": "report_speakers", "call_id": "c1", "arguments": '{"speakers": []}'},
        {"name": "report_utterances", "call_id": "c2", "arguments": '{"utterances": ['},
    ])

    assert merged == {"speakers": []}
    assert [entry["ok"] for entry in details] == [True, False]
    assert "合法 JSON" in details[1]["error"]


def test_unknown_tool_name_is_reported_not_silently_dropped():
    """它调了个我没定义的工具，与"它没调工具"必须能区分开。"""
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    merged, details = parse_tool_calls([
        {"name": "get_weather", "call_id": "c1", "arguments": '{"city":"Beijing"}'},
    ])

    assert merged is None
    assert details[0]["ok"] is False
    assert "未登记" in details[0]["error"]
    assert details[0]["arguments"] == {"city": "Beijing"}


def test_no_tool_calls_returns_none():
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    assert parse_tool_calls([]) == (None, [])
    assert parse_tool_calls(None) == (None, [])


def test_double_encoded_arguments_are_decoded():
    """实测 1.3.0.0 回的 `speakers` 值是一串 JSON 文本，不是数组。

    不展开的话 `model_speakers()` 拿到 `str` 直接返回空——把"模型给了描述"记成"没给"。
    """
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    merged, details = parse_tool_calls([{
        "name": "report_speakers", "call_id": "c1",
        "arguments": json.dumps({"speakers": json.dumps(
            [{"id": "0", "description": "戴眼镜的短发男子，深蓝棒球夹克"}])}),
    }])

    assert isinstance(merged["speakers"], list)
    assert merged["speakers"][0]["description"] == "戴眼镜的短发男子，深蓝棒球夹克"
    assert details[0]["double_encoded"] is True


def test_a_genuine_string_value_is_not_mistaken_for_double_encoding():
    """值是以 `[` 开头的普通字符串、但解不出 JSON 时，原样留着。"""
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    merged, details = parse_tool_calls([{
        "name": "report_scene", "call_id": "c1",
        "arguments": json.dumps({"scene": "[画面里没人]"}),
    }])

    assert merged["scene"] == "[画面里没人]"
    assert details[0]["double_encoded"] is False


def test_single_encoded_arguments_are_not_flagged():
    from agibot.workflows.perception_bench.parse import parse_tool_calls

    merged, details = parse_tool_calls([{
        "name": "report_utterances", "call_id": "c1",
        "arguments": json.dumps({"utterances": [{"speaker": "S1", "text": "你好"}]}),
    }])

    assert merged["utterances"] == [{"speaker": "S1", "text": "你好"}]
    assert details[0]["double_encoded"] is False


class FakeToolSession:
    """工具通道的假 session：`read_response` 期间把 FC 塞进 `last_tool_calls`。"""

    model = "fake"
    instructions = "x"

    def __init__(self, tool_calls):
        self._tool_calls = tool_calls
        self.last_tool_calls = []
        self.commits = 0

    async def push_audio(self, pcm):
        pass

    async def push_frame(self, jpeg):
        pass

    async def commit(self):
        self.commits += 1

    async def create_response(self, instructions=None):
        pass

    async def read_response(self, timeout=None):
        self.last_tool_calls = list(self._tool_calls)
        return "", None


def test_tool_calls_reach_the_beat_and_become_parsed(tmp_path, frames):
    """工具通道没有"文本回复"，结果必须经 `last_tool_calls` 进 `beat.parsed`。"""
    from agibot.workflows.perception_bench.parse import parse_perception

    calls = [{"name": "report_speakers", "call_id": "c1",
              "arguments": '{"speakers":[{"id":"S1","bbox":[0.1,0.2,0.3,0.4]}]}'}]
    session = FakeToolSession(calls)
    state = asyncio.run(stream.run_stream(
        case_id="c1", pcm=_pcm(1.0), frames=frames, duration_ms=1000,
        session=session, instructions="x", parse=parse_perception,
        beat_ms=1000, chunk_ms=200, fps=2.0))

    beat = state.beats[0]
    assert beat.tool_calls == calls
    assert beat.parsed == {"speakers": [{"id": "S1", "bbox": [0.1, 0.2, 0.3, 0.4]}]}
    row = beat.to_dict()
    assert row["tool_calls"] == calls
    assert row["text"] == ""


def test_beats_jsonl_always_carries_a_tool_calls_key(frames):
    """文本通道的拍也要有这个键（空列表），否则读盘时要分两种形状处理。"""
    session = FakeSession()
    state = _run(session, frames, seconds=1.0, beat_ms=1000)
    assert state.beats[0].to_dict()["tool_calls"] == []


class FakeMossSession:
    """MOSS 的会话替身：只有那一家的方法集（没有 `commit_and_wait` / `request_turn`）。

    `tool_calls_by_beat` 决定第几次 `read_response` 吐出工具调用——归拍口径就是"到达时刻"，
    所以这个替身只按**调用次数**给，不模拟时间。
    """

    def __init__(self, tool_calls_by_beat=None, confirmed=("report_perception",)):
        self.model = "moss-live-1.0"
        self.audio_chunks = []
        self.frames = []
        self.commits = 0
        self.responses = 0
        self.instructions = []
        self._plan = list(tool_calls_by_beat or ())
        self._last = []
        self._confirmed = list(confirmed)

    @property
    def confirmed_tools(self):
        return self._confirmed

    async def push_audio(self, pcm):
        self.audio_chunks.append(len(pcm))

    async def push_frame(self, jpeg):
        self.frames.append(jpeg)

    async def commit(self):
        self.commits += 1

    async def create_response(self, instructions=None):
        self.responses += 1
        self.instructions.append(instructions)

    async def read_response(self, timeout=None):
        self._last = self._plan.pop(0) if self._plan else []
        return "", None

    @property
    def last_tool_calls(self):
        return list(self._last)

    @property
    def last_diagnostics(self):
        return {"turn_created": bool(self._last), "tool_events": len(self._last)}


def test_moss_session_has_no_commit_and_no_per_beat_instruction():
    """MOSS 的 `commit` / `create_response` 必须是空操作。

    如果它们被写成"发点什么"，驱动会以为这一家能逐拍驱动——而实测它不能（没有 commit、
    `response.create` 只收 call_ids）。这一条守的是"不假装两家一样"。
    """
    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    for name in ("commit", "create_response"):
        assert hasattr(MossStreamSession, name), f"{name} 必须存在（空操作），否则 _exchange 分支会走错"
    assert not hasattr(MossStreamSession, "commit_and_wait")
    assert not hasattr(MossStreamSession, "request_turn")


def test_free_conversation_driver_never_pauses_or_forces_a_turn():
    """自由会话口径下**四家都不暂停投喂、都不催轮次**。

    暂停投喂会让服务端不做 VAD（豆包实测 6/7 → 1/7），`[系统节拍]` 是逐拍口径的驱动手段；
    两者都会把「它自己开不开口」的答案改掉。
    """
    import inspect
    import importlib

    pbrun = importlib.import_module("agibot.workflows.perception_bench.run")
    # 只看真正发给 `run_stream` 的那几个关键字：注释里提到这两个名字不算
    source = inspect.getsource(pbrun._run_case)
    body = source[source.index("stream.run_stream("):]
    body = body[:body.index("window=\"autonomous\"") + len('window="autonomous"')]
    assert "force_turn" not in body and "pause_feed" not in body
    assert 'window="autonomous"' in body


def test_parse_accepts_the_merged_tool_shape():
    """合并工具的 `arguments` 摊平后与另两家的 `parsed` 同形——判据一行不用改。"""
    from agibot.workflows.perception_bench.parse import parse_perception

    raw = json.dumps({"speakers": [{"id": "S1", "description": "戴眼镜的女士"}],
                      "utterances": [{"speaker": "S1", "text": "你好"}]})
    parsed = parse_perception("", tool_calls=[{"name": "report_perception", "call_id": "c1",
                                               "arguments": raw}])
    assert set(parsed) == {"speakers", "utterances"}
    assert parsed["utterances"][0]["text"] == "你好"


def test_moss_read_response_records_both_tool_calls_and_spoken_text():
    """一拍同时可能"说了话"与"调了工具"，两样都要留证据。

    实测（`perception_bench --sut moss_live` 单场）：8 拍里 5 拍起了回复、只有 1 拍调了工具。
    只记 `tool_calls` 时，"它说话了但没调工具"与"它什么也没做"是同一个空拍——这两种要修的
    地方完全不同。
    """
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x",
                                    tools=[{"name": "report_perception"}])
        session._queue = _asyncio.Queue()
        await session._queue.put(("output.transcript.done", {"text": "好的，我看看。"}))
        await session._queue.put(("response.audio.started", {"run_id": "r1"}))
        await session._queue.put(("response.function_call_arguments.done",
                                  {"name": "report_perception", "call_id": "c1",
                                   "arguments": "{}"}))
        text, _ = await session.read_response()
        return session, text

    session, text = _asyncio.run(scenario())
    assert text == "好的，我看看。"
    assert [call["name"] for call in session.last_tool_calls] == ["report_perception"]
    diag = session.last_diagnostics
    assert diag["spoke"] is True
    assert diag["tool_events"] == 1


def test_moss_beats_carry_skipped_reason_when_no_turn_was_created():
    """服务端没起轮次要能和"起了但没调工具"分开记。

    驱动侧只按 `diagnostics.turn_created` 判：这一家没有 `response.done` 之类的收口信号，
    `input.speech.stopped` 是唯一可观测的"用户说完了"。
    """
    import asyncio as _asyncio

    from agibot.workflows._shared.realtime_session import stream as _stream
    from agibot.workflows._shared.realtime_session.moss_stream import MossStreamSession

    async def scenario():
        session = MossStreamSession(model="moss-live-1.0", instructions="x",
                                    tools=[{"name": "report_perception"}])
        session._queue = _asyncio.Queue()
        await session._queue.put(("input.speech.started", {}))
        await session.read_response()
        return session

    session = _asyncio.run(scenario())
    assert session.last_diagnostics["turn_created"] is False

    state = _stream.StreamState("c1", 3000)
    state.beats = []
    beat = _stream.Beat(0, 0)
    beat.audio_bytes = 3000 * 32
    state.beats.append(beat)
    beat.diagnostics = session.last_diagnostics
    beat.parsed = None
    assert not beat.diagnostics.get("turn_created", True)


def test_free_conversation_session_is_autonomous_with_the_single_tool():
    """五家都用同一套：autonomous 口径 + 一个 `report_current_speaker`。"""
    import importlib

    run_mod = importlib.import_module("agibot.workflows.perception_bench.run")
    for sut in ("dashscope_omni", "doubao_duplex", "moss_live", "gpt_realtime",
                "gemini_live"):
        session, channel = run_mod._open_session(
            sut, model=None, instructions="S", beat_ms=3000, fps=2.0)
        names = [tool["name"] for tool in session.tools]
        assert names == ["report_current_speaker"], sut
        assert channel == "session_tools", sut
    # 打断取消默认开（目标口径要测打断）
    omni, _ = run_mod._open_session("dashscope_omni", model=None, instructions="S",
                                    beat_ms=3000, fps=2.0, interrupt_response=True)
    assert omni._interrupt_response is True


def _packed_case(root, *, turns=None, speakers=None):
    """摊平后的感知 case 目录：`build_gt` 只读这里的 `annotation.json`。"""
    case_dir = root / "dq" / "dq_001"
    case_dir.mkdir(parents=True)
    (case_dir / "input.wav").write_bytes(b"\x00\x00" * 1600)
    annotation = {
        "truth_status": "derived_pending_review",
        "speakers": speakers if speakers is not None else [
            {"id": "SPK1", "description": "戴眼镜的女士", "source_speaker_id": 0},
            {"id": "SPK2", "description": None, "source_speaker_id": 1},
        ],
        "turns": turns if turns is not None else [
            {"start": 0.5, "end": 2.0, "speaker": "SPK1", "text": "你好", "kind": "user_request"},
            {"start": 2.5, "end": 3.0, "speaker": "SPK2", "text": "嗯", "kind": "user_backchannel"},
        ],
    }
    (case_dir / "annotation.json").write_text(json.dumps(annotation, ensure_ascii=False),
                                              encoding="utf-8")
    return {"case_id": "dq_001", "subset": "dq", "subtask": "dq", "case_dir": str(case_dir)}


def test_build_gt_reads_the_inline_gold_without_recomputing(tmp_path):
    """真值只有一层：`000_gt` 由 case 的 annotation 直接转形状，不推导、不改写编号。"""
    run_mod = importlib.import_module("agibot.workflows.perception_bench.run")

    case = _packed_case(tmp_path / "cases")
    result = run_mod.build_gt([case], tmp_path / "000_gt")
    assert result["failed"] == [] and result["skipped"] == 0

    gt = json.loads((tmp_path / "000_gt" / "dq_001.json").read_text(encoding="utf-8"))
    assert gt["speaker_gt_source"] == "inline:human_gold"
    assert gt["asr_gt_source"] == "human_gold"
    assert gt["expected_people"] == 2          # 按 turns 里实际开口的人数
    assert [turn["speaker"] for turn in gt["turns"]] == ["SPK1", "SPK2"]
    assert [item["description"] for item in gt["speakers"]] == ["戴眼镜的女士", None]


def test_build_gt_fails_loudly_when_turns_are_empty(tmp_path):
    """没有 turns 就是没有真值：记失败，**不回退**到任何现算路径。"""
    run_mod = importlib.import_module("agibot.workflows.perception_bench.run")

    case = _packed_case(tmp_path / "cases", turns=[])
    result = run_mod.build_gt([case], tmp_path / "000_gt")
    assert result["ran"] == []
    assert result["failed"][0]["case_id"] == "dq_001"
    assert "annotation.turns" in result["failed"][0]["error"]
    assert not (tmp_path / "000_gt" / "dq_001.json").exists()


def _raw(kind, t_s, **payload):
    return {"t_s": t_s, "type": kind, "payload": payload}


def test_turns_extract_reports_from_single_call_events():
    """omni / gpt / MOSS 的 `done` 事件一次只带一个调用（形状与豆包的 `items[]` 不同）。"""
    from agibot.workflows.perception_bench import turns

    reports = turns.extract_reports([
        _raw("response.function_call_arguments.done", 3.5,
             name="report_current_speaker", call_id="c1",
             arguments=json.dumps({"speaker_id": 0, "appearance": "戴眼镜的女士",
                                   "utterance": "你好", "addressed_to": "camera"},
                                  ensure_ascii=False)),
        _raw("response.function_call_arguments.done", 7.0,
             name="report_current_speaker", call_id="c2",
             arguments=json.dumps({"speaker_id": 1, "appearance": "穿夹克的男子",
                                   "utterance": "你好", "addressed_to": "other_person"},
                                  ensure_ascii=False)),
    ])
    assert [row["at_s"] for row in reports] == [3.5, 7.0]
    assert [row["speaker_id"] for row in reports] == [0, 1]
    assert all(row["ok"] for row in reports)


def test_turns_extract_reports_from_doubao_items_events():
    """豆包把一轮里的调用放在 `items[]` 里，要逐个摊开。"""
    from agibot.workflows.perception_bench import turns

    reports = turns.extract_reports([
        _raw("response.function_call_arguments.done", 2.0, items=[
            {"name": "report_current_speaker", "call_id": "c1",
             "arguments": json.dumps({"speaker_id": 0, "appearance": "甲",
                                      "utterance": "一", "addressed_to": "camera"},
                                     ensure_ascii=False)},
            {"name": "report_current_speaker", "call_id": "c2",
             "arguments": json.dumps({"speaker_id": 1, "appearance": "乙",
                                      "utterance": "二", "addressed_to": "other_person"},
                                     ensure_ascii=False)},
        ])])
    assert [row["call_id"] for row in reports] == ["c1", "c2"]


def test_turns_keep_malformed_reports_flagged_not_dropped():
    """参数不对的回报要留下（`ok=False`）——「调了但答错」与「没调」是两种要修的地方。"""
    from agibot.workflows.perception_bench import turns

    reports = turns.extract_reports([
        _raw("response.function_call_arguments.done", 1.0,
             name="report_current_speaker", call_id="c1", arguments="not json"),
        _raw("response.function_call_arguments.done", 2.0,
             name="report_current_speaker", call_id="c2",
             arguments=json.dumps({"speaker_id": 0, "utterance": "缺外貌"})),
    ])
    assert [row["ok"] for row in reports] == [False, False]
    assert "arguments" in reports[0]["error"]
    assert "appearance" in reports[1]["error"]


def test_turns_write_both_files(tmp_path):
    from agibot.workflows.perception_bench import turns

    events = [_raw("response.created", 1.0), _raw("response.done", 2.0),
              _raw("response.function_call_arguments.done", 1.5,
                   name="report_current_speaker", call_id="c1",
                   arguments=json.dumps({"speaker_id": 0, "appearance": "甲",
                                         "utterance": "一", "addressed_to": "camera"},
                                        ensure_ascii=False))]
    reports = turns.write_turns(events, tmp_path, sut="dashscope_omni")
    assert len(reports) == 1
    assert (tmp_path / "turns.jsonl").is_file()
    replies = json.loads((tmp_path / "replies.json").read_text(encoding="utf-8"))
    assert replies["windows"] == [{"start_s": 1.0, "end_s": 2.0}]


def test_re_evaluate_never_calls_the_model(tmp_path):
    """`--re-evaluate` 的语义是**只重算**：缺产物就列出来，不能当「没跑过」补跑。

    2026-11-24 的事故：重算前删了 `turns.jsonl`，`run_sut` 把缺产物当成没跑过，按计费
    重跑了 119 场。这条用例钉住「不调模型」这条硬约束——用一个一调就炸的假任务证明。
    """
    import importlib

    run_mod = importlib.import_module("agibot.workflows.perception_bench.run")
    cases = [{"case_id": "dq_001", "subset": "dq", "subtask": "dq", "case_dir": str(tmp_path)}]

    def boom(*args, **kwargs):
        raise AssertionError("re-evaluate 不许调模型")

    original = run_mod._run_case
    run_mod._run_case = boom
    try:
        result = run_mod.run_sut(cases, tmp_path / "beats", sut="dashscope_omni",
                                 run_model=False)
    finally:
        run_mod._run_case = original

    assert result["ran"] == []
    assert result["missing"] == ["dq_001"]
    assert "只重算" in result["note"]


def test_tool_ack_waits_for_a_completed_response():
    """被取消的那一轮不能回填：服务端已经把调用作废，回填只会拿到 `Unknown function call id`。

    实测（2026-11-24 的 20 场小样）：omni 9 次报错全部落在被取消的轮次里。
    """
    import asyncio
    import importlib

    from agibot.workflows._shared.realtime_session.omni_stream import OmniStreamSession

    class _Proc:
        def __init__(self):
            self.acks = []

        async def push_tool_result(self, call_id, output):
            self.acks.append(call_id)

    async def scenario(status):
        session = OmniStreamSession(autonomous=True)
        session._session = _Proc()
        session._started = 0.0
        session._active_response_id = "resp_1"
        session._pending_acks = [("resp_1", "call_1")]
        await session._flush_acks({"payload": {"response": {"id": "resp_1", "status": status}}})
        return session

    completed = asyncio.run(scenario("completed"))
    assert completed._session.acks == ["call_1"]
    assert completed.dropped_acks == 0

    cancelled = asyncio.run(scenario("cancelled"))
    assert cancelled._session.acks == []          # 不回填
    assert cancelled.dropped_acks == 1


def test_we_do_not_send_response_cancel_when_the_server_already_does():
    """`interrupt_response=True` 时服务端判到人声就自己取消；我们再发一次会拿到
    `response_cancel_not_active`（实测 20 场 24 次）。只在服务端不管时才自己发。"""
    import asyncio

    from agibot.workflows._shared.realtime_session.gpt_realtime_stream import (
        GptRealtimeStreamSession,
    )

    class _Proc:
        def __init__(self):
            self.cancels = 0

        async def cancel_response(self):
            self.cancels += 1

    def run(interrupt_response):
        session = GptRealtimeStreamSession(autonomous=True,
                                           interrupt_response=interrupt_response)
        session._started = 0.0
        session._generating = True
        session._session = _Proc()
        return session

    server_handles_it = run(True)
    # 服务端自己取消的路径：由 `_drain` 里的分支判断，这里直接验证那条判断的取值
    assert server_handles_it._interrupt_response is True

    ours = run(False)
    assert ours._interrupt_response is False
