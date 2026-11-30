"""C4 entrypoint：能在**不实例化**的前提下加载；task 的类是 BaseTask 子类；主后缀一致。

关键的一条：import 期间不许建模型 client（那会发真实计费探针，F9）。做法是在**子进程**里导入，
导入前把 `create_openai_client` 换成抛异常的函数——
任何"导入即建 client"的模块都会当场炸出来（R7 / I13）。子进程隔离还有第二个好处：某个任务的
import 副作用（读配置、建缓存）不会污染检查进程。

主后缀比对：类上 `main_suffix` 为 None 的，清单必须写 `suffix_declared_in_code: false`（11 §2.4），
这项跳过。
"""

import json
import subprocess
import sys

from pathlib import Path

from . import register

_PROBE = r"""
import importlib, json, sys
for _path in reversed({paths!r}):
    sys.path.insert(0, _path)

def _boom(*args, **kwargs):
    raise RuntimeError("检查期禁止创建模型 client（I13）")

# 工厂函数在两个模块上：`agibot.providers.dashscope`（包门面）与 `agibot.providers.dashscope.base_client`
# 的再导出；调用方也可能 `from agibot.providers.dashscope.openai_compatible import create_openai_client`，
# 所以还要打补丁到具体实现模块。漏一处就有一个入口在 import 期真的发计费探针（I13）。
for _mod_name in ("agibot.providers.dashscope", "agibot.providers.dashscope.openai_compatible"):
    try:
        _m = importlib.import_module(_mod_name)
    except ImportError:
        continue
    for _attr in ("create_openai_client",):
        if hasattr(_m, _attr):
            setattr(_m, _attr, _boom)

specs = json.loads(sys.stdin.read())
out = {{}}
for name, entrypoint in specs:
    module_name, _, attr = entrypoint.partition(":")
    try:
        module = importlib.import_module(module_name)
        obj = getattr(module, attr)
        out[name] = {{"ok": True, "module": module_name, "repr": repr(obj), "kind": type(obj).__name__,
                      "main_suffix": getattr(obj, "main_suffix", None)}}
    except Exception as exc:
        out[name] = {{"ok": False, "error": f"{{type(exc).__name__}}: {{exc}}"}}
print(json.dumps(out, ensure_ascii=False))
"""


def _code_root():
    """真实仓库根（`agibot/` 的上一级）。用本文件位置反推，不受测试里对 `ROOT_DIR` 的
    monkeypatch 影响，也不依赖 `common.paths`（M3 后它是薄壳）。"""
    return str(Path(__file__).resolve().parents[2])


@register("c4")
def check_entrypoint(catalog, report, options):
    specs = [(cap.name, cap.entrypoint) for cap in catalog]
    report.checked = len(specs)
    if not specs:
        return
    paths = [_code_root(), *options.get("probe_paths", [])]
    results = _probe(specs, paths)
    for cap in catalog:
        result = results.get(cap.name) or {"ok": False, "error": "子进程没有返回该能力的结果"}
        if not result["ok"]:
            report.add("c4", cap.name, f"entrypoint 加载失败：{result['error']}")
            continue
        if cap.kind == "task":
            _check_task_entrypoint(cap, result, report)


def _probe(specs, paths):
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE.format(paths=paths)],
        input=json.dumps(specs), capture_output=True, text=True, cwd=paths[0], timeout=300,
    )
    if proc.returncode != 0:
        return {name: {"ok": False, "error": f"子进程失败（{proc.returncode}）：{proc.stderr.strip()[-500:]}"}
                for name, _ in specs}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return {name: {"ok": False, "error": f"子进程输出不可解析：{proc.stdout[-300:]!r}"} for name, _ in specs}


def _check_task_entrypoint(cap, result, report):
    from agibot.runtime.task import BaseTask

    from agibot.catalog.registry import resolve

    try:
        cls = resolve(cap)
    except Exception as exc:  # noqa: BLE001 - 已在子进程里验过一次，这里只取类对象
        report.add("c4", cap.name, f"entrypoint 无法解析为类对象：{exc}")
        return
    if not (isinstance(cls, type) and issubclass(cls, BaseTask)):
        report.add("c4", cap.name, "kind=task 的 entrypoint 必须是 BaseTask 的子类")
        return
    if cap.artifacts is None:
        report.add("c4", cap.name, "kind=task 必须声明 artifacts（11 §2.1）")
        return
    declared = cap.artifacts.main.suffix
    actual = cls.main_suffix
    if cap.artifacts.main.suffix_declared_in_code is False:
        # 类上没有 main_suffix（主后缀只在产物里定）：清单里的后缀是人工审定的，无可比对对象（11 §2.4）
        return
    if declared is None:
        if actual is not None:
            report.add("c4", cap.name, f"清单未写 artifacts.main.suffix，但类上 main_suffix={actual!r}；应补上")
        return
    if actual is None:
        report.add("c4", cap.name,
                   f"清单声明了 suffix={declared!r}，但类上没有 main_suffix；"
                   f"若后缀是人工审定的，加 \"suffix_declared_in_code\": false")
        return
    if declared != actual:
        report.add("c4", cap.name, f"artifacts.main.suffix={declared!r} 与类上 main_suffix={actual!r} 不一致")
