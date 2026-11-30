"""`object_perception_bench`：判据、回报抽取、末帧与 cue 的驱动层纪律。

守的几件事都是「不测就只能等到跑批时才以错数据现形」的类型：

1. **没答与答错分开**——`status != measured` 时 `iou` 是 `null`，不是 0；
2. **cue 之前的抢答不算数**——评的是它对问句的回答，抢答单列；
3. **末帧必须是推给模型的最后一张画面**，且先于 cue 的第一块音频推出——真值框标在末帧上，
   帧错位会让 IoU 量到的不是定位；
4. **一场一份、原子**——中途失败不落主产物；
5. **坐标是 0～1000 归一化**（2026-11-27 起），判据换算成像素才算 IoU；违约（按像素作答）
   由 `iou_if_pixels` 检测出来。

驱动层用假 session（直接实现协议方法），不碰网络。
"""

import asyncio
import importlib
import json
import time
from pathlib import Path

import pytest

from agibot.workflows._shared.realtime_session import stream
from test.conftest import requires_cases, CASES_ROOT

obj = importlib.import_module("agibot.workflows.object_perception_bench.run")
ev = importlib.import_module("agibot.capabilities.evaluation.object_box_eval.evaluate")
turns_mod = importlib.import_module("agibot.workflows.object_perception_bench.turns")
rep = importlib.import_module("agibot.workflows.object_perception_bench.report")

#: 真值是**像素**框（标注工具量的）。这一条取一个能整除到 0～1000 的位置，
#: 好让测试里能写出「归一化 → 像素」的无损往返：160/640 = 250/1000、320/640 = 500/1000。
TRUTH = {"case_id": "t", "bbox_xyxy": [160, 100, 320, 200], "width": 640, "height": 400}
#: `TRUTH` 在 0～1000 归一化下的同一位置——模型应当报出来的那一组数。
NORM = [250, 250, 500, 500]


def _report(bbox, at_s=10.0, ok=True, error=None):
    return {"at_s": at_s, "call_id": "c", "tool": "report_object_bbox", "ok": ok,
            "bbox_xyxy": bbox, "error": error, "cancelled": False}


# ---------------------------------------------------------------- IoU 与判据

def test_iou_of_identical_boxes_is_one_and_disjoint_is_zero():
    assert ev.iou_xyxy([0, 0, 10, 10], [0, 0, 10, 10]) == 1.0
    assert ev.iou_xyxy([0, 0, 10, 10], [20, 20, 30, 30]) == 0.0


def test_iou_known_value():
    # 两个 10x10 的框重叠 5x10 = 50；并集 150
    assert ev.iou_xyxy([0, 0, 10, 10], [5, 0, 15, 10]) == pytest.approx(50 / 150)


def test_degenerate_boxes_do_not_raise():
    assert ev.iou_xyxy([5, 5, 5, 5], [0, 0, 10, 10]) == 0.0


def test_no_report_is_not_iou_zero():
    """没调工具 ≠ 答了个 IoU=0 的框：前者是 instruction following，后者才是定位。"""
    metrics = ev.evaluate_case(TRUTH, [], cue_start_s=5.0)
    assert metrics["status"] == "no_report"
    assert metrics["iou"] is None
    assert metrics["hit@0.5"] is False


def test_invalid_report_is_kept_apart_from_a_wrong_box():
    bad = _report(None, ok=False, error="arguments 不是合法 JSON 对象")
    metrics = ev.evaluate_case(TRUTH, [bad], cue_start_s=5.0)
    assert metrics["status"] == "invalid_report"
    assert metrics["iou"] is None
    assert "合法 JSON" in metrics["error"]


@pytest.mark.parametrize("raw", [[1, 2, 3], [1, 2, 3, "x"], [10, 10, 5, 50], [10, 10, 50, 10],
                                 [1, 2, 3, float("nan")], "oops", None, [True, 1, 2, 3]])
def test_malformed_bbox_is_invalid_not_scored(raw):
    metrics = ev.evaluate_case(TRUTH, [_report(raw)], cue_start_s=5.0)
    assert metrics["status"] == "invalid_report"
    assert metrics["iou"] is None


def test_a_box_outside_the_frame_is_scored_not_rejected():
    """框出画面外是**定位错误**，该被 IoU 罚，而不是被当成没按格式答。

    归一化契约下 x2 = 1200 是「模型以为上限不是 1000」或「框太宽」，换算成像素是 768 > 640。
    """
    metrics = ev.evaluate_case(TRUTH, [_report([250, 250, 1200, 500])], cue_start_s=5.0)
    assert metrics["status"] == "measured"
    assert metrics["out_of_frame"] == pytest.approx(128.0)
    assert 0 < metrics["iou"] < 1


def test_a_normalized_box_is_converted_before_the_iou():
    """模型按 0～1000 答真值所在的位置 → 换算成像素后 IoU 必须是 1。"""
    metrics = ev.evaluate_case(TRUTH, [_report(NORM)], cue_start_s=5.0)
    assert metrics["iou"] == 1.0
    assert metrics["pred_bbox"] == pytest.approx(TRUTH["bbox_xyxy"])
    assert metrics["pred_bbox_norm"] == pytest.approx(NORM)
    assert metrics["coord_contract"] == "norm_0_1000"
    assert metrics["out_of_frame"] == 0


def test_norm_to_pixels_is_the_inverse_of_the_ground_truth_scale():
    assert ev.norm_to_pixels([0, 0, 1000, 1000], 640, 400) == [0.0, 0.0, 640.0, 400.0]
    assert ev.norm_to_pixels([250, 250, 500, 500], 640, 400) == pytest.approx([160, 100, 320, 200])


def test_answering_in_pixels_is_caught_by_the_diagnostic_not_scored_as_bad_localization():
    """**违约检测器**：一家若无视 0～1000 直接报像素，`iou` 会很低而 `iou_if_pixels` 很高。

    归一化约定丢掉了像素约定自带的「越界」提示（像素答法在 0～1000 尺度下全部合规），
    所以这个诊断是唯一还能把「坐标系没对上」与「定位差」分开的信号。
    """
    pixels_as_norm = TRUTH["bbox_xyxy"]          # 模型把像素当归一化值报了出来
    metrics = ev.evaluate_case(TRUTH, [_report(pixels_as_norm)], cue_start_s=5.0)
    assert metrics["status"] == "measured"
    assert metrics["iou"] < 0.3
    assert metrics["iou_if_pixels"] == 1.0


def test_reports_before_the_cue_are_premature_and_not_scored():
    """cue 之前的抢答单列，不参与打分——评的是它对问句的回答。"""
    reports = [_report(NORM, at_s=2.0),                     # 抢答（恰好答对，但不算）
               _report([0, 0, 10, 10], at_s=8.0)]            # cue 之后的真正回答（答错）
    metrics = ev.evaluate_case(TRUTH, reports, cue_start_s=5.0)
    assert metrics["premature_reports"] == 1
    assert metrics["reports_after_cue"] == 1
    assert metrics["iou"] == 0.0          # 取 cue 之后那条，不是抢答那条


def test_only_a_premature_report_is_no_cue_report():
    metrics = ev.evaluate_case(TRUTH, [_report(NORM, at_s=2.0)], cue_start_s=5.0)
    assert metrics["status"] == "no_cue_report"
    assert metrics["iou"] is None


def test_the_last_valid_report_after_the_cue_wins():
    """模型改口以最终说法为准；次数记在 `reports_after_cue`。"""
    reports = [_report([0, 0, 10, 10], at_s=6.0), _report(NORM, at_s=7.0)]
    metrics = ev.evaluate_case(TRUTH, reports, cue_start_s=5.0)
    assert metrics["iou"] == 1.0
    assert metrics["reports_after_cue"] == 2


def test_a_later_invalid_report_does_not_erase_an_earlier_valid_one():
    reports = [_report(NORM, at_s=6.0), _report(None, at_s=7.0, ok=False, error="x")]
    metrics = ev.evaluate_case(TRUTH, reports, cue_start_s=5.0)
    assert metrics["status"] == "measured"
    assert metrics["iou"] == 1.0
    assert metrics["valid_reports_after_cue"] == 1


def test_unknown_cue_start_does_not_guess():
    """拿不到 cue 起点就**不切分**：所有回报都算 cue 之后，并显式标 `unavailable`。"""
    metrics = ev.evaluate_case(TRUTH, [_report(NORM, at_s=1.0)], cue_start_s=None)
    assert metrics["cue_split"] == "unavailable"
    assert metrics["status"] == "measured"
    assert metrics["premature_reports"] == 0


def test_thresholds_are_reported_as_a_curve_not_a_pass_line():
    """真值 160×100 px；答一个高 60 px 的框 → 重叠 60% → IoU 0.6。"""
    metrics = ev.evaluate_case(TRUTH, [_report([250, 250, 500, 400])], cue_start_s=5.0)   # IoU 0.6
    assert metrics["iou"] == pytest.approx(0.6)
    assert metrics["hit@0.3"] is True and metrics["hit@0.5"] is True and metrics["hit@0.75"] is False


# ---------------------------------------------------------------- 回报抽取

def _done(args, *, name="report_object_bbox", call_id="c1", t=1.0, response_id="r1", items=False):
    call = {"name": name, "call_id": call_id, "arguments": args, "response_id": response_id}
    payload = {"items": [call]} if items else call
    return {"t_s": t, "type": "response.function_call_arguments.done", "payload": payload}


def test_extract_reads_both_single_call_and_doubao_items_shapes():
    args = json.dumps({"bbox_xyxy": [1, 2, 3, 4]})
    single = turns_mod.extract_reports([_done(args)])
    items = turns_mod.extract_reports([_done(args, items=True)])
    assert single[0]["bbox_xyxy"] == items[0]["bbox_xyxy"] == [1, 2, 3, 4]
    assert single[0]["ok"] and items[0]["ok"]


def test_extract_tolerates_one_layer_of_double_encoding():
    args = json.dumps({"bbox_xyxy": json.dumps([1, 2, 3, 4])})
    assert turns_mod.extract_reports([_done(args)])[0]["bbox_xyxy"] == [1, 2, 3, 4]


def test_extract_keeps_a_wrong_tool_name_as_not_ok():
    row = turns_mod.extract_reports([_done(json.dumps({"bbox_xyxy": [1, 2, 3, 4]}), name="other")])[0]
    assert row["ok"] is False and "未登记" in row["error"]


def test_extract_keeps_a_missing_field_and_broken_json_as_not_ok():
    missing = turns_mod.extract_reports([_done(json.dumps({"box": [1, 2, 3, 4]}))])[0]
    broken = turns_mod.extract_reports([_done("{not json")])[0]
    assert missing["ok"] is False and "bbox_xyxy" in missing["error"]
    assert broken["ok"] is False and "合法 JSON" in broken["error"]


def test_a_cancelled_response_is_marked_so_truncation_is_not_blamed_on_the_model():
    cancelled = {"t_s": 2.0, "type": "response.done",
                 "payload": {"response": {"id": "r1", "status": "cancelled"}}}
    row = turns_mod.extract_reports([_done("{trunc"), cancelled])[0]
    assert row["cancelled"] is True and "取消" in row["error"]


def test_reports_are_sorted_by_arrival_time():
    a = _done(json.dumps({"bbox_xyxy": [1, 2, 3, 4]}), call_id="late", t=9.0)
    b = _done(json.dumps({"bbox_xyxy": [5, 6, 7, 8]}), call_id="early", t=3.0)
    assert [row["call_id"] for row in turns_mod.extract_reports([a, b])] == ["early", "late"]


# ---------------------------------------------------------------- 工具契约与提示词

def test_the_tool_schema_only_uses_keywords_every_provider_accepts():
    """Gemini / MOSS / 豆包对 JSON Schema 其它关键字各有态度，写了有的家会静默丢工具。"""
    allowed = {"type", "description", "required", "properties", "items"}

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("properties",):
                    for sub in value.values():
                        walk(sub)
                elif key == "items":
                    walk(value)
                else:
                    assert key in allowed | {"name"}, f"工具 schema 用了不安全的关键字 {key!r}"
        return None

    tool = obj.object_tools()[0]
    assert tool["name"] == turns_mod.TOOL_NAME == "report_object_bbox"
    walk(tool["parameters"])
    assert tool["parameters"]["required"] == ["bbox_xyxy"]


@requires_cases
def test_the_instruction_never_contains_a_dataset_query_or_object_name():
    """query 只在报告里出现，**不进会话指令**；指令里的示例词也不能是数据集里的题。"""
    from agibot.core.case_set import load_case_set

    cases = load_case_set("data/cases/object_perception")
    text = obj.task_instruction_for(640, 400)
    leaked = {case["annotation"]["object_name"] for case in cases
              if len(case["annotation"]["object_name"]) >= 3 and case["annotation"]["object_name"] in text}
    assert not leaked, f"指令里出现了数据集的目标物品名：{sorted(leaked)}"
    for case in cases:
        assert case["annotation"]["query"].rstrip("。？?") not in text


def test_the_instruction_states_the_frame_size_the_truth_is_in():
    text = obj.task_instruction_for(640, 400)
    assert "640" in text and "400" in text and "report_object_bbox" in text


def test_the_instruction_pins_the_0_to_1000_contract_regardless_of_frame_size():
    """**坐标契约**：不论图片多大，一律 0～1000。换尺寸不能换尺子。"""
    small = obj.task_instruction_for(640, 400)
    large = obj.task_instruction_for(1920, 1080)
    for text in (small, large):
        assert "0～1000" in text and "归一化" in text and "不要填像素" in text
    # 尺寸只作为背景渲染进去，契约本身不随尺寸变（只差那一行分辨率）
    assert small.replace("640×400", "") == large.replace("1920×1080", "")


def test_the_tool_description_also_pins_the_0_to_1000_contract():
    """工具描述与指令两处都写，缺一处就有一半的家读不到（有的家只看工具不看 system）。"""
    description = obj.object_tools()[0]["parameters"]["properties"]["bbox_xyxy"]["description"]
    assert "0～1000" in description and "不要填像素" in description


# ---------------------------------------------------------------- 驱动：末帧与 cue

class FakeSession:
    """记账桩：按音频进度在指定时刻「回答」。不碰网络。"""

    model = "fake-model"
    last_tool_calls = []
    interrupts = []
    dropped_acks = 0

    def __init__(self, answer_bbox=None, answer_after_settles=None):
        self.events = []
        self.raw_events = []
        self._started = self.t0 = time.monotonic()
        self.audio = 0
        self._answer = answer_bbox
        self._answered = False
        #: 服务端判停慢的家（gpt / gemini 实测 0.5–1.9 s）：回报在**第 N 次 settle 之后**才到，
        #: 而不是在投喂阶段。用来复现「cue 是最后一段音频 → 我方收口太早 → 回复丢掉」。
        self._answer_after_settles = answer_after_settles
        self.settle_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _emit_answer(self):
        if self._answer is None or self._answered:
            return
        self._answered = True
        self.raw_events.append({
            "t_s": round(time.monotonic() - self.t0, 3),
            "type": "response.function_call_arguments.done",
            "payload": {"name": "report_object_bbox", "call_id": "a",
                        "arguments": json.dumps({"bbox_xyxy": self._answer})}})

    async def push_audio(self, pcm):
        self.audio += len(pcm)
        self.events.append(("audio", len(pcm)))
        if self._answer_after_settles is None and self.audio / 2 / stream.SAMPLE_RATE >= 5.6:
            self._emit_answer()

    async def push_frame(self, jpeg):
        self.events.append(("frame", jpeg))

    async def commit(self):
        pass

    async def create_response(self, instructions=None):
        pass

    async def read_response(self, timeout=None):
        return "", None

    async def settle(self, **kwargs):
        self.settle_calls += 1
        # 慢判停的家：第 N 次收尾时才发出回报（对应真实会话里「服务端判停晚于我方第一次收口」）
        if (self._answer_after_settles is not None
                and self.settle_calls >= self._answer_after_settles):
            self._emit_answer()
        return "", False


@pytest.fixture(scope="module")
def case():
    from agibot.core.case_set import load_case_set

    if not CASES_ROOT.is_dir():
        pytest.skip("data/cases/ 不在盘上（先按 README「数据准备」下载数据集）")

    return obj._cases_of(load_case_set("data/cases/object_perception/001-q1.json"))[0]


@pytest.fixture
def media_present(case):
    if not (Path(case["video"]).is_file() and Path(case["cue"]).is_file()):
        pytest.skip("media/ 不进版本库，本机没有这批素材")


def _drive(case, tmp_path, session):
    from unittest import mock

    with mock.patch.object(obj, "open_session", return_value=(session, "session_tools")):
        return asyncio.run(obj._run_case(
            case, tmp_path / "out", sut="dashscope_omni", model=None, instructions=None,
            chunk_ms=20, fps=2.0, work_dir=tmp_path / "work"))


def test_the_last_decoded_frame_is_the_last_image_pushed_and_precedes_the_cue(
        case, tmp_path, media_present):
    """真值框标在末帧上：它必须是推给模型的**最后一张**，且先于 cue 的第一块音频。"""
    session = FakeSession()
    state, final, fingerprint = _drive(case, tmp_path, session)
    assert final
    assert state.frame_sent[-1] == fingerprint["frames_sampled"] + 1
    frames = [event for event in session.events if event[0] == "frame"]
    assert frames[-1][1] == (tmp_path / "work" / "last_frame" / "last.jpg").read_bytes()
    # 末帧之前已经推过的音频 ≈ 视频时长（5 s）：cue 的音频还一块没推
    audio_before = 0
    for kind, value in session.events:
        if kind == "frame" and value == frames[-1][1]:
            break
        if kind == "audio":
            audio_before += value
    assert audio_before / 2 / stream.SAMPLE_RATE == pytest.approx(fingerprint["video_s"], abs=0.05)


def test_the_cue_start_is_read_from_the_feed_timeline_and_the_answer_is_scored_after_it(
        case, tmp_path, media_present):
    from agibot.capabilities.evaluation.object_box_eval.evaluate import evaluate_file

    gt = case["annotation"]["bbox_xyxy"]
    shifted = [gt[0] + 6, gt[1] + 6, gt[2] + 6, gt[3] + 6]     # 像素尺度上偏 6 px
    answer = ev.pixels_to_norm(shifted, case["annotation"]["frame"]["width"],
                               case["annotation"]["frame"]["height"])
    session = FakeSession(answer_bbox=answer)
    state, final, fingerprint = _drive(case, tmp_path, session)
    out = tmp_path / "out"
    cue_start = obj.cue_start_wall_s(out, fingerprint["video_s"])
    assert cue_start is not None and cue_start > fingerprint["video_s"] * 0.9
    obj.build_gt([case], tmp_path / "gt")
    metrics = evaluate_file(tmp_path / "gt" / "001-q1.json", out / "turns.jsonl", cue_start_s=cue_start)
    assert metrics["status"] == "measured"
    assert metrics["cue_split"] == "feed_timeline"
    assert metrics["iou"] > 0.7


def test_a_slow_vad_family_still_gets_its_report_before_we_give_up(
        case, tmp_path, media_present):
    """**2026-11-27 试跑踩的坑**：cue 是投给模型的最后一段音频，服务端要先判「用户说完了」才起轮。
    gpt / gemini 判停要 0.5–1.9 s，而共享层 `settle` 的 `busy()` 不看「用户正在说话」，
    700 ms 就收口——12/12 场一条回复都没有，产物看起来与「模型不答」一模一样。

    本线的兜法是「一轮没回报就接着推静音再等」。这条测试用「第 3 次 settle 才给回报」的桩
    复现那个时序：如果退回到单次 settle，回报会落在收尾窗口之外、被判 `no_report`。
    """
    from agibot.capabilities.evaluation.object_box_eval.evaluate import evaluate_file

    gt = case["annotation"]["bbox_xyxy"]
    frame = case["annotation"]["frame"]
    session = FakeSession(answer_bbox=ev.pixels_to_norm(gt, frame["width"], frame["height"]),
                          answer_after_settles=3)
    _state, final, fingerprint = _drive(case, tmp_path, session)
    assert final
    assert session.settle_calls >= 3, "收尾要继续等，不能一轮就收工"
    assert fingerprint["settle_exhausted"] is False
    assert fingerprint["settle_rounds"] >= 3
    obj.build_gt([case], tmp_path / "gt")
    metrics = evaluate_file(tmp_path / "gt" / "001-q1.json", tmp_path / "out" / "turns.jsonl",
                           cue_start_s=obj.cue_start_wall_s(tmp_path / "out", fingerprint["video_s"]))
    assert metrics["status"] == "measured" and metrics["iou"] == 1.0


def test_a_silent_model_exhausts_the_budget_and_that_is_recorded(
        case, tmp_path, media_present):
    """等满预算仍没回报 = `settle_exhausted`，与「我们没等到」分开记。"""
    session = FakeSession(answer_bbox=None)
    _state, _final, fingerprint = _drive(case, tmp_path, session)
    assert session.settle_calls == obj.SETTLE_ROUNDS
    assert fingerprint["settle_exhausted"] is True
    assert fingerprint["settle_rounds"] == obj.SETTLE_ROUNDS


def test_the_settle_policy_in_the_fingerprint_differs_from_the_other_lines(
        case, tmp_path, media_present):
    """收尾口径与另两条线不同，必须能从产物里看出来，否则两批的「沉默」混在一起。"""
    _state, _final, fingerprint = _drive(case, tmp_path, FakeSession())
    assert fingerprint["settle_policy"].startswith("report_or_budget(")
    assert "turn_end(" not in fingerprint["settle_policy"]


def test_a_silent_model_yields_no_report_and_the_artifacts_are_still_written(
        case, tmp_path, media_present):
    session = FakeSession(answer_bbox=None)
    state, final, fingerprint = _drive(case, tmp_path, session)
    assert final
    out = tmp_path / "out"
    assert (out / "turns.jsonl").is_file() and (out / "feed_timeline.csv").is_file()
    assert (out / "turns.jsonl").read_text(encoding="utf-8") == ""


def test_the_session_fingerprint_records_the_last_frame_policy(case, tmp_path, media_present):
    """末帧补推是这条线的口径，关掉就是另一份输入——必须进指纹（续跑才不会混用）。"""
    _state, _final, fingerprint = _drive(case, tmp_path, FakeSession())
    assert fingerprint["last_frame_pushed"] is True
    assert fingerprint["drive"] == "cue" and fingerprint["invitation_mode"] == "autonomous"
    assert fingerprint["frame_size"] == [640, 400]
    assert fingerprint["coord_contract"] == "norm_0_1000"
    expected = obj.expected_session("dashscope_omni", chunk_ms=20, fps=2.0)
    assert {key: fingerprint.get(key) for key in obj._RESUME_KEYS
            if key in expected and key != "model"} == {
        key: expected[key] for key in obj._RESUME_KEYS if key in expected and key != "model"}


def test_switching_the_coordinate_contract_restales_an_existing_run(case, tmp_path, media_present,
                                                                  monkeypatch):
    """契约变了就得重跑：同一批产物用另一把尺读，数字就不再是同一次测量。"""
    from agibot.workflows._shared.realtime_session.session_factory import default_model

    session = FakeSession()
    session.model = default_model("dashscope_omni")
    _state, final, fingerprint = _drive(case, tmp_path, session)
    case_out = tmp_path / "out"
    fingerprint["coord_contract"] = "pixel"           # 假装盘上是像素契约的旧产物
    (case_out / "run.json").write_text(
        json.dumps({"session": fingerprint, "complete": final}), encoding="utf-8")
    assert obj._resume_changed(case_out, obj.expected_session(
        "dashscope_omni", chunk_ms=20, fps=2.0)) == ["coord_contract"]


def test_the_driver_never_forces_a_turn_or_invites(case):
    """自主口径：我方不 commit、不 `response.create`——起轮全交给服务端 VAD。"""
    import inspect

    source = inspect.getsource(obj._run_case)
    body = source[source.index("stream.run_stream("):]
    body = body[:body.index('window="autonomous"') + len('window="autonomous"')]
    assert "force_turn" not in body and "pause_feed" not in body


def test_a_finished_case_is_skipped_on_resume_when_the_recorded_model_is_the_expected_one(
        case, tmp_path, media_present):
    """续跑判据：`run.json` 里写下的指纹必须与 `expected_session` 逐键吻合，否则每次续跑都会
    把已完成的场次判成「配置已变」而**静默计费重跑**。键一旦只改了一边，这条会先红。

    `FakeSession.model` 是桩自己的名字，所以先把它对齐成该家真实默认值——真实会话写进盘的
    正是 provider 的默认模型 id。
    """
    from agibot.workflows._shared.realtime_session.session_factory import default_model

    session = FakeSession()
    session.model = default_model("dashscope_omni")
    _state, final, fingerprint = _drive(case, tmp_path, session)
    case_out = tmp_path / "out"
    (case_out / "run.json").write_text(
        json.dumps({"session": fingerprint, "complete": final}), encoding="utf-8")
    expected = obj.expected_session("dashscope_omni", chunk_ms=20, fps=2.0)
    assert obj._resume_changed(case_out, expected) == []
    # 换任何一项会话配置都要被察觉
    assert obj._resume_changed(case_out, obj.expected_session(
        "dashscope_omni", chunk_ms=20, fps=1.0)) == ["fps"]
    assert obj._resume_changed(case_out, obj.expected_session(
        "dashscope_omni", chunk_ms=40, fps=2.0)) == ["chunk_ms"]


def test_the_cli_handler_forwards_every_declared_dest_to_run_workflow(monkeypatch, tmp_path):
    """分发层逐个 dest 读：清单里加了参数、handler 漏传一行，CLI 会解析成功却静默按默认
    （本仓库因同一类漏传踩过三次）。C6 只核对清单↔签名，查不出这一层。"""
    import argparse

    import agibot.workflows.object_perception_bench as pkg
    from agibot.workflows.object_perception_bench import cli as cli_mod

    seen = {}
    monkeypatch.setattr(pkg, "run_workflow", lambda **kwargs: seen.update(kwargs) or (tmp_path, {}))
    monkeypatch.setattr(cli_mod, "resolve_run_dir", lambda *a, **k: tmp_path)
    args = argparse.Namespace(
        name="n", start_time="20261127_1000", batch=None, case_spec="data/cases/object_perception",
        sut_kind="gemini_live", model="m", instructions="I", chunk_ms=40, fps=1.5, limit=7,
        re_evaluate=True, case_ids=["001-q1"])
    cli_mod.run_object_perception_bench(args)
    assert seen["sut"] == "gemini_live" and seen["model"] == "m" and seen["instructions"] == "I"
    assert seen["chunk_ms"] == 40 and seen["fps"] == 1.5 and seen["limit"] == 7
    assert seen["re_evaluate"] is True and seen["case_ids"] == ["001-q1"]
    # 清单里声明的每个 dest 都必须在 handler 里被读到（漏一个就会被这里抓出来）
    manifest = json.loads(Path("agibot/workflows/object_perception_bench/capability.json")
                          .read_text(encoding="utf-8"))
    dests = {item["dest"] for item in manifest["discovery"]["cli"]["extra_args"]}
    source = Path(cli_mod.__file__).read_text(encoding="utf-8")
    assert not [dest for dest in dests if f'"{dest}"' not in source], \
        "清单声明了 handler 没读的 dest"


# ---------------------------------------------------------------- 输入的构造

def test_build_pcm_is_silence_for_the_video_then_the_cue(case, media_present):
    pcm, video_s, cue_s = obj.build_pcm(case["video"], case["cue"])
    video_bytes = int(round(video_s * stream.SAMPLE_RATE)) * 2
    assert pcm[:video_bytes] == b"\x00" * video_bytes             # 视频段严格静音
    assert any(pcm[video_bytes:])                                  # cue 段不是静音
    assert len(pcm) / 2 / stream.SAMPLE_RATE == pytest.approx(video_s + cue_s, abs=0.01)
    assert 1.0 < cue_s < 6.0


def test_the_decoded_last_frame_is_a_valid_image_of_the_truth_size(case, tmp_path, media_present):
    from PIL import Image

    path = obj.decode_last_frame(case["video"], tmp_path / "last.jpg")
    assert Image.open(path).size == (640, 400)


# ---------------------------------------------------------------- 报告

def test_the_report_keeps_no_answer_apart_from_a_zero_score_and_reads_by_size(tmp_path):
    gt_dir = tmp_path / "000_gt"
    gt_dir.mkdir()
    # 真值是像素框；模型按 0～1000 答同一个位置（x·640/1000、y·400/1000）
    small = {"case_id": "s", "bbox_xyxy": [64, 40, 104, 70], "width": 640, "height": 400}    # 0.47%
    large = {"case_id": "l", "bbox_xyxy": [64, 40, 448, 280], "width": 640, "height": 400}   # 36%
    for payload in (small, large):
        (gt_dir / f"{payload['case_id']}.json").write_text(json.dumps(payload), encoding="utf-8")
    rows = [ev.evaluate_case(large, [_report([100, 100, 700, 700])], cue_start_s=1.0) | {"case_id": "l"},
            ev.evaluate_case(small, [], cue_start_s=1.0) | {"case_id": "s"}]
    summary = rep.summarize(rows, rep._gt_of(gt_dir))
    assert summary["cases"] == 2
    assert summary["status"] == {"measured": 1, "no_report": 1}
    assert summary["report_rate"] == 50.0 and summary["valid_rate"] == 50.0
    # 命中率两个分母：全部 case（没答 = 没找到）与已作答
    assert summary["hit@0.5_all"] == 50.0 and summary["hit@0.5_answered"] == 100.0
    assert summary["mean_iou_answered"] == 1.0 and summary["mean_iou_all"] == 0.5
    assert summary["by_size"]["small"]["cases"] == 1 and summary["by_size"]["small"]["answered"] == 0
    assert summary["by_size"]["large"]["hit@0.5_all"] == 100.0


def test_the_report_flags_the_family_that_answered_in_pixels_instead_of_normalized(tmp_path):
    """归一化约定丢掉了「越界」提示，违约只能靠 `iou_if_pixels` 抓——报告必须把它翻成人话。"""
    gt_dir = tmp_path / "000_gt"
    gt_dir.mkdir()
    payload = {"case_id": "a", "bbox_xyxy": [64, 40, 448, 280], "width": 640, "height": 400}
    (gt_dir / "a.json").write_text(json.dumps(payload), encoding="utf-8")
    # 模型把像素值当归一化值报了出来：按归一化读很糟，按像素读完美
    row = ev.evaluate_case(payload, [_report([64, 40, 448, 280])], cue_start_s=1.0)
    assert row["iou_if_pixels"] == 1.0 and row["iou"] < 0.2
    summary = rep.summarize([row | {"case_id": "a"}], rep._gt_of(gt_dir))
    assert summary["pixel_contract_suspect"] is True
    assert summary["pixel_contract_suspect_cases"] == 1
    assert summary["mean_iou_if_pixels"] == 1.0
    (tmp_path / "002_metrics" / "mystery").mkdir(parents=True)
    (tmp_path / "002_metrics" / "mystery" / "a.json").write_text(
        json.dumps(row | {"case_id": "a"}), encoding="utf-8")
    text = rep.render_markdown(
        {"case_spec": "x", "case_count": 1, "suts": ["mystery"], "drive": "cue",
         "invitation_mode": "autonomous", "tools": ["report_object_bbox"],
         "last_frame_pushed": True}, tmp_path / "002_metrics", gt_dir)
    assert "疑似没按 0～1000 归一化答题" in text


def test_a_family_that_answers_correctly_is_not_flagged(tmp_path):
    gt_dir = tmp_path / "000_gt"
    gt_dir.mkdir()
    payload = {"case_id": "a", "bbox_xyxy": [64, 40, 448, 280], "width": 640, "height": 400}
    (gt_dir / "a.json").write_text(json.dumps(payload), encoding="utf-8")
    row = ev.evaluate_case(payload, [_report([100, 100, 700, 700])], cue_start_s=1.0)
    summary = rep.summarize([row | {"case_id": "a"}], rep._gt_of(gt_dir))
    assert summary["pixel_contract_suspect"] is False


# ---------------------------------------------------------------- 口径常量与汇总方式

def test_the_thresholds_bands_and_contract_are_pinned():
    """**口径常量钉在代码里，且只有一处定义。** 改任何一个都会让已落盘的 `002_metrics`
    与新报告对不上（要 `--re-evaluate` 整批重算），所以改这里必须是有意的。"""
    assert ev.IOU_THRESHOLDS == (0.3, 0.5, 0.75)
    assert ev.COORD_MAX == 1000.0
    assert ev.COORD_CONTRACT == "norm_0_1000"
    # run.py 与 evaluate.py 共用同一个常量，不能各写一份字符串
    assert obj.COORD_CONTRACT is ev.COORD_CONTRACT
    assert rep.SIZE_BANDS == (("small", "小（<1%画面）", 0.0, 0.01),
                              ("medium", "中（1–10%）", 0.01, 0.10),
                              ("large", "大（≥10%）", 0.10, 1.01))


def test_a_full_frame_box_lands_in_the_largest_band():
    """满幅框面积比正好 1.0，`large` 的上界必须是开口的 1.01，否则它会掉出所有档。"""
    gt = {"case_id": "f", "bbox_xyxy": [0, 0, 640, 400], "width": 640, "height": 400}
    assert rep._area_ratio(gt) == pytest.approx(1.0)
    bands = [key for key, _l, low, high in rep.SIZE_BANDS if low <= rep._area_ratio(gt) < high]
    assert bands == ["large"]


def test_the_iou_is_the_shared_core_implementation_not_a_second_copy():
    """全仓只留一份 IoU：本线委托给 `agibot.core.media.geometry.iou`。
    两份实现在退化框、边界相接这些角落上会有细微分歧，而「IoU ≥ 0.5」的判定对它敏感。"""
    from agibot.core.media.geometry import iou as core_iou

    for a, b in (([0, 0, 10, 10], [5, 0, 15, 10]), ([0, 0, 10, 10], [10, 0, 20, 10]),
                 ([5, 5, 5, 5], [0, 0, 10, 10]), ([0.1, 0.2, 0.3, 0.4], [0.2, 0.25, 0.35, 0.5])):
        assert ev.iou_xyxy(a, b) == core_iou(a, b)


def test_the_median_is_statistics_median_not_the_upper_middle_element():
    """偶数样本时 `statistics.median` 取中间两个的平均。用 `sorted[i][n//2]` 会系统性偏高，
    而 n=12 这种规模下差出来的 0.02–0.03 足以让两家看起来换了名次。"""
    rows = [{"case_id": str(i), "status": "measured", "iou": v,
             "iou_if_pixels": 0.0, "reports_after_cue": 1}
            for i, v in enumerate([0.0, 0.1, 0.2, 0.9])]
    summary = rep.summarize(rows)
    assert summary["median_iou_answered"] == pytest.approx((0.1 + 0.2) / 2)
    assert summary["median_iou_answered"] != pytest.approx(0.2)      # 不是 sorted[2]


def test_the_two_denominators_and_the_size_bands_agree_on_the_same_rows(tmp_path):
    """`_all` 分母是全部 case（没答算没找到），`_answered` 只算已作答；两条路径都必须
    真的按各自的分母算，不能在某处悄悄用了另一个。"""
    gt_dir = tmp_path / "000_gt"
    gt_dir.mkdir()
    payloads = {
        "hit": {"bbox_xyxy": [0, 0, 100, 100], "width": 640, "height": 400},     # 中目标
        "miss": {"bbox_xyxy": [0, 0, 100, 100], "width": 640, "height": 400},    # 中目标
        "silent": {"bbox_xyxy": [0, 0, 100, 100], "width": 640, "height": 400},  # 中目标，没答
    }
    for case_id, payload in payloads.items():
        (gt_dir / f"{case_id}.json").write_text(json.dumps(payload | {"case_id": case_id}),
                                                encoding="utf-8")
    # 模型答的是 0～1000；真值 100 px 换算是 250 / 1000
    exact = [round(v) for v in ev.pixels_to_norm([0, 0, 100, 100], 640, 400)]
    rows = [
        ev.evaluate_case(payloads["hit"], [_report(exact)], cue_start_s=1.0) | {"case_id": "hit"},
        ev.evaluate_case(payloads["miss"], [_report([900, 900, 990, 990])], cue_start_s=1.0) | {"case_id": "miss"},
        ev.evaluate_case(payloads["silent"], [], cue_start_s=1.0) | {"case_id": "silent"},
    ]
    summary = rep.summarize(rows, rep._gt_of(gt_dir))
    assert summary["measured_cases"] == 2
    assert summary["hit@0.5_all"] == pytest.approx(33.3)           # 1/3 全部（`_pct` 保留一位）
    assert summary["hit@0.5_answered"] == pytest.approx(50.0)      # 1/2 已作答
    assert summary["by_size"]["medium"]["cases"] == 3
    assert summary["by_size"]["medium"]["answered"] == 2
    assert summary["by_size"]["medium"]["hit@0.5_all"] == pytest.approx(33.3)


def test_an_empty_run_renders_as_not_run_not_zero(tmp_path):
    (tmp_path / "000_gt").mkdir()
    meta = {"case_spec": "x", "case_count": 0, "suts": ["dashscope_omni"], "drive": "cue",
            "invitation_mode": "autonomous", "tools": ["report_object_bbox"],
            "last_frame_pushed": True, "fps_by_sut": {"dashscope_omni": 2.0}}
    text = rep.render_markdown(meta, tmp_path / "002_metrics", tmp_path / "000_gt")
    assert "空表不是 0 分" in text


def test_run_writes_the_report_on_the_chain(monkeypatch, tmp_path):
    """判定完就落报告：`run()` 自己写 `_run/report.{md,json}`，不靠 CLI 外层第二步。

    与场景线 / 全双工同一约定——`--re-evaluate` 和中断续跑走的是 `run()`，报告必须跟着
    同一条链路刷新，否则改了指标还得记得另跑一次报告。
    """
    import agibot.core.case_set as case_set

    monkeypatch.setattr(case_set, "load_case_set", lambda path: [{
        "case_id": "001-q1", "subtask": "object_perception", "version": "1.0.0",
        "media": {"video": "/nonexistent/v.mp4", "cue": "/nonexistent/c.wav"},
        "annotation": {}}])

    def fake_gt(cases, gt_dir, **_):
        gt_dir = Path(gt_dir)
        gt_dir.mkdir(parents=True, exist_ok=True)
        (gt_dir / "001-q1.json").write_text(json.dumps(
            {"case_id": "001-q1", "bbox_xyxy": [0, 0, 100, 100], "width": 640, "height": 400}),
            encoding="utf-8")
        return {"run": ["001-q1"], "skipped": 0}

    def fake_sut(cases, out_dir, **_):
        return {"ran": [], "failed": []}

    def fake_eval(cases, gt_dir, beats_dir, metrics_dir, *, sut, **_):
        target = Path(metrics_dir) / sut
        target.mkdir(parents=True, exist_ok=True)
        (target / "001-q1.json").write_text(json.dumps(
            {"case_id": "001-q1", "status": "no_report", "iou": None}), encoding="utf-8")
        return {"ran": [], "failed": []}

    monkeypatch.setattr(obj, "build_gt", fake_gt)
    monkeypatch.setattr(obj, "run_sut", fake_sut)
    monkeypatch.setattr(obj, "evaluate", fake_eval)
    run_dir, _meta = obj.run(run_dir=tmp_path, case_spec="cases")
    assert (run_dir / "_run" / "report.md").is_file()
    payload = json.loads((run_dir / "_run" / "report.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == "object-report-2"
    assert payload["summary"]["dashscope_omni"]["cases"] == 1
    assert payload["summary"]["dashscope_omni"]["status"] == {"no_report": 1}


def test_run_workflow_does_not_write_the_report_a_second_time(monkeypatch, tmp_path):
    """报告只由 `run()` 写一次：外层再调一次会把批次汇总之外的判定重算两遍，纯属浪费。"""
    import agibot.workflows.object_perception_bench as pkg

    calls = []
    monkeypatch.setattr(pkg, "run", lambda **_kw: (tmp_path, {"suts": []}))
    monkeypatch.setattr(pkg, "write_report", lambda *args, **kwargs: calls.append(args))
    pkg.run_workflow(run_dir=tmp_path, case_spec="x")
    assert calls == [], "run() 已经写过报告，CLI 外层不得重复生成"


# ---------------------------------------------------------------- 批次报告（主链路）

def _batch_run(batch, name, kinds):
    """造一个最小 run 目录：`_run/run_summary.json` + `000_gt/` + `002_metrics/<sut>/`。"""
    run = batch / name
    (run / "_run").mkdir(parents=True)
    (run / "000_gt").mkdir()
    (run / "_run" / "run_summary.json").write_text(json.dumps(
        {"case_spec": "data/cases/object_perception", "case_count": 2, "suts": kinds}),
        encoding="utf-8")
    for case_id in ("c1", "c2"):
        (run / "000_gt" / f"{case_id}.json").write_text(json.dumps(
            {"case_id": case_id, "bbox_xyxy": [0, 0, 100, 100], "width": 640, "height": 400}),
            encoding="utf-8")
    for kind in kinds:
        target = run / "002_metrics" / kind
        target.mkdir(parents=True)
    return run


def _batch_metric(run, kind, case_id, iou):
    (run / "002_metrics" / kind / f"{case_id}.json").write_text(json.dumps(
        {"case_id": case_id, "status": "measured", "iou": iou, "hit@0.5": iou >= 0.5,
         "iou_if_pixels": iou, "center_hit": iou >= 0.5, "reports_after_cue": 1}),
        encoding="utf-8")


def test_write_batch_report_puts_suts_side_by_side_without_averaging(tmp_path):
    batch = tmp_path / "batch"
    a = _batch_run(batch, "run_a", ["doubao_duplex"])
    b = _batch_run(batch, "run_b", ["moss_live"])
    _batch_metric(a, "doubao_duplex", "c1", 0.8)      # 命中
    _batch_metric(a, "doubao_duplex", "c2", 0.1)      # 未中
    _batch_metric(b, "moss_live", "c1", 0.2)          # 未中
    _batch_metric(b, "moss_live", "c2", 0.3)          # 未中
    out = rep.write_batch_report(batch)
    text = out.read_text(encoding="utf-8")
    assert out == batch / "_reports" / "OBJECT_REPORT.md"
    assert "object-batch-2" in text
    payload = json.loads((batch / "_reports" / "OBJECT_REPORT.json").read_text(encoding="utf-8"))
    assert payload["report_version"] == "object-batch-2"
    assert [(row["run"], row["sut"]) for row in payload["entries"]] == \
        [("run_a", "doubao_duplex"), ("run_b", "moss_live")]
    assert "`doubao`" in text and "`moss`" in text
    assert "不跨 SUT 求总分" in text
    # 一致性：c2 全员未中；c1 只有 doubao 独中
    assert "`c2`" in text
    assert "独中** 1 场" in text
    # 两家并排：doubao 50.0（1/2），moss 0.0
    assert "50.0" in text and "0.0" in text


def test_write_batch_report_needs_at_least_two_runs(tmp_path):
    batch = tmp_path / "batch"
    run = _batch_run(batch, "run_a", ["doubao_duplex"])
    _batch_metric(run, "doubao_duplex", "c1", 0.8)
    _batch_metric(run, "doubao_duplex", "c2", 0.1)
    assert rep.write_batch_report(batch) is None, "单 run 不写批次汇总"
    assert rep.write_batch_report(tmp_path / "missing") is None


def test_write_report_inside_a_batch_refreshes_the_batch_report(tmp_path):
    """主链路约定：任意一个 run 判完写完自己的报告，批次汇总跟着刷新。"""
    from agibot.core.paths import OUTPUT_DIR

    batch = tmp_path / "batch"
    a = _batch_run(batch, "run_a", ["doubao_duplex"])
    b = _batch_run(batch, "run_b", ["moss_live"])
    _batch_metric(a, "doubao_duplex", "c1", 0.8)
    _batch_metric(a, "doubao_duplex", "c2", 0.1)
    _batch_metric(b, "moss_live", "c1", 0.2)
    _batch_metric(b, "moss_live", "c2", 0.3)
    rep.write_report(a, {"case_spec": "x", "case_count": 2, "suts": ["doubao_duplex"],
                         "fps_by_sut": {"doubao_duplex": 2.0}, "tools": ["report_object_bbox"]})
    assert (batch / "_reports" / "OBJECT_REPORT.md").is_file()
    # run 直接挂在 OUTPUT_DIR 下（没有批次）时不写批次汇总
    (Path(OUTPUT_DIR) / "zz_test_solo_run" / "_run").mkdir(parents=True, exist_ok=True)
    try:
        solo = Path(OUTPUT_DIR) / "zz_test_solo_run"
        (solo / "000_gt").mkdir(exist_ok=True)
        (solo / "002_metrics" / "doubao_duplex").mkdir(parents=True, exist_ok=True)
        _batch_metric(solo, "doubao_duplex", "c1", 0.8)
        rep.write_report(solo, {"suite": "solo", "suts": ["doubao_duplex"],
                                "case_spec": "x", "case_count": 1,
                                "fps_by_sut": {"doubao_duplex": 2.0}, "tools": []})
        assert not (Path(OUTPUT_DIR) / "_reports" / "OBJECT_REPORT.md").exists()
    finally:
        import shutil

        shutil.rmtree(Path(OUTPUT_DIR) / "zz_test_solo_run", ignore_errors=True)


# ---------------------------------------------------------------- 论文口径（tab:object-results）

OBJECT_PAPER_HEADER = "| System | Valid boxes | Hit rate (%) | Mean IoU |"


def test_run_report_opens_with_the_paper_table(tmp_path):
    run = _batch_run(tmp_path / "solo_batch", "run_a", ["doubao_duplex"])
    _batch_metric(run, "doubao_duplex", "c1", 0.8)
    _batch_metric(run, "doubao_duplex", "c2", 0.1)
    rep.write_report(run, {"case_spec": "x", "case_count": 2, "suts": ["doubao_duplex"],
                           "fps_by_sut": {"doubao_duplex": 2.0}, "tools": ["report_object_bbox"]})
    text = (run / "_run" / "report.md").read_text(encoding="utf-8")
    assert text.index("## 论文口径") < text.index("## 怎么读")
    assert OBJECT_PAPER_HEADER in text
    assert "| Doubao | 2 | 50.0 | 0.450 |" in text           # hit 分母为全部场次，IoU 只用有效框
    paper = json.loads((run / "_run" / "report.json").read_text(encoding="utf-8"))["paper_headline"]
    assert paper["table"] == "tab:object-results"
    assert paper["groups"][0]["rows"] == [{"system": "Doubao", "cells": ["2", "50.0", "0.450"]}]


def test_batch_report_paper_table_follows_paper_row_order(tmp_path):
    batch = tmp_path / "batch"
    m = _batch_run(batch, "run_a_moss", ["moss_live"])
    d = _batch_run(batch, "run_b_doubao", ["doubao_duplex"])
    for run, kind in ((m, "moss_live"), (d, "doubao_duplex")):
        _batch_metric(run, kind, "c1", 0.8)
        _batch_metric(run, kind, "c2", 0.1)
    text = rep.write_batch_report(batch).read_text(encoding="utf-8")
    assert OBJECT_PAPER_HEADER in text
    assert text.index("| Doubao |") < text.index("| MOSS |") < text.index("## 怎么读")
    payload = json.loads((batch / "_reports" / "OBJECT_REPORT.json").read_text(encoding="utf-8"))
    assert [row["system"] for row in payload["paper_headline"]["groups"][0]["rows"]] == [
        "Doubao", "MOSS"]
