"""C3 目录布局：domain 与目录领域段一致、SKILL.md 存在、形态 B 子目录不含 .py。"""

from pathlib import Path

from . import register

# domain → 允许的目录领域段（capabilities/ 下的一级目录）
DOMAIN_DIRS = {"simulation": "simulation", "evaluation": "evaluation"}


@register("c3")
def check_layout(catalog, report, options):
    report.checked = 0
    for cap in catalog:
        report.checked += 1
        directory = Path(cap.path)
        if not directory.is_dir():
            report.add("c3", cap.name, f"清单目录不存在：{directory}")
            continue
        if not (directory / "SKILL.md").is_file():
            report.add("c3", cap.name, "缺少 SKILL.md（11 §2 要求每个能力目录都有）")
        if cap.kind == "task":
            _check_capability_dir(cap, directory, report)
        elif cap.kind in ("tool", "agent"):
            _check_agent_dir(cap, directory, report)
        elif cap.kind == "adapter":
            if directory.name != cap.leaf_name and (directory / "impl.py").exists():
                pass  # adapter 的 impl 由 M3 落地；形状在 WP-G
        elif cap.kind == "workflow":
            pass
        elif cap.kind == "page":
            _check_page_dir(cap, directory, report)


def _check_page_dir(cap, directory, report):
    """`agibot/apps/<app>/pages/<页>/`：页面清单与它服务的那个 app 同目录，叶名 = 目录名。"""
    parts = _relative(cap).parts
    if len(parts) != 5 or parts[:2] != ("agibot", "apps") or parts[3] != "pages":
        report.add("c3", cap.name, f"page 清单应位于 agibot/apps/<app>/pages/<叶名>/ 下，实际 {_relative(cap)}")
        return
    if parts[4] != cap.leaf_name:
        report.add("c3", cap.name, f"页面目录名 {parts[4]!r} 与能力叶名 {cap.leaf_name!r} 不一致")


def _relative(cap):
    """相对 "agibot/" 的路径。按最后一段 `agibot` 切，测试里的临时根目录也适用。"""
    parts = Path(cap.path).resolve().parts
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == "agibot":
            return Path(*parts[index:])
    return Path(cap.path)


def _check_capability_dir(cap, directory, report):
    parts = _relative(cap).parts
    # 期望：agibot/capabilities/<domain-dir>/<叶名>/…（形态 A）
    #   或：agibot/capabilities/<domain-dir>/<包>/<叶名>/（形态 B）
    if len(parts) < 4 or parts[0] != "agibot" or parts[1] != "capabilities":
        report.add("c3", cap.name, f"task 清单必须位于 agibot/capabilities/<domain>/ 下，实际 {_relative(cap)}")
        return
    expected_dir = DOMAIN_DIRS.get(cap.domain)
    if expected_dir is None:
        report.add("c3", cap.name, f"task 的 domain={cap.domain!r} 没有对应目录（11 §2 只允许 capabilities 领域）")
    elif parts[2] != expected_dir:
        report.add("c3", cap.name, f"domain={cap.domain} 的目录领域段应为 {expected_dir!r}，实际 {parts[2]!r}")
    # 形态 B：能力目录位于另一个代码包目录之下时，子目录里不应有 .py
    if len(parts) > 4:
        stray = sorted(p.name for p in directory.glob("*.py"))
        if stray:
            report.add("c3", cap.name, f"形态 B 的能力目录不应含 .py，实际有 {stray}")


def _check_agent_dir(cap, directory, report):
    parts = _relative(cap).parts
    expected = ("agibot", "agents", "tools") if cap.kind == "tool" else ("agibot", "agents", "roles")
    if parts[:3] != expected:
        report.add("c3", cap.name, f"kind={cap.kind} 的清单应位于 {'/'.join(expected)}/ 下，实际 {_relative(cap)}")
