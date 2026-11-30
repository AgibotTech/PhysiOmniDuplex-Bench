from dataclasses import dataclass, field

from agibot.providers.chat_client import create_chat_client
from agibot.core.config_loader import load_config
from agibot.providers.model_selection import select_available_model
from agibot.core.naming import slugify
from agibot.core.io_utils import write_output


@dataclass
class TaskResult:
    content: object  # str 或 bytes
    suffix: str  # 产物文件后缀，例如 ".txt" / ".wav" / ".json"
    extras: list = field(default=None)  # [(后缀, 内容), ...]：与主产物同名不同后缀的附属产物


class BaseTask:
    """任务执行模块的统一接口：一次性完成读配置/建 client/选模型，之后仅通过 run_case 变更输入。"""

    config_name = None
    needs_model = True
    main_suffix = None  # 产出 extras 的任务必须声明主产物后缀，供续跑判定区分主产物与附属产物

    def __init__(self, config=None, meter=None):
        self.config = config or load_config(self.config_name)
        # 可用性探针是一次真实计费请求，`meter` 在时把它记进账本（#54，见 common/usage.py）。
        # 默认 None：绝大多数任务跑在没有账本的场合（CLI 单跑、测试），不该被迫造一个计数器
        self.meter = meter
        if self.needs_model:
            # `reasoning_effort` 只在 gpt_oss 上生效（工厂会拦住别的 provider）；不写就是
            # 客户端的默认值。它属于「尺子」，写在能力配置里才能和产物一起追溯。
            client_kwargs = {key: self.config[key] for key in ("timeout", "reasoning_effort")
                             if key in self.config}
            # `provider` 缺省时 `create_chat_client` 走阿里云，与改动前逐字相同；写了
            # `"gpt_oss"` 才换到 gpt-oss 文本服务。放在通用层是为了让每个能力只声明、不各写一遍
            # 「判断 provider → 建 client」，漏一处就会永久打到错的服务上。
            self.client = create_chat_client(self.config.get("provider"), **client_kwargs)
            self.model = select_available_model(
                self.client, self.config["preferred_models"], on_probe=self.on_probe
            )

    @property
    def on_probe(self):
        """给 `select_available_model` 系列用的探针回调；没有账本时是 None（不记）。"""
        return None if self.meter is None else self.meter.record_probe

    def run_case(self, text, **params):
        """子类实现：执行单个 case，返回 TaskResult。"""
        raise NotImplementedError

    def artifact_filename(self, case, result):
        """按 id_文本片段.后缀 规则生成产物文件名，仅依赖 case 与后缀，无需先执行即可确定。"""
        return f"{case['id']}_{slugify(case.get('text', ''))}{result.suffix}"

    def save_result(self, result, step_dir, case):
        """写盘顺序是固定的：**先写完全部 extras，最后写主产物**，返回主产物路径。

        续跑判定（`find_existing_artifact`）只认主产物，所以主产物必须最后落地。
        反过来先写主产物的话，中断会留下「主产物在、extras 缺」的假完成状态，
        续跑会跳过这个 case，缺的标签文件再也补不回来——一个只在下游用数据时才暴露的空洞。
        """
        filename = self.artifact_filename(case, result)
        extras = result.extras or ()
        if extras:
            self._check_main_suffix(result.suffix)
        for extra_suffix, extra_content in extras:
            write_output(step_dir, self.extra_filename(filename, result.suffix, extra_suffix), extra_content)
        return write_output(step_dir, filename, result.content)

    @classmethod
    def _check_main_suffix(cls, suffix):
        """有 extras 就必须声明 `main_suffix`，且与实际后缀一致——宁可报错也不放行。

        续跑判定要在**跑之前**就知道主产物长什么样，只能从类上取；extras 与主产物同名不同后缀，
        同样会被 `<case_id>_*` 命中。声明缺失时放行，换来的是「extras 被当成主产物」的静默跳过，
        那种错要等到下游发现标签缺失才暴露。
        """
        if cls.main_suffix is None:
            raise ValueError(f"{cls.__name__} 产出了 extras，必须声明类属性 main_suffix（应为 {suffix!r}）")
        if cls.main_suffix != suffix:
            raise ValueError(f"{cls.__name__}.main_suffix={cls.main_suffix!r} 与实际主产物后缀 {suffix!r} 不一致")

    @staticmethod
    def extra_filename(filename, suffix, extra_suffix):
        """把主产物文件名的后缀换成 extras 的后缀，保证同一 case 的产物同名可对齐。

        用字符串裁剪而不是 `Path.with_suffix`：后缀可能是 `.labels.jsonl` 这种多段形式。
        """
        stem = filename[: -len(suffix)] if suffix and filename.endswith(suffix) else filename
        return f"{stem}{extra_suffix}"
