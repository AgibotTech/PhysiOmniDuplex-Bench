"""C2 schema：每份清单通过 `capability.schema.json` + 模型层；M1 起禁止 legacy-bootstrap 残留。"""

from agibot.catalog.schema import load_schema, validate_manifest

from . import register

MILESTONES = ("m0", "m1", "m2", "m3", "m4")


@register("c2")
def check_schema(catalog, report, options):
    schema = load_schema()
    milestone = options.get("milestone", "m0")
    report.checked = 0
    for cap in catalog:
        report.checked += 1
        errors = validate_manifest(cap.to_dict(), where=cap.path or cap.name, schema=schema)
        for error in errors:
            report.add("c2", cap.name, error)
        if milestone != "m0" and cap.lifecycle.stability == "legacy-bootstrap":
            report.add("c2", cap.name, "stability 仍是 legacy-bootstrap；M1 起不允许残留（11 §2.7）")
    # 扫描期就被判为不合法、因此没进 items 的清单，也要在这里出现一次
    for error in catalog.errors:
        report.add("c2", "扫描", error)
