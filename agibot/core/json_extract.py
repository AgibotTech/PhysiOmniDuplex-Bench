def extract_json_objects(text):
    """从 `text` 里扫出所有顶层 `{...}` 子串（按花括号配对，跳过字符串内部的花括号/引号）。

    不要求外层是一个合法 JSON 数组——实测模型偶尔会在某一项里引用原话时夹带未转义的英文
    双引号（如 `"用户说的是"change"..."`），这会让 `json.loads` 解析**整个数组**失败，进而
    让同一次批量输出里其它本来完好的项也被判定为解析失败。按花括号扫描把每一项的解析互相
    隔离，坏的那一项不再拖累其它项。
    """
    objects = []
    depth = 0
    start = None
    in_string = False
    escape = False
    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                objects.append(text[start : i + 1])
                start = None
    return objects
