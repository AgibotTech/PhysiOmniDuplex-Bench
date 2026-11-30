"""场景线的打断口径：`interrupt_response=True`，并且必须进指纹。

**为什么这条线要单独测**：`session_factory.open_session` 的默认是 `False`，场景线的
`driver.open_session()` 从不传，于是 omni / gpt 在整条场景线上一直走「客户端自己发取消」。
`fdb` 与 `perceive` 都是 `True`，`docs/implementations/scene_window_impl.md` 也写「由调用方打开」——漏的只有这一家。

2026-11-27 的后果（gpt）：`m2_social` 51 次 `response_cancel_not_active`、11 次
`already has an active response`，后者让 3 场直接失败（`offensive_reminder_43/48/59`）。

守三件事：

1. 真传给工厂是 `True`（不是「工厂默认是 False 而我们以为传了」）；
2. 它进指纹——`False` 与 `True` 的产物不能长得一样；
3. 续跑会把它判成「口径已变」并重跑，而不是静默复用旧产物。
"""

import importlib

from agibot.workflows._shared.realtime_session import session_factory
from agibot.workflows.scene_response_bench import driver


def test_open_session_turns_interrupt_response_on(monkeypatch):
    captured = {}
    monkeypatch.setattr(session_factory, "open_session",
                        lambda sut, **kwargs: (captured.update(kwargs), (object(), "session"))[1],
                        raising=True)

    driver.open_session("gpt_realtime", model="m", system="s", beat_ms=1500, fps=2.0,
                        window="autonomous")

    assert captured["interrupt_response"] is True


def test_the_fingerprint_records_the_interrupt_policy():
    """不进指纹的话，`False` 那批与 `True` 这批的 `run.json` 逐键相同，读「打断了几次」时对不上。"""
    mark = driver.fingerprint(model="m", system="s", beat_ms=1500, chunk_ms=20, fps=2.0,
                              window="autonomous", channel="session")
    assert mark["interrupt_response"] is True


def test_resume_treats_a_changed_policy_as_stale(tmp_path):
    """旧产物记的是 `False`（2026-11-27 之前跑的那批）：续跑必须重跑，不能复用。"""
    import json

    case_out = tmp_path / "case"
    case_out.mkdir()
    (case_out / "run.json").write_text(json.dumps({
        "case_id": "x", "session": {"model": "m", "interrupt_response": False}}),
        encoding="utf-8")
    expected = driver.fingerprint(model="m", system="s", beat_ms=1500, chunk_ms=20, fps=2.0,
                                  window="autonomous", channel="session")

    assert "interrupt_response" in driver._resume_changed(case_out, expected)


def test_none_does_not_break_the_fingerprint():
    """`--sut none` 也要能算指纹（核对标注时用）：这一项与 SUT 无关，恒为 True。"""
    mark = driver.expected_fingerprint(sut="none", model=None, system="s", beat_ms=1500,
                                       chunk_ms=20, fps=2.0, window="autonomous")
    assert mark["interrupt_response"] is True


def test_the_module_constant_is_the_single_source_of_truth():
    """工厂调用与指纹用的是**同一个常量**：两处各写一个字面量，改一处就会静默分叉。"""
    assert driver.DEFAULT_INTERRUPT_RESPONSE is True
    assert importlib.import_module(
        "agibot.workflows.scene_response_bench.driver").DEFAULT_INTERRUPT_RESPONSE is True


# ---------------------------------------------------------------------------
# 打断记录落盘：目录可能还不存在
# ---------------------------------------------------------------------------
#
# 2026-11-27 第一次写这块时假设 `case_out` 已经建好，其实 `driver.run` 建它在
# `run_case` **返回之后**。于是每一场都在最后一步抛 `FileNotFoundError`——
# 整批 348 场全部失败，模型调用照付，产物一个没有。


class _FakeSession:
    """只提供 `run_case` 收尾要读的属性。"""

    model = "m"
    interrupts = [{"at_s": 1.5, "cause": "user_speech_started"}]
    settle = None
    last_settle = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def test_interrupts_are_written_even_when_the_case_dir_does_not_exist_yet(tmp_path, monkeypatch):
    import asyncio

    class _State:
        """`stream.write_beats` 会读这些字段；只给测试需要的那几个默认值。"""

        case_id = "x_01"
        window = "autonomous"
        beats = []
        frame_sent = []
        frames_deferred = 0
        feed_lag_max_ms = 0.0
        feed_error = None
        paused_ms_total = 0.0
        cue_bytes = 0
        timeline_origin = "feed_start"
        feed_timeline = []

    monkeypatch.setattr(driver, "pcm16", lambda path: b"")
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 0.0})())
    monkeypatch.setattr(driver, "frames_of", lambda case_dir, fps: [])
    monkeypatch.setattr(driver, "open_session",
                        lambda *a, **k: (_FakeSession(), "session"))

    async def fake_one_pass(*args, **kwargs):
        return _State()

    monkeypatch.setattr(driver, "_one_pass", fake_one_pass)

    out = tmp_path / "not_created_yet"
    case = {"case_id": "x_01", "case_dir": str(tmp_path), "subset": "x"}
    asyncio.run(driver.run_case(case, out, sut="dashscope_omni", model="m", system="s",
                                beat_ms=1500, chunk_ms=20, fps=2.0, window="autonomous"))

    import json

    payload = json.loads((out / "interrupts.json").read_text(encoding="utf-8"))
    assert payload["count"] == 1
    assert payload["items"][0]["cause"] == "user_speech_started"


def test_suts_without_the_property_do_not_write_the_file(tmp_path, monkeypatch):
    """豆包 / MOSS / gemini 没有 `interrupts`：不能写一个空的 `interrupts.json` 让人以为「0 次打断」。"""
    import asyncio

    class _NoInterrupts:
        """豆包 / MOSS / gemini 的会话：**没有** `interrupts` 这个属性。"""

        model = "m"
        settle = None
        last_settle = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _State:
        """`stream.write_beats` 会读这些字段；只给测试需要的那几个默认值。"""

        case_id = "x_01"
        window = "autonomous"
        beats = []
        frame_sent = []
        frames_deferred = 0
        feed_lag_max_ms = 0.0
        feed_error = None
        paused_ms_total = 0.0
        cue_bytes = 0
        timeline_origin = "feed_start"
        feed_timeline = []

    monkeypatch.setattr(driver, "pcm16", lambda path: b"")
    monkeypatch.setattr(driver, "probe", lambda path: type("P", (), {"duration": 0.0})())
    monkeypatch.setattr(driver, "frames_of", lambda case_dir, fps: [])
    monkeypatch.setattr(driver, "open_session", lambda *a, **k: (_NoInterrupts(), "session"))

    async def fake_one_pass(*args, **kwargs):
        return _State()

    monkeypatch.setattr(driver, "_one_pass", fake_one_pass)

    out = tmp_path / "out"
    case = {"case_id": "x_01", "case_dir": str(tmp_path), "subset": "x"}
    asyncio.run(driver.run_case(case, out, sut="doubao_duplex", model="m", system="s",
                                beat_ms=1500, chunk_ms=20, fps=2.0, window="autonomous"))

    assert not (out / "interrupts.json").exists()
