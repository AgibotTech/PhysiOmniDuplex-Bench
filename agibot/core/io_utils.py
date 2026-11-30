"""落盘工具。

JSON 相关的几个函数把上游数据契约（上游源仓库文档、未随导出带入）的落盘规则
收在一处：`ensure_ascii=False, sort_keys=True` 不是风格偏好，字段顺序一旦随插入顺序变化，
L1「同 seed 逐字节复现」就不成立。谁都能顺手写一个 `json.dumps`，所以规则必须只有一个出口。
"""

import hashlib
import json
from pathlib import Path

JSON_INDENT = 2


def dumps_json(payload, indent=JSON_INDENT):
    """规范化 JSON 文本：排序键、不转义非 ASCII、缩进 2、末尾补换行。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=indent) + "\n"


def dumps_jsonl(records):
    """规范化 JSONL 文本：一行一条，不缩进。空序列返回空串而不是一个空行。"""
    return "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)


def content_hash(payload):
    """内容哈希，格式 `sha256:<hex>`，用于 script/manifest 里引用一份内容的身份。

    哈希的是规范化后的文本，所以「同一份内容、不同书写顺序」得到同一个哈希。
    """
    return "sha256:" + hashlib.sha256(dumps_json(payload).encode("utf-8")).hexdigest()


def text_hash(text):
    """一段纯文本的身份，格式同 `content_hash` 的 `sha256:<hex>`。

    与 `content_hash` 分开是因为哈希的**对象**不同：那个先把结构规范化成 JSON 再哈希，
    「同内容不同书写顺序」算同一个；这个哈希原样 utf-8 字节，一个空格的差别就是另一段文本。
    用在「渲染那一刻真正发给模型的是这一串字」这类事实上（渲染台账的 `instructions_sha256`），
    那里规范化恰恰是有害的——把差异抹掉，对账就查不出改动。
    """
    return "sha256:" + hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def read_json(path):
    """读取 JSON 文件。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json_output(directory, filename, payload):
    """按规范化格式写 JSON，返回写入路径。"""
    return _write_verbatim(directory, filename, dumps_json(payload), "utf-8")


def write_jsonl_output(directory, filename, records):
    """按规范化格式写 JSONL，返回写入路径。"""
    return _write_verbatim(directory, filename, dumps_jsonl(records), "utf-8")


def append_jsonl_line(path, record):
    """逐条追加写一行 JSON 到 path，用于运行时增量落盘（如运行时驱动层的
    runtime_log.jsonl：records 边产生边写，不适合 write_jsonl_output 那种要求整份 records
    先攒在内存里再一次性覆盖写的用法）。首次调用自动创建父目录，返回写入路径。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return path


def append_binary_chunk(path, data):
    """逐块追加二进制数据到 path，用于运行时持续增长的原始 PCM 流（对照 append_jsonl_line
    的逐行追加，这里追加的是不带分隔符的裸字节，调用方自己保证每次追加的是完整的采样点边界）。
    首次调用自动创建父目录，返回写入路径。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as handle:
        handle.write(data)
    return path


def write_csv_output(directory, filename, content):
    """写 CSV，用 UTF-8 with BOM——不带 BOM 的中文 CSV 在 Excel 里是乱码。"""
    return _write_verbatim(directory, filename, content, "utf-8-sig")


def _write_verbatim(directory, filename, content, encoding):
    """逐字节写文本：`newline=""` 关掉换行转换。

    `Path.write_text` 走的是 `newline=None`，在 Windows 上会把 `\\n` 写成 `\\r\\n`，
    L1「同 seed 逐字节复现」就跨不了平台。（`Path.write_text` 的 `newline` 参数是 3.10 才有的，
    本项目跑在 3.9，所以这里直接用 `open`。）
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    output_path = directory / filename
    with open(output_path, "w", encoding=encoding, newline="") as handle:
        handle.write(content)
    return output_path


def write_output(directory, filename, content):
    """按内容类型自动选择文本或二进制写法，返回写入路径。"""
    if isinstance(content, (bytes, bytearray)):
        return write_binary_output(directory, filename, bytes(content))
    return write_text_output(directory, filename, content)


def read_text(source):
    """读取输入文本：source 为存在的文件路径时读取文件内容，否则将其视为纯文本直接返回。"""
    path = Path(source)
    if path.exists() and path.is_file():
        return path.read_text(encoding="utf-8")
    return source


def write_text_output(directory, filename, content):
    """将文本写入 directory/filename，自动创建目录，返回写入路径。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    output_path = directory / filename
    output_path.write_text(content, encoding="utf-8")
    return output_path


def write_binary_output(directory, filename, data):
    """将二进制数据写入 directory/filename，自动创建目录，返回写入路径。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    output_path = directory / filename
    output_path.write_bytes(data)
    return output_path
