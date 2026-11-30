"""C6 签名：清单的 `inputs ∪ params` 必须与 `run_case` 的形参一一对应（11 §5 I4）。

旧代码的 `case_from_args` 与 argparse 两处人工同步参数（F13），本项把它变成机械核对：

- `run_case` 去 `self` 后的形参集合 == `inputs` 键 ∪ `params` 键（`$open` 除外）；
- 无默认值的形参 ⇒ `required: true`（`inputs[*].required` 或 `params[*].required`）；
- 有默认值 ⇒ 清单可以省略 `default`，但若写了就必须与代码里的一致；
- `*args` 无法表达 ⇒ 报错（目前没有任务用）；
- `**kwargs` ⇔ `params.$open` 存在，且注入项名 ⊆ `$open.injected ∪ runtime.injected`。

workflow 用 `invocation.legacy_handler`（或 entrypoint）指向的函数签名核对；adapter 核对 `adapt(run_dir)`。
"""

import inspect

from . import register

from agibot.catalog.model import OPEN_KEY

# 由运行时注入、不作为端口出现的名字（RunContext 传进去的上下文对象）
_INJECTED_HINTS = ("toolbox", "memory", "index", "ctx", "context", "catalog")


def _signature_of(cap):
    from agibot.catalog.registry import resolve

    target = resolve(cap)
    if inspect.isclass(target):
        # agent 的执行入口是 `AgentLoop.run()`，没有 `run_case`（它不是 task，不吃 text 端口）
        target = getattr(target, "run_case", None) or getattr(target, "run")
    return inspect.signature(target)


@register("c6")
def check_signature(catalog, report, options):
    report.checked = 0
    for cap in catalog:
        report.checked += 1
        try:
            signature = _signature_of(cap)
        except Exception as exc:  # noqa: BLE001 - C4 已经报过加载失败，这里不重复刷屏
            report.add("c6", cap.name, f"无法取到签名（{type(exc).__name__}: {exc}）", severity="warning")
            continue
        try:
            _compare(cap, signature, report)
        except Exception as exc:  # noqa: BLE001
            report.add("c6", cap.name, f"签名核对异常：{type(exc).__name__}: {exc}")


def _compare(cap, signature, report):
    params = signature.parameters
    formals = {name: p for name, p in params.items() if name != "self"}
    open_param = next((name for name, p in formals.items() if p.kind is inspect.Parameter.VAR_KEYWORD), None)
    star_args = [name for name, p in formals.items() if p.kind is inspect.Parameter.VAR_POSITIONAL]
    if star_args:
        report.add("c6", cap.name, f"`*{star_args[0]}` 无法用端口表达；改用关键字参数")
    named = {name: p for name, p in formals.items()
             if p.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)}

    declared_inputs = set(cap.inputs)
    declared_params = set(cap.param_names)
    declared = declared_inputs | declared_params
    injected = set(cap.injected)

    missing = sorted(set(named) - declared - injected)
    for name in missing:
        report.add("c6", cap.name, f"`run_case` 形参 {name!r} 既不在 inputs 也不在 params 里"
                                    f"（若它是注入项，写进 params.$open.injected 或 runtime.injected）")
    extra = sorted(declared - set(named))
    for name in extra:
        report.add("c6", cap.name, f"清单声明了 {name!r}，但 `run_case` 没有这个形参")

    has_open_block = OPEN_KEY in cap.params
    if open_param and not has_open_block:
        report.add("c6", cap.name, f"`run_case` 有 `**{open_param}`，清单必须写 params.{OPEN_KEY}")
    if has_open_block and not open_param:
        report.add("c6", cap.name, f"清单写了 params.{OPEN_KEY}，但 `run_case` 没有 `**kwargs`")

    for name in sorted(declared & set(named)):
        form = named[name]
        declared_required = _declared_required(cap, name)
        has_default = form.default is not inspect.Parameter.empty
        if has_default and declared_required:
            report.add("c6", cap.name, f"{name!r} 在代码里有默认值 {form.default!r}，清单却标了 required")
        if not has_default and not declared_required and name not in injected:
            report.add("c6", cap.name, f"{name!r} 在代码里没有默认值，清单必须标 required")
        declared_default = _declared_default(cap, name)
        if has_default and declared_default is not _UNSET and declared_default != form.default:
            report.add("c6", cap.name, f"{name!r} 的 default 不一致：清单 {declared_default!r} vs 代码 {form.default!r}")


class _Unset:
    def __repr__(self):
        return "<未声明>"


_UNSET = _Unset()


def _declared_required(cap, name):
    if name in cap.inputs:
        return cap.inputs[name].required
    return cap.params[name].required


def _declared_default(cap, name):
    if name in cap.inputs:
        return _UNSET                     # 端口不写 default
    param = cap.params[name]
    return param.default if param.has_default else _UNSET
