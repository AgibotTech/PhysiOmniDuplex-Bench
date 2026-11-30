"""回归集：一份跨评测线、跨子任务的固定 case 列表，供「改了能力之后先跑这批」用。

**为什么不是另一种 case 集**。`data/cases/` 已经是"目录即批次"，但一次完整评测要跑
681 场 × 3 家，改一次 prompt / 驱动逻辑就重跑全量太贵。回归集只是在 `data/cases/` 之上
**加一层选择**：记哪些 `case_id` 要跑，不复制真值——case 的内容仍然只有一处（`data/cases/`
下那份 JSON），回归集文件改的是"选哪些"，不是"内容是什么"。

**为什么要落盘而不是每次现抽**。按分数抽样（例如"这一批里各家分歧最大的场次"）的结果
只在抽样那一刻成立——分数变了，"分歧最大"的名单也会变。
把某一次抽样结果**冻结**成回归集之后，它就不再跟着分数漂移：下次迭代看的是同一批 case
分数有没有变好，而不是一批新换的 case。

**选中理由只是人读的注释，不参与校验**。`picked_because` 记的是冻结那一刻的分数与分歧，
供人判断"这场当时为什么被选中"；重跑之后分数会变，这条注释不会跟着更新，也不该被拿来当
"这次应该拿多少分"的断言。
"""

import json
from pathlib import Path

from agibot.core.paths import DATA_DIR

__all__ = ["REGRESSION_SETS_DIR", "RegressionSetError", "load_regression_set",
           "load_regression_set_file", "case_ids_of", "entries_by_eval_line",
           "list_regression_sets"]

REGRESSION_SETS_DIR = DATA_DIR / "regression_sets"
SCHEMA_VERSION = "1"


class RegressionSetError(ValueError):
    """回归集文件不存在、格式不对，或 case_id 重复。"""


def list_regression_sets():
    """已有的回归集名字（文件名去掉 `.json`），按字母序。"""
    if not REGRESSION_SETS_DIR.is_dir():
        return []
    return sorted(path.stem for path in REGRESSION_SETS_DIR.glob("*.json"))


def load_regression_set(name):
    """`name` → 完整 payload（`{schema_version, name, description, source, cases}`）。

    **不在这里校验 case 是否真的存在于 `data/cases/`**：那是 C16 的事（检查要能在"跑之前"
    发现回归集腐坏，而不是跑到一半才报 `FileNotFoundError`）。这里只管文件本身的形状。
    """
    path = REGRESSION_SETS_DIR / f"{name}.json"
    if not path.is_file():
        available = list_regression_sets()
        raise RegressionSetError(
            f"回归集不存在：{name!r}（{path}）。已有：{available or '（一个都没有）'}")
    return load_regression_set_file(path)


def load_regression_set_file(path):
    """与 `load_regression_set` 同样的校验，但直接给路径——供 C16 用：它已经
    `glob()` 到了路径，没必要再从 `REGRESSION_SETS_DIR / f'{name}.json'` 反推一遍
    （测试在不同目录下放回归集文件时，走 `name` 会按当时的全局目录重新解析，两次
    解析如果指向不同目录就对不上）。
    """
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise RegressionSetError(f"{path} 不是合法 JSON：{error}") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("cases"), list):
        raise RegressionSetError(f"{path} 缺 cases 数组")
    seen = set()
    for entry in payload["cases"]:
        case_id = entry.get("case_id")
        if not case_id:
            raise RegressionSetError(f"{path} 里有一条缺 case_id：{entry}")
        if case_id in seen:
            raise RegressionSetError(f"{path} 里 case_id={case_id!r} 重复")
        seen.add(case_id)
    return payload


def case_ids_of(regset, eval_line=None):
    """回归集里的 case_id 集合；给 `eval_line` 则只取那条线的。"""
    cases = regset.get("cases") or []
    if eval_line:
        cases = [entry for entry in cases if entry.get("eval_line") == eval_line]
    return {entry["case_id"] for entry in cases}


def entries_by_eval_line(regset):
    """`{eval_line: [entry, ...]}`，entry 保留原始字段（含 `picked_because`）。"""
    grouped = {}
    for entry in regset.get("cases") or []:
        grouped.setdefault(entry.get("eval_line"), []).append(entry)
    return grouped
