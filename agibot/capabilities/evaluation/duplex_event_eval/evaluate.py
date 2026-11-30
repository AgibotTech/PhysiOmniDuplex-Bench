"""逐 case 的事件判据（skill: duplex_event_eval）。

一份样本 → 一个 JSON：逐窗口的起轮判定 + 逐 pause 的提前起轮判定。判据逻辑在
`judge.case_rows()`，本模块只负责接口与产物形状（补 `status`、`case_id` 等字段）。
"""

from pathlib import Path

from agibot.capabilities.evaluation.duplex_event_eval import judge
from agibot.core.io_utils import dumps_json
from agibot.runtime.skill_registry import register_skill
from agibot.runtime.task import BaseTask, TaskResult


@register_skill(
    "duplex_event_eval",
    description="按 annotation 事件窗口判起轮 / 迟出声 / 取消上一轮（纯事件，零模型调用）",
    add_arguments=lambda parser: (
        parser.add_argument("--case-dir", required=True,
                            help="样本目录（annotation.json + run.json）"),
    ),
)
class DuplexEventEvalTask(BaseTask):
    """**零模型调用、零网络、不解码音频**：只看事件流与标注。"""

    config_name = "duplex_event_eval"
    needs_model = False
    main_suffix = ".json"

    def run_case(self, case_dir):
        case_dir = Path(case_dir)
        if not case_dir.is_dir():
            raise FileNotFoundError(f"样本目录不存在：{case_dir}")
        info = judge.case_rows(case_dir)
        if info is None:
            # 缺输入不是"没有起轮"，是"这场没法判"。抛出去让上层记成失败样本，
            # 而不是写一份全 False 的产物污染分母。
            raise FileNotFoundError(
                f"{case_dir} 缺 annotation.json 或 run.json（事件判据的两份输入）")
        payload = {
            "case_id": info["case_id"],
            "case_dir": info["case_dir"],
            "sut": info["sut"],
            "input_duration_s": info["input_duration_s"],
            "status": "measured",
            "windows": info["windows"],
            "pauses": info["pauses"],
            "placeholders": info["placeholders"],
        }
        return TaskResult(dumps_json(payload), ".json")
