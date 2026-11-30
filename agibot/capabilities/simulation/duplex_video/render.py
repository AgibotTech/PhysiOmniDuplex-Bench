"""把双工评测的两条音轨渲染成 mp4：波形 + 事件色块，零模型调用。

**这是"纯音频 → 视频"的口子**。FDB 只发布音频，但同一个评测框架要接视频数据是迟早的事：
把 `user_audio` 换成 `input.mp4` 时，这一层只需要多抽/沿用一路画面（`ffmpeg` 已有），判据与
汇总一行不用改。所以这一层刻意不认识任何评测字段——它只接收"一条或两条音轨 + 一组时间标记"，
输出"人看得懂的证据"。

本能力是**可视化**（把已有音频画出来），不生成画面；成本与依赖只有 ffmpeg（零计费）。
混进生成式视频会让"这条链路要不要花钱"这个判断失真。

产物走标准的 `TaskResult`（内容 = mp4 字节）：渲染落在系统临时目录，**不落在 run 目录里**，
否则一次中断会在 step 目录里留下半截文件，被续跑判据当成已完成。
"""

import json
import tempfile
from pathlib import Path

from agibot.core.media import ffmpeg
from agibot.runtime.skill_registry import register_skill
from agibot.runtime.task import BaseTask, TaskResult

USER_COLOR = "#38bdf8"
MODEL_COLOR = "#a78bfa"
MARKER_COLOR = "#f97316"


def parse_markers(value):
    """窗口列表或它的 JSON 字符串 → `[(start, end, color)]`。空值返回空列表。

    两种窗口形状都收：新格式的对象（`{"start":…,"end":…}`）与老格式的 `[start,end]` 对。
    波形上的竖线只是给人看的位置标记，不区分类型。
    """
    if not value:
        return []
    if isinstance(value, str):
        value = json.loads(value)
    markers = []
    for item in value:
        if isinstance(item, dict):
            markers.append((float(item["start"]), float(item["end"]), MARKER_COLOR))
        else:
            markers.append((float(item[0]), float(item[1]), MARKER_COLOR))
    return markers


def render(user_audio, dest, *, model_audio=None, markers=None):
    """一条音轨 → 波形视频；两条 → 上下叠的双轨视频 + 混合音轨。返回 `dest`。

    双轨那条的音轨是 `amix` 混出来的：波形只能看出重叠，听才听得出抢话与盖过。
    """
    dest = Path(dest)
    markers = markers or []
    work = dest.parent
    user_video = ffmpeg.render_track_video(user_audio, work / "user_track.mp4",
                                           color=USER_COLOR, markers=markers)
    if not model_audio:
        ffmpeg.mux_audio(user_video, user_audio, dest)
        user_video.unlink(missing_ok=True)
        return dest
    model_video = ffmpeg.render_track_video(model_audio, work / "model_track.mp4",
                                            color=MODEL_COLOR)
    stacked = ffmpeg.stack_tracks(user_video, model_video, work / "stacked.mp4")
    mixed = ffmpeg.mix_audio(user_audio, model_audio, work / "mixed.wav")
    ffmpeg.mux_audio(stacked, mixed, dest)
    for temporary in (stacked, mixed, user_video, model_video):
        Path(temporary).unlink(missing_ok=True)
    return dest


@register_skill(
    "duplex_video",
    description="把双工评测的用户轨/模型轨渲染成 mp4（波形 + 事件色块），零模型调用",
    add_arguments=lambda parser: (
        parser.add_argument("--user-audio", required=True, help="用户轨 wav"),
        parser.add_argument("--model-audio", default=None, help="模型轨 wav（给了就出双轨）"),
        parser.add_argument("--markers-json", default=None,
                            help="事件窗口 JSON，形如 [[start, end], ...]，画在用户轨上"),
    ),
)
class DuplexVideoTask(BaseTask):
    """`text` 不用（产物名由 `case_from_args` 的 id 决定）；素材与标记都从参数进来。"""

    config_name = "duplex_video"
    needs_model = False
    main_suffix = ".mp4"

    def run_case(self, text, user_audio, model_audio=None, markers=None):
        markers = parse_markers(markers)
        with tempfile.TemporaryDirectory(prefix="duplex_video_") as work:
            dest = render(user_audio, Path(work) / "duplex.mp4",
                          model_audio=model_audio, markers=markers)
            return TaskResult(dest.read_bytes(), ".mp4")

    def artifact_filename(self, case, result):
        return f"{case['id']}.mp4"

    @staticmethod
    def case_from_args(args):
        # 命名取用户轨的文件名：一条用户的音轨在一次评测里唯一，模型轨是它派生的。
        stem = Path(args.user_audio).stem
        return {"id": stem, "text": stem}, {
            "text": stem,
            "user_audio": args.user_audio,
            "model_audio": args.model_audio,
            "markers": args.markers_json,
        }
