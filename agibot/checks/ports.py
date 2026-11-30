"""C11 workflow 依赖无环（11 §5 I10）。

全部 workflow 的 `compose.uses` 图（含嵌套 workflow）不许成环——workflow 嵌套自引用是 I10 的反例。
只读清单、不 import 任何能力代码（检查零成本）。
"""

from . import register


@register("c11")
def check_ports(catalog, report, options):
    by_name = {cap.name: cap for cap in catalog}
    graph = {cap.name: [name for name in (cap.compose.uses if cap.compose else ())
                        if name in by_name and by_name[name].kind == "workflow"]
             for cap in catalog if cap.kind == "workflow"}
    report.checked = len(graph)
    state = {}

    def visit(node, path):
        state[node] = "visiting"
        for child in graph.get(node, ()):
            if state.get(child) == "visiting":
                cycle = path[path.index(child):] + [child] if child in path else [node, child]
                report.add("c11", node, f"workflow 依赖成环：{' → '.join(cycle)}（I10）")
            elif state.get(child) is None:
                visit(child, path + [child])
        state[node] = "done"

    for node in sorted(graph):
        if state.get(node) is None:
            visit(node, [node])
