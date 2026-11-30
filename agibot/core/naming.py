import re
from pathlib import Path

_UNSAFE_CHARS = re.compile(r"[^\w一-鿿-]+")

MAX_SLUG_LENGTH = 20

TEXT_DIGEST_LENGTH = 24

TIMESTAMP_DIGITS = 7  # 覆盖到 9999.999 秒（约 2.7 小时），当前数据集最长片段约 2099 秒


def slugify(text, max_length=MAX_SLUG_LENGTH):
    """将文本转为适合用作文件名片段的短字符串：去除文件系统不安全字符、截断长度。"""
    text = text.strip().replace("\n", " ")
    slug = _UNSAFE_CHARS.sub("_", text).strip("_")
    slug = slug[:max_length]
    return slug or "untitled"


def text_digest(text, max_length=TEXT_DIGEST_LENGTH):
    """一行可读摘要：折叠空白、超长截断并补省略号。**给人看的，不参与任何比对。**

    与 `slugify` 的区别是不做文件名安全化——标点要留着，读的人靠它认出「这是哪一句」。
    比对身份的那一半是 `common.text_hash`：摘要会截断，截断后相同的两段文本并不相同。
    """
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= max_length:
        return collapsed
    return collapsed[:max_length] + "…"


def format_timestamp(start, end):
    """将秒级起止时间格式化为定宽毫秒范围，如 0001400-0003740，避免文件名出现小数点。"""
    start_ms = round(float(start) * 1000)
    end_ms = round(float(end) * 1000)
    return f"{start_ms:0{TIMESTAMP_DIGITS}d}-{end_ms:0{TIMESTAMP_DIGITS}d}"


def source_timestamp_prefix(source_path, start, end):
    """源文件名与时间戳拼成的共享前缀，供切分/翻译语音两个步骤互相关联产物。"""
    return f"{Path(source_path).stem}_{format_timestamp(start, end)}"


def build_artifact_name(*parts, suffix):
    """通用产物文件名拼接：调用方需自行对自由文本片段先 slugify。"""
    return "_".join(str(part) for part in parts) + suffix
