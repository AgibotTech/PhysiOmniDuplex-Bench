"""JSON Schema 的一个**够用子集**校验器，外加从模型输出里抠 JSON 的解析器。

为什么不用 `jsonschema`：引入运行时依赖违反不变量 I8（本项目运行期只依赖 `requests`）。
这里只实现智能体产物真正会用到的关键字，遇到不认识的关键字**跳过而不是报错**——
schema 是给模型看的契约，多写一个 `description` 不该让校验挂掉。

错误信息是要回灌给模型让它自己改的，所以每条都带 JSON Path 和「期望什么 / 实际什么」，
「validation failed」这种话对模型和人都没有用。
"""

import json
import re

__all__ = ["SchemaError", "validate", "check", "extract_json", "first_json_object"]

_TYPES = {
    "object": dict,
    "array": (list, tuple),
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


class SchemaError(ValueError):
    """校验失败。`errors` 是逐条可读的错误列表，直接回灌给模型即可。"""

    def __init__(self, errors):
        super().__init__("；".join(errors))
        self.errors = list(errors)


def check(instance, schema):
    """校验，不通过就抛 `SchemaError`。通过时返回 instance 本身，便于串联。"""
    errors = validate(instance, schema)
    if errors:
        raise SchemaError(errors)
    return instance


def validate(instance, schema, path="$"):
    """返回错误列表（空列表 = 通过）。不抛异常，因为调用方通常要把错误喂回给模型。"""
    if not isinstance(schema, dict) or not schema:
        return []
    errors = []
    _check_type(instance, schema, path, errors)
    if errors:
        return errors  # 类型都不对，再查字段只会产生一堆派生噪声
    _check_enum(instance, schema, path, errors)
    if isinstance(instance, dict):
        _check_object(instance, schema, path, errors)
    elif isinstance(instance, (list, tuple)):
        _check_array(instance, schema, path, errors)
    elif isinstance(instance, str):
        _check_string(instance, schema, path, errors)
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        _check_number(instance, schema, path, errors)
    return errors


def _type_name(value):
    if isinstance(value, bool):
        return "boolean"
    for name, python_type in _TYPES.items():
        if name in ("number", "boolean"):
            continue
        if isinstance(value, python_type):
            return name
    return type(value).__name__


def _check_type(instance, schema, path, errors):
    expected = schema.get("type")
    if not expected:
        return
    names = [expected] if isinstance(expected, str) else list(expected)
    for name in names:
        python_type = _TYPES.get(name)
        if python_type is None:
            return  # 不认识的类型名不拦
        if name != "boolean" and isinstance(instance, bool):
            continue  # Python 里 True 是 int，但 JSON 里 boolean 不是 number
        if isinstance(instance, python_type):
            return
    errors.append(f"{path}：类型应为 {'/'.join(names)}，实际是 {_type_name(instance)}")


def _check_enum(instance, schema, path, errors):
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}：{instance!r} 不在允许取值 {schema['enum']} 内")
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}：应为 {schema['const']!r}，实际 {instance!r}")


def _check_object(instance, schema, path, errors):
    properties = schema.get("properties") or {}
    for key in schema.get("required") or ():
        if key not in instance:
            errors.append(f"{path}：缺少必填字段 {key!r}")
    if schema.get("additionalProperties") is False:
        extra = sorted(set(instance) - set(properties))
        if extra:
            errors.append(f"{path}：出现未定义字段 {extra}（该对象不允许额外字段）")
    for key, subschema in properties.items():
        if key in instance:
            errors.extend(validate(instance[key], subschema, f"{path}.{key}"))
    value_schema = schema.get("additionalProperties")
    if isinstance(value_schema, dict):
        for key in sorted(set(instance) - set(properties)):
            errors.extend(validate(instance[key], value_schema, f"{path}.{key}"))


def _check_array(instance, schema, path, errors):
    if "minItems" in schema and len(instance) < schema["minItems"]:
        errors.append(f"{path}：至少需要 {schema['minItems']} 个元素，实际 {len(instance)} 个")
    if "maxItems" in schema and len(instance) > schema["maxItems"]:
        errors.append(f"{path}：最多 {schema['maxItems']} 个元素，实际 {len(instance)} 个")
    item_schema = schema.get("items")
    if isinstance(item_schema, dict):
        for index, item in enumerate(instance):
            errors.extend(validate(item, item_schema, f"{path}[{index}]"))


def _check_string(instance, schema, path, errors):
    if "minLength" in schema and len(instance) < schema["minLength"]:
        errors.append(f"{path}：长度至少 {schema['minLength']}，实际 {len(instance)}")
    if "maxLength" in schema and len(instance) > schema["maxLength"]:
        errors.append(f"{path}：长度至多 {schema['maxLength']}，实际 {len(instance)}")
    pattern = schema.get("pattern")
    if pattern and not re.search(pattern, instance):
        errors.append(f"{path}：{instance!r} 不匹配模式 {pattern}")


def _check_number(instance, schema, path, errors):
    if "minimum" in schema and instance < schema["minimum"]:
        errors.append(f"{path}：应 ≥ {schema['minimum']}，实际 {instance}")
    if "maximum" in schema and instance > schema["maximum"]:
        errors.append(f"{path}：应 ≤ {schema['maximum']}，实际 {instance}")
    if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
        errors.append(f"{path}：应 > {schema['exclusiveMinimum']}，实际 {instance}")
    if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
        errors.append(f"{path}：应 < {schema['exclusiveMaximum']}，实际 {instance}")


_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def extract_json(text):
    """从模型输出里取出一个 JSON 值，取不到返回 None。

    模型很难被完全约束成「只输出 JSON」：它会加代码块围栏、会在前面写一句「好的，这是结果：」。
    json_action 协议靠这个函数活着，所以宽容度就是可用性——但只宽容格式，不宽容内容。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    for candidate in _candidates(text):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def _candidates(text):
    stripped = text.strip()
    yield stripped
    for fenced in _FENCE.findall(text):
        yield fenced.strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        block = first_json_object(text, opener, closer)
        if block:
            yield block


def first_json_object(text, opener="{", closer="}"):
    """截取第一个括号配平的片段。字符串字面量里的括号不计数，否则 `{"a":"}"}` 会被切断。"""
    start = text.find(opener)
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None
