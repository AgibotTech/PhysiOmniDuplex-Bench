class Skill:
    """描述一个可通过 CLI/pipeline 调用的任务：名称、说明、任务类与可选的参数注册函数。"""

    def __init__(self, name, description, task_class, add_arguments=None):
        self.name = name
        self.description = description
        self.task_class = task_class
        self.add_arguments = add_arguments


_SKILLS = {}


def register_skill(name, description="", add_arguments=None):
    """装饰器：将一个 BaseTask 子类注册为 skill，供 CLI（`bench_cli.py <能力名>`）统一分发调用。"""

    def decorator(task_class):
        _SKILLS[name] = Skill(name, description, task_class, add_arguments)
        return task_class

    return decorator


def get_skill(name):
    if name not in _SKILLS:
        raise KeyError(f"未注册的 skill: {name}，可用: {list_skills()}")
    return _SKILLS[name]


def list_skills():
    return sorted(_SKILLS)


def iter_skills():
    return _SKILLS.values()


def load_registered_skills():
    """导入每个 CLI 可见的 task 能力的入口模块，触发其 `@register_skill`。

    要导入哪些模块由能力清单决定（`kind == "task"` 且有 `discovery.cli_name` 的 `entrypoint`），
    不再维护一份手写的 import 列表——新增一个 task 能力只需写它自己的目录。幂等。
    """
    import importlib

    from agibot.catalog.registry import load_catalog

    for cap in load_catalog():
        if cap.kind == "task" and cap.cli_name:
            importlib.import_module(cap.entrypoint.partition(":")[0])
