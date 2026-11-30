"""一致性检查 C1–C16（C15 case 文件、C16 回归集为本仓库新增）。

为什么不在 `agibot/catalog/` 里：检查要反射旧 `skill_registry`、argparse、任务类，
依赖几乎所有层；注册表本身必须是纯的（只依赖 core）。所以检查放在与 `cli` 同级的顶层包。

    python3 -m agibot.checks                    # 全部已实现的检查
    python3 -m agibot.checks --only c1,c4       # 只跑指定几项
    python3 -m agibot.checks --milestone m1     # 里程碑门禁（M1 起禁止 legacy-bootstrap 残留）

退出码：0 = 无 error（warning 不影响）；1 = 有 error。
检查本身零网络、零计费（C4 在子进程里把 client 工厂换成抛异常）。
"""

from dataclasses import dataclass, field

__all__ = ["Finding", "Report", "CHECKS", "run_checks", "register"]


@dataclass(frozen=True)
class Finding:
    check: str          # "c1"
    severity: str       # "error" | "warning"
    subject: str        # 能力名或路径
    message: str

    def format(self):
        tag = "ERROR" if self.severity == "error" else "WARN"
        return f"{tag} {self.check.upper()} {self.subject}: {self.message}"


@dataclass
class Report:
    findings: list = field(default_factory=list)
    checked: int = 0

    def add(self, check, subject, message, severity="error"):
        self.findings.append(Finding(check, severity, subject, message))

    @property
    def errors(self):
        return [item for item in self.findings if item.severity == "error"]

    @property
    def warnings(self):
        return [item for item in self.findings if item.severity == "warning"]

    @property
    def ok(self):
        return not self.errors

    def lines(self):
        return [item.format() for item in self.findings]

    def merged(self, other):
        self.findings.extend(other.findings)
        self.checked += other.checked
        return self


# 检查注册表：id → 函数(catalog, report, options)。按 id 顺序执行。
CHECKS = {}


def register(check_id):
    def decorator(func):
        CHECKS[check_id] = func
        return func

    return decorator


# 检查模块 → 里程碑。缺失的模块只影响它自己那几项（M0 只有前 6 个存在）。
_MODULES = (
    ("names", "m0"), ("schema", "m0"), ("layout", "m0"), ("entrypoint", "m0"),
    ("parity", "m0"), ("docs", "m0"),
    ("signature", "m1"), ("effects", "m1"), ("data", "m1"), ("cli", "m1"), ("runtime_parity", "m1"),
    ("cases", "m1"),
    ("regression_sets", "m1"),
    ("ports", "m4"), ("uses", "m4"), ("boundaries", "m4"),
)


def _load_modules():
    import importlib

    for module_name, _milestone in _MODULES:
        try:
            importlib.import_module(f"{__name__}.{module_name}")
        except ImportError:
            continue


def run_checks(catalog, only=None, milestone="m0", options=None):
    """跑检查。`only` 是同 id 列表（如 ["c1","c4"]）；未实现的 id 被跳过并给出 warning。

    `options` 合并进传给每项检查的 options：`milestone`，以及给测试/特殊环境用的
    `probe_paths`（C4 子进程额外的 sys.path）、`catalog_json`/`tools_json`/`docs_dir`（C13 生成物位置）。
    """
    _load_modules()

    merged = {"milestone": milestone}
    merged.update(options or {})
    selected = list(only) if only else sorted(CHECKS, key=check_order)
    report = Report()
    for check_id in selected:
        func = CHECKS.get(check_id)
        if func is None:
            report.add(check_id, "-", "该检查尚未实现", severity="warning")
            continue
        sub = Report()
        func(catalog, sub, merged)
        report.merged(sub)
    return report


def check_order(check_id):
    try:
        return int(check_id[1:])
    except ValueError:
        return 99
