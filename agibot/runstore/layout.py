from datetime import datetime

from agibot.core.paths import OUTPUT_DIR

START_TIME_FORMAT = "%Y%m%d_%H%M"


def new_start_time():
    """生成当前时间的启动时间戳，格式如 20260824_1626。"""
    return datetime.now().strftime(START_TIME_FORMAT)


def resolve_run_dir(run_name, start_time, batch=None):
    """按 `output/[<batch>/]<name>_<启动时间>/` 规则解析本次运行的根目录。

    `batch` 是一层可选的批次目录。一次评测通常要跑**多个** run（三条线 × 三家系统），
    九个平铺在 `output/` 下会与别的批次混在一起，事后分不清哪个目录属于哪一次。
    给了 `batch` 就把这一批全部收进 `output/<batch>/`，续跑规则不变（还是靠
    `<name>_<start_time>` 命中同一个目录）。
    """
    base = OUTPUT_DIR / batch if batch else OUTPUT_DIR
    return base / f"{run_name}_{start_time}"


def step_dir_path(run_dir, seq, task_name):
    """按 <三位序号>_<任务名>/ 规则解析某一步骤的产物目录。"""
    return run_dir / f"{seq:03d}_{task_name}"


def find_existing_artifact(step_dir, case_id, suffix=None):
    """在 step_dir 中查找 case_id 对应的已有产物，用于断点续跑判断；不存在则返回 None。

    `suffix` 用于产出附属产物（`TaskResult.extras`）的任务：extras 与主产物同名不同后缀，
    同样会被 `<case_id>_*` 命中，不加限定的话，只写了一半就中断的 case 会被误判为已完成。
    传入主产物后缀即可只认主产物——而主产物是最后写的那个（不变量 I3）。

    默认命名是 `<case_id>_<slug>`，但 `artifact_filename` 允许被重写成不带 slug 的
    `<case_id><suffix>`（旧任务里有这种：id 本身已唯一可读）。这类产物不带
    下划线，`<case_id>_*` 匹配不到，续跑就会把已完成的会话重算一遍。所以精确名单独试一次；
    它要求文件名与 `<case_id><suffix>` 完全相等，不可能误命中更长的 case_id。
    """
    if not step_dir.exists():
        return None
    exact = step_dir / f"{case_id}{suffix or ''}"
    if suffix and exact.is_file():
        return exact
    pattern = f"{case_id}_*{suffix}" if suffix else f"{case_id}_*"
    matches = sorted(step_dir.glob(pattern))
    return matches[0] if matches else None


def add_run_arguments(parser):
    """为 CLI 子命令追加共享的 --name / --start-time / --batch，用于指定/续跑某次运行。"""
    parser.add_argument("--name", default=None, help="运行名称，未指定则默认为任务/pipeline 名")
    parser.add_argument(
        "--start-time",
        default=None,
        help="启动时间戳（格式 YYYYMMDD_HHMM），指定已存在的值可续跑之前中断的运行",
    )
    parser.add_argument(
        "--batch",
        default=None,
        help="批次子目录名（output/<batch>/<name>_<start-time>/）。一次评测的多个 run "
             "收在一起，不与 output/ 根下别的批次混；留空则直接落在 output/",
    )
