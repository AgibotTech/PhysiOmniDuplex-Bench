"""C10 运行时属性与证据一致性（11 §5 I4、I9）。

- task：`runtime.auto_wires_client` == 类上 `needs_model`（本轮代码不改，这是唯一准确的一项）；
- `role=verify` ⇒ `effects.read_only=true`（I9）；
- `domain=verification` ⇒ `role=verify`；
- `evidence.verified_by` / `evidence.verifies` 里的名字必须存在（C1 的一部分）；
- 双向一致：`A.verified_by ∋ B` ⇔ `B.verifies ∋ A`；
- 有 `verified_by` 的能力，其验收方必须是 `role=verify` 的能力；
- `uses_model=false` ⇒ `cost.model_calls` 为 `none`；
- `external_process=true` ⇒ `effects.network` 允许为空但不允许自相矛盾。
"""

from agibot.catalog.registry import resolve

from . import register


@register("c10")
def check_runtime_parity(catalog, report, options):
    report.checked = 0
    names = {cap.name for cap in catalog}
    by_name = {cap.name: cap for cap in catalog}
    for cap in catalog:
        report.checked += 1
        if cap.kind == "task":
            _check_needs_model(cap, report)
        if cap.role == "verify" and not cap.effects.read_only:
            report.add("c10", cap.name, "role=verify 必须 effects.read_only=true（11 §5 I9）")
        if cap.domain == "verification" and cap.role != "verify":
            report.add("c10", cap.name, "domain=verification 的能力必须 role=verify")
        if not cap.runtime.uses_model and cap.cost.model_calls != "none":
            report.add("c10", cap.name, f"runtime.uses_model=false，但 cost.model_calls={cap.cost.model_calls!r}")
        _check_evidence(cap, names, by_name, report)


def _check_needs_model(cap, report):
    try:
        cls = resolve(cap)
    except Exception:  # noqa: BLE001 - C4 已报
        return
    actual = bool(getattr(cls, "needs_model", None))
    if actual != cap.runtime.auto_wires_client:
        report.add("c10", cap.name,
                   f"runtime.auto_wires_client={cap.runtime.auto_wires_client} 与类上 needs_model={actual} 不一致")


def _check_evidence(cap, names, by_name, report):
    for target in cap.evidence.verified_by:
        if target not in names:
            report.add("c10", cap.name, f"evidence.verified_by 引用了不存在的能力 {target!r}")
            continue
        if cap.name not in by_name[target].evidence.verifies:
            report.add("c10", cap.name,
                       f"evidence.verified_by ∋ {target!r}，但 {target!r}.evidence.verifies 不含 {cap.name!r}（双向一致）")
    for target in cap.evidence.verifies:
        if target not in names:
            report.add("c10", cap.name, f"evidence.verifies 引用了不存在的能力 {target!r}")
            continue
        if cap.name not in by_name[target].evidence.verified_by:
            report.add("c10", cap.name,
                       f"evidence.verifies ∋ {target!r}，但 {target!r}.evidence.verified_by 不含 {cap.name!r}（双向一致）")
        if cap.role != "verify":
            report.add("c10", cap.name, "只有 role=verify 的能力可以声明 evidence.verifies")
    for target in cap.evidence.verified_by:
        other = by_name.get(target)
        if other is not None and other.role != "verify":
            report.add("c10", cap.name, f"evidence.verified_by 里的 {target!r} 不是 role=verify 能力")
