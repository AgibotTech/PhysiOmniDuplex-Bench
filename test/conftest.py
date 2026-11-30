import asyncio
from pathlib import Path

import pytest

import agibot.runtime.skill_registry as skill_registry

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _LazyLoopPolicy(asyncio.DefaultEventLoopPolicy):
    """`get_event_loop()` 拿不到 loop 时就新建一个，而不是抛 RuntimeError。

    Python 3.9 的 `asyncio.Queue()` / `Event()` / `Lock()` 在**构造**时向当前线程要 loop，
    而 `asyncio.run()` 退出时把当前 loop 置空。所以「在一个测试里先 `asyncio.run(...)`、
    再建一个 `StreamState`」这种顺序在 3.9 上必炸，报
    `There is no current event loop in thread 'MainThread'`——**单跑那个文件全过、全量跑挂**，
    看起来像随机 flake。3.10 起标准库就是这么做的，这个策略只是把 3.10 的行为提前用上。
    """

    def get_event_loop(self):
        try:
            return super().get_event_loop()
        except RuntimeError:
            loop = self.new_event_loop()
            self.set_event_loop(loop)
            return loop


@pytest.fixture(scope="session", autouse=True)
def _lazy_event_loop_policy():
    policy = _LazyLoopPolicy()
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(policy)
    try:
        yield policy
    finally:
        asyncio.set_event_loop_policy(previous)


@pytest.fixture(autouse=True)
def _fresh_event_loop(_lazy_event_loop_policy):
    """每个测试前装一个干净的事件循环，测试之间不共享残留状态。"""
    loop = _lazy_event_loop_policy.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        yield loop
    finally:
        try:
            asyncio.set_event_loop(None)
            loop.close()
        except Exception:  # noqa: BLE001 - 测试收尾不该改变测试结论
            pass


@pytest.fixture
def fixtures_dir():
    return FIXTURES_DIR


@pytest.fixture
def sample_wav_path():
    return FIXTURES_DIR / "sample.wav"


@pytest.fixture
def sample_text_path():
    return FIXTURES_DIR / "sample_text.txt"


@pytest.fixture
def register_temp_skill():
    """Registers a skill under a test-only name for the duration of a test, then removes it."""

    registered = []

    def _register(name, task_class, description="", add_arguments=None):
        skill_registry.register_skill(name, description, add_arguments)(task_class)
        registered.append(name)
        return name

    yield _register

    for name in registered:
        skill_registry._SKILLS.pop(name, None)


# ---------------------------------------------------------------- 数据缺失时跳过
#: 标注 case 集与素材随 Hugging Face 数据集单独分发（README「数据准备」）。只克隆代码时
#: 它们不在盘上，读真实数据的测试应当跳过，而不是失败；数据放好后这些测试照常跑。
REPO_ROOT = Path(__file__).resolve().parent.parent
CASES_ROOT = REPO_ROOT / "data" / "cases"
MEDIA_ROOT = REPO_ROOT / "media"

requires_cases = pytest.mark.skipif(
    not CASES_ROOT.is_dir(), reason="data/cases/ 不在盘上（先按 README「数据准备」下载数据集）")


def requires_media(*relative):
    """素材缺任何一个就跳过；`relative` 相对工程根，如 `media/prompt_cue/x.wav`。"""
    missing = [path for path in relative if not (REPO_ROOT / path).exists()]
    return pytest.mark.skipif(bool(missing),
                              reason=f"素材不在盘上：{missing}（先按 README「数据准备」下载数据集）")
