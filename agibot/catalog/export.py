"""把 `Catalog` 投影成对外消费的形态（11 §2 / 04 §5）。

四类投影：

- `to_catalog_json`：`data/catalog/capabilities.json`，供任意 agent harness 一次装载；
- `to_tool_specs`：OpenAI function-calling 的 tools 数组，参数由清单合成 JSON Schema；
- `render_markdown`：`docs/generated/*.md`，人工阅读 + C13 漂移比对；
- `render_skills`：按 Agent Skills 格式投影 SKILL.md 到指定目录。**只在显式 `--skills` 时才写**
  （D12）；源文件不带 frontmatter，名字与描述只在清单里。

生成物全部带 `GENERATED_BY` 标记，禁止手改（I8）。
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = [
    "GENERATED_BY",
    "CATALOG_JSON_PATH",
    "TOOLS_JSON_PATH",
    "DOCS_DIR",
    "DEFAULT_SKILLS_DIR",
    "GENERATED_FILES",
    "to_catalog_json",
    "to_tool_specs",
    "render_markdown",
    "render_skills",
    "write_all",
    "check_generated",
]

GENERATED_BY = "agibot.catalog.export"

from agibot.core.paths import DATA_DIR, ROOT_DIR  # noqa: E402

CATALOG_JSON_PATH = DATA_DIR / "catalog" / "capabilities.json"
TOOLS_JSON_PATH = DATA_DIR / "catalog" / "tools.json"
DOCS_DIR = ROOT_DIR / "docs" / "generated"

#: `export --skills` 不给目录时的落点。**不在任何别的路径上默认写它**——投影会覆盖目标目录，
#: 所以只有显式要投影时才动这里。
DEFAULT_SKILLS_DIR = ROOT_DIR / ".claude" / "skills"

GENERATED_FILES = {
    "CAPABILITIES.md": "能力总表，按领域分组",
    "DEPENDENCY_GRAPH.md": "workflow → 能力的依赖图与反向索引",
    "CLI.md": "CLI 子命令与能力名对照",
}

_MD_HEADER = "<!-- 由 `python3 -m agibot.catalog export` 生成，请勿手改 -->\n"

# 参数 JSON 类型名 ← 清单里的 Param.type
_TYPE_MAP = {
    "string": "string", "integer": "integer", "number": "number", "boolean": "boolean",
    "array": "array", "object": "object", "null": "null",
}


# ---------------------------------------------------------------- JSON 投影


def _capability_payload(catalog, cap):
    payload = cap.to_dict()
    payload["tool_name"] = cap.tool_name
    payload["dependents"] = catalog.dependents(cap.name)
    return payload


def to_catalog_json(catalog):
    return {
        "generated_by": GENERATED_BY,
        "schema_version": "1",
        "capabilities": [_capability_payload(catalog, cap) for cap in catalog],
    }


def _param_schema(param):
    """Param → JSON Schema 片段（只包含"给模型看"的部分）。"""
    type_ = param.type
    if isinstance(type_, list):
        types = [_TYPE_MAP.get(name, name) for name in type_]
        schema = {"type": types}
    else:
        schema = {"type": _TYPE_MAP.get(type_, type_)}
    if param.enum:
        schema["enum"] = list(param.enum)
    if param.description:
        schema["description"] = param.description
    if param.has_default:
        schema["default"] = param.default
    return schema


def _tool_parameters(cap):
    """`inputs ∪ params` 合成一个 object schema。注入项不出现在工具参数里（它们不可序列化）。"""
    properties = {}
    required = []
    for name, port in cap.inputs.items():
        entry = {"type": "string", "description": port.description}
        if port.media == "json" and port.schema:
            entry["type"] = ["string", "object"]
        elif port.media in ("value", "records"):
            entry["type"] = ["string", "object", "array"]
        properties[name] = entry
        if port.required:
            required.append(name)
    for name in cap.param_names:
        param = cap.params[name]
        properties[name] = _param_schema(param)
        if param.required:
            required.append(name)
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _tool_description(cap):
    tail = f"（{cap.kind}/{cap.role}；成本 {cap.cost.klass}，模型调用 {cap.cost.model_calls}）"
    return (cap.summary + " " + tail).strip()


def to_tool_specs(catalog, names=None):
    selected = [catalog.get(name) for name in names] if names else list(catalog)
    return [
        {
            "type": "function",
            "function": {
                "name": cap.tool_name,
                "description": _tool_description(cap),
                "parameters": _tool_parameters(cap),
            },
        }
        for cap in selected
    ]


# ---------------------------------------------------------------- Markdown 投影


def _cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def _render_capabilities(catalog):
    lines = [_MD_HEADER, "# 能力总表\n",
             f"共 {len(catalog)} 个能力。总览见 `README.md`；"
             "一行一项，详细契约在各自的 `capability.json` 与 `SKILL.md`。\n"]
    domains = {}
    for cap in catalog:
        domains.setdefault(cap.domain, []).append(cap)
    for domain in sorted(domains):
        lines.append(f"## {domain}\n")
        lines.append("| 能力 | kind | role | 一句话 | CLI | 成本 | 网络 | 验收方 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for cap in domains[domain]:
            lines.append("| {} | {} | {} | {} | {} | {} | {} | {} |".format(
                f"`{_cell(cap.name)}`", cap.kind, cap.role, _cell(cap.title),
                f"`{_cell(cap.cli_name)}`" if cap.cli_name else "—",
                cap.cost.klass,
                "/".join(cap.effects.network) or "—",
                ", ".join(cap.evidence.verified_by) or "—",
            ))
        lines.append("")
    return "\n".join(lines)


def _render_dependency_graph(catalog):
    lines = [_MD_HEADER, "# 依赖图\n",
             "只画 `compose.uses`（能力之间的直接依赖）。反向索引回答\"改动这个能力会牵动谁\"。\n"]
    workflows = [cap for cap in catalog if cap.compose is not None and cap.compose.uses]
    lines.append("```mermaid")
    lines.append("graph LR")
    for cap in workflows:
        node = cap.name.replace(".", "_")
        for target in cap.compose.uses:
            lines.append(f"    {node}[\"{cap.name}\"] --> {target.replace('.', '_')}[\"{target}\"]")
    lines.append("```\n")
    lines.append("## 反向索引\n")
    lines.append("| 能力 | 被谁使用 |")
    lines.append("|---|---|")
    for cap in catalog:
        users = catalog.dependents(cap.name)
        if users:
            lines.append(f"| `{cap.name}` | {', '.join(f'`{u}`' for u in users)} |")
    lines.append("")
    return "\n".join(lines)


def _render_cli(catalog):
    lines = [_MD_HEADER, "# CLI 对照表\n",
             f"共 {len([c for c in catalog if c.cli_name])} 个能力暴露 CLI 子命令。"
             "`python3 bench_cli.py <子命令> --help` 的参数由清单 `params[*].cli` 定义（M4 起由清单生成）。\n"]
    lines.append("| CLI 子命令 | 能力 | 所在模块 |")
    lines.append("|---|---|---|")
    for cap in sorted(catalog, key=lambda c: c.cli_name or ""):
        if not cap.cli_name:
            continue
        lines.append(f"| `{cap.cli_name}` | `{cap.name}` | `{cap.entrypoint.rsplit(':', 1)[0]}` |")
    lines.append("")
    return "\n".join(lines)


def render_markdown(catalog):
    return {
        "CAPABILITIES.md": _render_capabilities(catalog),
        "DEPENDENCY_GRAPH.md": _render_dependency_graph(catalog),
        "CLI.md": _render_cli(catalog),
    }


def render_skills(catalog, out_dir, names=None):
    """把 SKILL.md 投影成 Agent Skills 格式（frontmatter 由清单填）。返回写出的路径列表。

    目标目录是**平铺的** `<out_dir>/<叶名>/SKILL.md`（Agent Skills 的格式要求），而叶名在全库
    并不唯一（同名的 task / workflow / adapter 各有一份，如 `verify_session`）。撞名一律报错而不是
    后写覆盖——被覆盖掉的那一份不会留下任何痕迹，读的人只会看到"少了一个能力"。
    """
    selected = [catalog.get(name) for name in names] if names else list(catalog)
    by_leaf = {}
    for cap in selected:
        by_leaf.setdefault(cap.leaf_name, []).append(cap.name)
    clashes = {leaf: owners for leaf, owners in by_leaf.items() if len(owners) > 1}
    if clashes:
        detail = "；".join(f"{leaf}: {', '.join(sorted(owners))}" for leaf, owners in sorted(clashes.items()))
        raise ValueError(f"投影目标会撞名（叶名相同）：{detail}——用 names 只投其中一部分")
    written = []
    for cap in selected:
        source = Path(cap.path) / "SKILL.md"
        if not source.exists():
            raise FileNotFoundError(f"{cap.name}: 缺少 SKILL.md（{source}）")
        body = source.read_text(encoding="utf-8")
        target = Path(out_dir) / cap.leaf_name / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        frontmatter = (
            "---\n"
            f"name: {cap.leaf_name}\n"
            f"description: {cap.summary.strip()}\n"
            "---\n\n"
        )
        target.write_text(frontmatter + body, encoding="utf-8")
        written.append(str(target))
    return written


# ---------------------------------------------------------------- 写盘 / 比对


def _dump(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def write_all(catalog, catalog_json=CATALOG_JSON_PATH, tools_json=TOOLS_JSON_PATH, docs_dir=DOCS_DIR):
    """写出全部生成物，返回写出的路径列表。"""
    written = []
    for path, payload in ((catalog_json, to_catalog_json(catalog)), (tools_json, to_tool_specs(catalog))):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = _dump(payload if isinstance(payload, dict) else {"generated_by": GENERATED_BY, "tools": payload})
        path.write_text(text, encoding="utf-8")
        written.append(str(path))
    docs_dir = Path(docs_dir)
    docs_dir.mkdir(parents=True, exist_ok=True)
    for name, text in render_markdown(catalog).items():
        path = docs_dir / name
        path.write_text(text, encoding="utf-8")
        written.append(str(path))
    return written


def check_generated(catalog, catalog_json=CATALOG_JSON_PATH, tools_json=TOOLS_JSON_PATH, docs_dir=DOCS_DIR):
    """与磁盘上的生成物逐字节比对。返回差异描述列表（空 = 一致）。"""
    problems = []
    docs_dir = Path(docs_dir)
    expected = {}
    catalog_payload = to_catalog_json(catalog)
    tools_payload = {"generated_by": GENERATED_BY, "tools": to_tool_specs(catalog)}
    expected[Path(catalog_json)] = _dump(catalog_payload)
    expected[Path(tools_json)] = _dump(tools_payload)
    for name, text in render_markdown(catalog).items():
        expected[docs_dir / name] = text
    for path, text in expected.items():
        if not path.exists():
            problems.append(f"{path}: 生成物缺失，运行 `python3 -m agibot.catalog export`")
            continue
        current = path.read_text(encoding="utf-8")
        if current != text:
            problems.append(f"{path}: 与当前清单不一致，运行 `python3 -m agibot.catalog export` 重建")
    return problems
