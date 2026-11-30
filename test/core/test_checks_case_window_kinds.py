"""C15 的 kind 白名单：拼错的窗口类型必须是 error，不能静默让那批窗口从报告里消失。"""

import json

from agibot.checks import Report
from agibot.checks import cases as c15
from test.conftest import requires_cases


def _case(**annotation):
    return {"schema_version": "1", "version": "0.0.5", "case_id": "c",
            "eval_line": "fdb", "subtask": "user_interruption", "subset": "video_capture_formal",
            "task": "user_interruption", "media": {"video": "media/x/a.mp4"},
            "annotation": annotation}


def _run(tmp_path, payload):
    """只跑 kind 那一条子检查。

    **不跑整份 `_check_one`**：它会按 `CASE_ROOT` 反推目录结构，临时目录不在 `data/cases/` 下，
    对真实路径做的核对在那里没有意义。
    """
    report = Report()
    c15._check_window_kinds(payload["case_id"], payload["annotation"], report)
    return report


def test_a_known_kind_passes(tmp_path):
    report = _run(tmp_path, _case(windows=[[1.0, 2.0]],
                                  window_kinds=["user_request"]))
    assert not [line for line in report.lines() if "window_kinds" in line]


def test_a_typo_is_an_error(tmp_path):
    report = _run(tmp_path, _case(windows=[[1.0, 2.0]],
                                  window_kinds=["user_requst"]))
    assert any("未知类型" in line.message and "user_requst" in line.message
               for line in report.findings)


def test_length_mismatch_is_an_error(tmp_path):
    """长度不等会让 window_kinds() 整份退化成 [task] * n，方向可能整个反掉。"""
    report = _run(tmp_path, _case(windows=[[1.0, 2.0], [3.0, 4.0]],
                                  window_kinds=["user_request"]))
    assert any("长度不等" in line.message for line in report.findings)


def test_missing_window_kinds_is_fine(tmp_path):
    """老 case 没有逐窗类型，由 task / overlap_kind 兜底——不是错误。"""
    report = _run(tmp_path, _case(windows=[[1.0, 2.0]]))
    assert not [line for line in report.findings if "window_kinds" in line.message]


def test_the_whitelist_covers_every_kind_the_labeler_emits():
    """白名单是手抄的，必须与标注口径同步。"""
    assert c15._WINDOW_KINDS_V2 <= c15._WINDOW_KINDS


def _v2_case(**annotation):
    return {"schema_version": "2", "version": "1.0.0", "case_id": "dq_001",
            "eval_line": "fdb", "subtask": "dq", "subset": "timing",
            "media": {"video": "media/x/a.mp4"}, "annotation": annotation}


def _window(**over):
    base = {"start": 1.0, "end": 2.0, "kind": "user_request", "speaker": 0,
            "text": "问题", "facing": "camera", "evidence": None}
    base.update(over)
    return base


class TestSchemaV2FdbCases:
    """`schema_version 2` 的 fdb case：对象窗口、没有 case 级口径。

    这一版的坑与老格式不同：老格式怕 `window_kinds` 与 `windows` 不等长，新格式怕
    「有人又把 `task` 加回来」和「窗口写成 `[start,end]` 对」——两种都会让判据静默退回
    「按 case 定口径」，而报告上看不出少了什么。
    """

    def _run(self, payload):
        report = Report()
        c15._check_fdb_v2(payload["case_id"], payload, report)
        return [line.message for line in report.findings]

    def test_a_well_formed_case_passes(self):
        assert self._run(_v2_case(eligible_for_timing=True, windows=[_window()])) == []

    def test_non_instruction_vocal_is_a_known_kind(self):
        """2026-11-26 补录批确认纳入：咳嗽/吸鼻等非语义人声不再是未知 kind。"""
        payload = _v2_case(eligible_for_timing=True, windows=[_window(kind="non_instruction_vocal")])
        assert self._run(payload) == []

    def test_a_case_level_task_is_an_error(self):
        payload = _v2_case(eligible_for_timing=True, windows=[_window()])
        payload["task"] = "user_interruption"
        assert any("不应有顶层 task" in message for message in self._run(payload))

    def test_pair_windows_are_an_error(self):
        """旧格式的 `[start,end]` 对必须报错：判据读 `window["start"]` 会 KeyError。"""
        payload = _v2_case(eligible_for_timing=True, windows=[[1.0, 2.0]])
        assert any("必须是对象" in message for message in self._run(payload))

    def test_an_unknown_kind_is_an_error(self):
        payload = _v2_case(eligible_for_timing=True, windows=[_window(kind="pause")])
        assert any("不在" in message and "user_request" in message for message in self._run(payload))

    def test_an_inverted_window_is_an_error(self):
        payload = _v2_case(eligible_for_timing=True, windows=[_window(start=3.0, end=2.0)])
        assert any("区间非法" in message for message in self._run(payload))

    def test_eligible_for_timing_must_match_the_subset(self):
        payload = _v2_case(eligible_for_timing=True, windows=[_window()])
        payload["subset"] = "nontiming"
        assert any("eligible_for_timing" in message for message in self._run(payload))

    def test_extra_window_fields_are_reported(self):
        payload = _v2_case(eligible_for_timing=True, windows=[_window(confidence=0.9)])
        assert any("多余字段" in message for message in self._run(payload))


@requires_cases
def test_a_real_fdb_case_loads_and_passes_c15():
    """真实 `data/cases/fdb/` 里随便取一份：`load_case_set` 与 C15 都要过。

    **这条测试是为了拦住目录改名的漏网**：`_fill_from_path` 按父目录名反推 `subtask`、
    C15 又按目录名核对，改结构时两处都可能忘。用真实文件而不是构造的 dict，才能发现。
    """
    from agibot.core.case_set import CASE_ROOT, load_case_set

    root = CASE_ROOT / "fdb"
    files = sorted(root.rglob("*.json"))
    assert files, "data/cases/fdb 下没有 case"
    cases = load_case_set(root)
    assert len(cases) == len(files)
    for case in cases:
        assert case["subtask"] == case["case_id"].split("_")[0]
        assert case["subset"] in ("timing", "nontiming")
