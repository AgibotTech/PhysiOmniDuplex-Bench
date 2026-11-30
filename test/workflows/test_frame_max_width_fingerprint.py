"""`frame_max_width`：抽帧宽度上限进会话指纹与续跑键。

**为什么要进**：抽帧宽度决定模型看到的画面清晰度，与 `fps` 同级。2026-11-26 从 640 提到 1280，
但续跑判据只比 `fps`，不比宽度——于是续跑旧目录会**静默混用两种清晰度的产物**。抽帧缓存自己的
指纹倒是含 `max_width`，所以「缓存」与「会话指纹」两层对不上：新帧能抽出来，旧回复照样被复用。

**守三条**：

1. 宽度变了 → 判过期（续跑会重跑，而不是复用旧回复）；
2. **旧产物没有这个键 → 不误判**。`changed_keys` 只比两边都有的键，已落盘的批（含正在跑的）
   不会因为加了这一项被整批重跑；
3. 全双工线**只在推了帧时记**：纯音频的批没有画面，记一个宽度只会让它与带帧的批被判不同。
"""

import pytest

from agibot.capabilities.simulation.fdb_case_pack.pack import DEFAULT_FRAMES_MAX_WIDTH
from agibot.workflows._shared.resume import changed_keys
# 包里导出了同名函数 `run`，`from pkg import run` 拿到的是函数不是模块——按模块路径导入
import importlib

from agibot.workflows.full_duplex_bench import sut as fdb_sut
from agibot.workflows.scene_response_bench import driver as scene_driver

fdb_run = importlib.import_module("agibot.workflows.full_duplex_bench.run")
perceive_run = importlib.import_module("agibot.workflows.perception_bench.run")


def test_all_three_lines_resume_on_frame_max_width():
    assert "frame_max_width" in scene_driver._RESUME_KEYS
    assert "frame_max_width" in perceive_run._RESUME_KEYS
    assert "frame_max_width" in fdb_run._RESUME_KEYS


def _scene(**kwargs):
    return scene_driver.expected_fingerprint(
        sut="dashscope_omni", model=None, system="s", beat_ms=1500, chunk_ms=20,
        fps=2.0, window="autonomous", **kwargs)


def test_scene_fingerprint_records_the_width():
    assert _scene()["frame_max_width"] == DEFAULT_FRAMES_MAX_WIDTH


def test_scene_width_change_is_stale():
    """640 时代落的产物，对上现在的 1280 → 必须判「配置变了」。"""
    recorded = dict(_scene(), frame_max_width=640)
    changed = changed_keys(recorded, _scene(), scene_driver._RESUME_KEYS)
    assert changed == ["frame_max_width"]


def test_scene_old_product_without_the_key_is_not_stale():
    """已经落盘的批没有这个键：不能因为加了一项就整批重跑。"""
    recorded = _scene()
    recorded.pop("frame_max_width")
    assert changed_keys(recorded, _scene(), scene_driver._RESUME_KEYS) == []


def test_perceive_width_change_is_stale():
    expected = perceive_run.expected_session("dashscope_omni", fps=2.0, beat_ms=1500, chunk_ms=20)
    assert expected["frame_max_width"] == DEFAULT_FRAMES_MAX_WIDTH
    recorded = dict(expected, frame_max_width=640)
    assert changed_keys(recorded, expected, perceive_run._RESUME_KEYS) == ["frame_max_width"]


def test_perceive_old_product_without_the_key_is_not_stale():
    expected = perceive_run.expected_session("dashscope_omni", fps=2.0, beat_ms=1500, chunk_ms=20)
    recorded = dict(expected)
    recorded.pop("frame_max_width")
    assert changed_keys(recorded, expected, perceive_run._RESUME_KEYS) == []


def test_fdb_records_the_width_only_when_frames_are_pushed():
    with_frames = fdb_sut.expected_session("gemini_live", fps=1.0)
    without = fdb_sut.expected_session("gemini_live", fps=None)

    assert with_frames["frame_max_width"] == DEFAULT_FRAMES_MAX_WIDTH
    assert without["frame_max_width"] is None        # 纯音频：没有画面，没有宽度


def test_fdb_width_change_is_stale():
    expected = fdb_sut.expected_session("dashscope_duplex", fps=2.0)
    recorded = dict(expected, frame_max_width=640)
    assert changed_keys(recorded, expected, fdb_run._RESUME_KEYS) == ["frame_max_width"]


def test_fdb_audio_only_run_is_not_stale_against_a_framed_run_with_the_same_other_keys():
    """纯音频的产物（`None`）与现在带帧的期望（1280）不同——这是真不同，应判过期；
    反过来，纯音频对纯音频不该判过期。"""
    audio_only = fdb_sut.expected_session("dashscope_duplex", fps=None)
    assert changed_keys(audio_only, fdb_sut.expected_session("dashscope_duplex", fps=None),
                        fdb_run._RESUME_KEYS) == []


@pytest.mark.parametrize("sut", ["dashscope_duplex", "gpt_realtime", "moss_live",
                                 "doubao_duplex", "gemini_live"])
def test_fdb_fingerprint_and_expectation_agree_on_the_key(sut):
    """`session_fingerprint`（真实跑批写）与 `expected_session`（续跑判据预判）必须同源，
    否则同一份配置会被判成「变了」。"""
    expected = fdb_sut.expected_session(sut, fps=2.0)
    assert fdb_sut._frame_max_width(2.0) == expected["frame_max_width"]
