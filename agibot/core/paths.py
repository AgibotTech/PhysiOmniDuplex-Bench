from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT_DIR / "data"
OUTPUT_DIR = ROOT_DIR / "output"
# 长期记忆（persona/world）。是资产，进版本库——与随 run 走的 output/<run>/_memory/ 分开存，
# 混在一起会导致「跑一次实验污染了长期资产」（04 §1）
MEMORY_DIR = DATA_DIR / "memory"


def resolve_path(value):
    """case 文件里的路径 → 绝对路径。**相对路径按工程根解析，不按 cwd。**

    清单进版本库，所以里面写的是相对路径（`media/<subset>/x.mp4`）。若按 cwd 解析，
    从别的目录调 CLI 会静默判成「文件不存在」——`fdb_case_pack` 用 `is_file()` 判素材，
    错判的结果是「没给剧本」而不是报错。`~` 开头的是原作者的素材来源，展开后通常不存在，
    调用方本来就按可选处理。
    """
    if value is None:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT_DIR / path


#: case 文件里按路径解读的键。`annotation` 可能是内联对象，只有字符串才当路径。
SPEC_PATH_KEYS = ("video", "audio", "script", "label_from")


def resolve_spec_paths(spec):
    """一条 case：路径键 → 绝对路径（其余字段原样保留）。"""
    resolved = dict(spec)
    for key in SPEC_PATH_KEYS:
        if isinstance(resolved.get(key), str):
            resolved[key] = str(resolve_path(resolved[key]))
    if isinstance(resolved.get("annotation"), str):
        resolved["annotation"] = str(resolve_path(resolved["annotation"]))
    source = resolved.get("source")
    if isinstance(source, dict) and isinstance(source.get("script"), str):
        # 只对 `video_pause` 那批有意义（混音 run 的目录由它推出），不存在就交给调用方当可选
        resolved["source"] = dict(source, script=str(resolve_path(source["script"])))
    return resolved
