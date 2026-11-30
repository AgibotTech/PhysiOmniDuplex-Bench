"""C16 回归集：`data/regression_sets/*.json` 里引用的每个 case 都真的在 `data/cases/` 下。

为什么单独一项检查：回归集是一份"指针清单"，不是真值本身——`data/cases/` 改了名字、挪了
目录、被删掉，回归集文件不会跟着报错，它只会在下次有人真的拿它跑评测时才炸（而且炸出来的
错误离真正原因很远：`filter_cases` 对找不到的 `case_id` 是静默的，炸的位置会是
"这批一场都没命中"，不会指出是哪个 id 失踪了）。所以这项约束要能在"跑之前"查出来。

校验内容：
- 文件本身的形状（`load_regression_set` 已经做过：`cases[]`、无重复 `case_id`）；
- 每条 `case_id` 在它声明的 `eval_line` 下真的存在（按 `agibot.core.case_set.load_case_set`
  的同一套目录扫描，不是另起一套查找逻辑）；
- `eval_line` 必须是 `core.case_set.EVAL_LINES` 认得的那几条。
"""

from agibot.core.case_set import EVAL_LINES, CaseSetError, load_case_set
from agibot.core.regression_set import (
    REGRESSION_SETS_DIR,
    RegressionSetError,
    load_regression_set_file,
)

from . import register


@register("c16")
def check_regression_sets(catalog, report, options):
    """`catalog` 不参与——回归集与能力清单无关，签名保持一致以便统一调度。"""
    report.checked = 0
    if not REGRESSION_SETS_DIR.is_dir():
        return  # 没建过回归集不是错；项目可以一个都没有
    from agibot.core.case_set import CASE_ROOT

    if not CASE_ROOT.is_dir():
        # 只克隆了代码、还没按 README「数据准备」下载 case 集：回归集引用无从核对，
        # 与 C15 一样记一条 warning，不逐条报 error。
        report.add("c16", str(CASE_ROOT),
                   "标准化 case 目录不存在，跳过回归集引用核对（先按 README 下载数据）",
                   severity="warning")
        return
    for path in sorted(REGRESSION_SETS_DIR.glob("*.json")):
        report.checked += 1
        _check_one(path, report)


def _check_one(path, report):
    subject = f"data/regression_sets/{path.name}"
    try:
        regset = load_regression_set_file(path)
    except RegressionSetError as error:
        report.add("c16", subject, str(error))
        return

    # 按 eval_line 分组，每条线只扫一次目录（719 份 case 的扫描成本不该乘以回归集条目数）
    by_line = {}
    for entry in regset.get("cases") or []:
        by_line.setdefault(entry.get("eval_line"), []).append(entry)

    for eval_line, entries in by_line.items():
        if eval_line not in EVAL_LINES:
            report.add("c16", subject,
                       f"eval_line={eval_line!r} 不在 {sorted(EVAL_LINES)} 里"
                       f"（条目：{[e.get('case_id') for e in entries]}）")
            continue
        try:
            cases = load_case_set(_case_root_of(eval_line))
        except CaseSetError as error:
            report.add("c16", subject, f"{eval_line} 目录读不出来：{error}")
            continue
        known = {case.get("case_id") for case in cases}
        for entry in entries:
            case_id = entry.get("case_id")
            if case_id not in known:
                report.add("c16", subject,
                           f"case_id={case_id!r}（eval_line={eval_line}）在 data/cases/{eval_line}/ "
                           f"下找不到——素材改名、挪目录或被删了，回归集需要更新")


def _case_root_of(eval_line):
    from agibot.core.case_set import CASE_ROOT

    return CASE_ROOT / eval_line
