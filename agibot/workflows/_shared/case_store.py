"""跨批次复用的「素材摊平」产物仓库（内容寻址 + 硬链接）。

**为什么要有这一层**：三条 workflow 每次跑批都把同一批素材重新摊成 `<run>/001_cases/`。
换一个被测系统要重摊一次，换一批回归又要重摊一次。实测 `output/` 下 75 个
`001_cases/` 合计 35.6 GB，而同一 case 跨 SUT 的 `input.wav` / `input.mp4` 逐字节相同
（`shasum -a 256` 一致）——重复的是 95% 的媒体字节，不是标注。

**做法**：转换产物按「（协议, spec 指纹）」落进 `output/_case_store/`：

```
output/_case_store/
  blobs/<aa>/<sha256>                        内容块，只读 0444，按内容去重
  <protocol>/<subset>/<case_id>-<指纹12>/   一份产物的清单
      store.json                             files[]: {path, sha256, size}，外加协议/指纹/spec
```

每个 run 的 `001_cases/<subset>/<case_id>/` **仍然是一个真实目录、文件仍然是普通文件**，
所以下游（推流、判据、报告、`--cases-root`）一行不改；差别只在：

- **媒体文件是指向 blob 的硬链接**——跨批次、跨系统共享同一份字节，磁盘只占一份；
  物化后仍是 0444（写入会穿透到仓库）；
- **JSON / TXT 元数据是副本、补齐写位**——它们内嵌了各自 run 的绝对路径（`case.json` 的
  `case_dir`、`sequence.json` 的 `clips[].video`），而且 `ensure_official_fields` 会就地
  回填标注。硬链接它们等于让一个 run 的写入污染所有批次。

**协议**：产物的字节取决于转换代码（ffmpeg 参数、静音口径、官方字段派生、字段集）。协议号
写在产出方（`fdb_case_pack.PACK_PROTOCOL`），**凡是会改变产物
字节的实现改动都要手动加一**；不同协议各自一套数据、互不复用（"有多套协议就转出几套"）。
代码哈希只记进清单供审计，不参与失效判定——改一行注释不该让整批重摊，那要花几十分钟。

**为什么是硬链接而不是软链接**：软链接会把「原文件在哪」漏给下游（`Path.resolve()`、
`shutil.copy`、ffmpeg 的报错信息都会跟过去），而且删掉仓库目录后 run 目录里全是断链。
硬链接在文件系统层面就是同一个 inode：下游看到的是普通文件，`du` 只算一次。
跨卷（`EXDEV`）或文件系统不支持时回落到 `shutil.copy2`，此时只是退回"各存一份"，
不会失败。

**为什么 blob 是只读的**：硬链接的写入是**穿透**的——就地改写 run 目录里的 `input.wav`
会同时改掉所有批次共用的那一份。0444 让这种误操作当场报 `Permission denied`，而不是
静默污染历史批次。物化时**元数据副本会补上写位**（`annotation.json` 要被
`ensure_official_fields` 就地回填），媒体不补：它改的是共用 inode，而跑批侧本来也不写那两
个文件。真的需要一份可写的媒体，走 `fdb_case_pack` 重新摊一份（协议号或 spec 指纹会变）。
"""

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.core.paths import OUTPUT_DIR

#: 仓库根。与 `output/_case_briefs/`、`output/_event_labels/` 同类：跨批次共享的派生产物，
#: 不属于任何一批。可用 `ensure(store_root=...)` 覆盖（测试用），传 `""` / `False` 关闭。
DEFAULT_STORE_ROOT = OUTPUT_DIR / "_case_store"

#: 这些后缀的文件按「内容块」处理：只存一份、硬链进 run 目录。
#: 其余（JSON / TXT / 小二进制）一律复制——它们要么内嵌路径，要么就是给这次 run 改的。
MEDIA_SUFFIXES = frozenset({
    ".wav", ".mp4", ".mov", ".m4a", ".flac", ".mp3", ".aac", ".ogg", ".webm",
    ".png", ".jpg", ".jpeg",
})

#: 复制时要按「路径前缀」改写的文本后缀。
TEXT_SUFFIXES = frozenset({".json", ".jsonl", ".txt", ".md", ".csv", ".yaml", ".yml"})

#: 清单文件名。放在条目目录里，**不**进 `files[]`（它不是产物）。
MANIFEST_NAME = "store.json"


class CaseStoreError(RuntimeError):
    """仓库不可用（无法发布、无法物化）。调用方不吞：产物缺失必须当场报。"""


def _now():
    return datetime.now().isoformat(timespec="seconds")


def media_identity(path):
    """媒体文件的内容身份：`(绝对路径, 大小, mtime_ns)`。

    **不能只用路径**：同一条素材被重新录制/重新导出后路径不变，指纹若只含路径，
    新批次会拿到旧片段的媒体字节，而下游不会报错——只会算出一堆对不上的时间戳。
    mtime + size 是廉价的"这份文件变过没有"，打包器保证「改了片段必然重写文件」。
    路径不存在时记 `None`，让打包器按它自己的规则报错（这里不替它判断）。
    """
    if not path:
        return None
    item = Path(str(path)).expanduser()
    try:
        stat = item.stat()
    except OSError:
        return {"path": str(item), "size": None, "mtime_ns": None}
    return {"path": str(item.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def material_of(spec):
    """打包 spec → 指纹材料：媒体类字段折成内容身份，其余字段原样。

    覆盖的字段就是**会影响产物字节**的那些：`audio` / `video` / `script` 换成文件身份，
    `sequence.clips[].video` 逐个换，`annotation`（内联或路径）、`mute_spans`、`clip`、
    `pad_end_s`、`language`、`task`、`windows` 原样进指纹——标注改了，产物里的
    `annotation.json` 就变了，必须是一份新的转换结果。
    """
    material = {}
    for key, value in (spec or {}).items():
        if key in ("audio", "video", "script", "label_from"):
            material[key] = media_identity(value) if isinstance(value, str) else value
        elif key == "annotation" and isinstance(value, str):
            material[key] = media_identity(value)
        elif key == "sequence":
            sequence = dict(value or {})
            clips = []
            for clip in sequence.get("clips") or ():
                item = dict(clip)
                if isinstance(item.get("video"), str):
                    item["video"] = media_identity(item["video"])
                clips.append(item)
            sequence["clips"] = clips
            material[key] = sequence
        else:
            material[key] = value
    return material


def fingerprint(material):
    """指纹材料 → 12 位十六进制。同一份材料永远同一个值，字段书写顺序不影响。"""
    text = dumps_json(material)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def rooted(pack, text):
    """把「按 `<out_dir>/<subset>/<case_id>` 写」的打包器包成 `produce(case_dir)`。

    `fdb_case_pack` 的目录形状由 `subset` / `case_id` 决定，而仓库层只给它一个空的 case
    目录。`case_dir.parent.parent` 就是那个 out_dir：仓库内的暂存目录是
    `<staging>/<subset>/<case_id>`，关闭仓库时是 `<cases_root>/<subset>/<case_id>`，
    两种情形下都成立。
    """
    def produce(case_dir):
        pack(text, out_dir=str(Path(case_dir).parent.parent))
    return produce


def store_enabled():
    """这套转换产物走不走跨批次仓库。**默认走**，`AGENT_LOOP_CASE_STORE=off` 关掉。

    关掉时退回旧行为（每个 run 各存一份媒体）。开关存在是因为仓库依赖硬链接：
    卷上放不下第二份、或有人要按批次整体搬走目录时，关掉更省事。用环境变量而不是命令行
    参数：它只影响"存到哪"，不影响任何指标口径，不值得占一个 CLI 参数位。
    """
    return str(os.environ.get("AGENT_LOOP_CASE_STORE", "on")).strip().lower() not in (
        "off", "0", "false", "no")


def store_root_of(store_root=None):
    """本次该用的仓库根：显式给的 > 环境变量 `AGENT_LOOP_CASE_STORE_ROOT` > 默认 > 关闭。

    **关闭时返回 `""`**（`ensure` 认这个值走「直接产出」）。`AGENT_LOOP_CASE_STORE_ROOT`
    让一批实验可以整体隔离到另一个目录，不与日常仓库互相污染。
    """
    if store_root is not None:
        return store_root
    override = os.environ.get("AGENT_LOOP_CASE_STORE_ROOT", "").strip()
    if override:
        return override
    if not store_enabled():
        return ""
    return DEFAULT_STORE_ROOT


def ensure(material, case_dir, produce, *, protocol, subset=None, case_id=None,
           store_root=None, produced_by=None):
    """保证 `case_dir` 里是一份完整的转换产物，返回 `{entry, reused, store}`。

    命中仓库时只做物化（硬链接 + 复制元数据），**不再调用 `produce`**；未命中时先在仓库
    自己的暂存目录里产一份、发布成条目，再从条目物化——**永远不会让产出方直接写进
    `case_dir`**。这一条是硬链接安全的前提：打包器用 `ffmpeg -y` 就地覆盖目标文件，
    对着一个已存在的硬链接跑就会改掉所有批次共用的那一份。

    `store_root` 不给时按 `store_root_of()` 解析（环境变量 > 默认）；传 `""` / `False`
    关闭仓库，退回「直接产出到 `case_dir`」（旧行为）。
    `subset` / `case_id` 缺省时从 `case_dir` 的最后两段取。
    """
    case_dir = Path(case_dir)
    case_dir.parent.mkdir(parents=True, exist_ok=True)
    case_dir.mkdir(parents=True, exist_ok=True)
    store_root = store_root_of(store_root)
    if not store_root:
        produce(case_dir)
        return {"entry": None, "reused": False, "store": False}

    subset = subset or case_dir.parent.name
    case_id = case_id or case_dir.name
    if "/" in protocol or "\\" in protocol or not protocol:
        raise CaseStoreError("协议号不能为空、不能含路径分隔符：{!r}".format(protocol))
    key = fingerprint(material)
    root = Path(store_root)
    entry = root / protocol / subset / "{}-{}".format(case_id, key)

    reused = _entry_problem(entry) is None
    if not reused:
        _publish(entry, material, produce, protocol=protocol, subset=subset,
                 case_id=case_id, key=key, produced_by=produced_by)
    _materialize(entry, case_dir)
    return {"entry": str(entry), "reused": reused, "store": True}


def _publish(entry, material, produce, *, protocol, subset, case_id, key, produced_by):
    """在暂存目录里产一份 → 内容入 blob → 清单 → 原子改名到条目路径。

    暂存放在 `store_root/.staging-<pid>-<rand>/`，与条目**同一个卷**：`os.rename` 因此是
    原子的（跨卷会退化成拷贝，而拷贝到一半中断就是一个半成品条目）。

    **条目目录里只留 `store.json`**：内容已经全部进了 blob，留一份原件等于把仓库的占用
    翻倍（实测一份 209 场的摊平会从 998 MB 变 2 GB）。物化只读 blob，不读条目里的文件；
    `produced_at` 记的是产出位置，只用来做路径前缀改写，不需要那个目录还在。

    并发的两个进程可能同时发布同一个条目：`os.rename` 到非空目录会失败，失败后重新检查
    条目是否已完整（另一个进程赢了），完整就认它。这样不需要锁文件。
    """
    store = entry.parent.parent.parent
    (entry.parent).mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(store)))
    try:
        staged = staging_root / subset / case_id
        staged.mkdir(parents=True, exist_ok=True)
        produce(staged)
        files = _snapshot(staged, store / "blobs")
        manifest = {
            "protocol": protocol,
            "spec_fingerprint": key,
            "subset": subset,
            "case_id": case_id,
            "produced_by": produced_by,
            "produced_at": str(staged),
            "created_at": _now(),
            "files": files,
            "material": material,
        }
        for path in sorted(staged.rglob("*")):
            if path.is_file():
                path.unlink()
        (staged / MANIFEST_NAME).write_text(dumps_json(manifest), encoding="utf-8")
        try:
            os.rename(staged, entry)
        except OSError:
            # 目录已存在（另一个进程刚发布完）。它坏就丢掉再来一次，好就用它。
            if _entry_problem(entry) is not None:
                _discard(entry)
                os.rename(staged, entry)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def _snapshot(case_dir, blobs_root):
    """产出的每个文件 → `(相对路径, blob 绝对路径, 大小)`；内容相同只存一份。"""
    files = []
    for path in sorted(case_dir.rglob("*")):
        if not path.is_file() or path.name == MANIFEST_NAME:
            continue
        relative = path.relative_to(case_dir).as_posix()
        digest = _sha256(path)
        blob = _blob_path(blobs_root, digest)
        if not blob.is_file() or blob.stat().st_size != path.stat().st_size:
            blob.parent.mkdir(parents=True, exist_ok=True)
            temp = blob.with_name(blob.name + ".tmp-{}".format(os.getpid()))
            shutil.copyfile(path, temp)
            os.chmod(temp, 0o444)
            os.replace(temp, blob)
        files.append({"path": relative, "sha256": digest, "size": path.stat().st_size,
                      "media": path.suffix.lower() in MEDIA_SUFFIXES})
    return files


def _blob_path(blobs_root, digest):
    return Path(blobs_root) / digest[:2] / digest


def _sha256(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _entry_problem(entry):
    """条目可不可用。返回 `None` 表示可用，否则是一句人能读的原因。

    判据是「清单能读、每个文件都在、大小与 sha256 记录的**大小**一致」。**不重算 sha256**：
    条目一旦发布就不再被改写（blob 0444），每个 case 几百 MB 的全量哈希会把每次命中的
    开销抬到秒级。需要逐字节核验时用 `verify_entry(entry, full=True)`。
    """
    manifest_path = Path(entry) / MANIFEST_NAME
    if not manifest_path.is_file():
        return "清单不存在"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as error:
        return "清单不是合法 JSON：{}".format(error)
    blobs_root = Path(entry).parent.parent.parent / "blobs"
    for item in manifest.get("files") or ():
        blob = _blob_path(blobs_root, item.get("sha256") or "")
        if not blob.is_file():
            return "内容块缺失：{}".format(item.get("path"))
        if blob.stat().st_size != item.get("size"):
            return "内容块大小不符：{}".format(item.get("path"))
    return None


def verify_entry(entry, full=False):
    """核对一个条目。`full=True` 时逐字节重算每个 blob 的 sha256（慢，供审计/脚本用）。"""
    problem = _entry_problem(entry)
    if problem is not None or not full:
        return problem
    manifest = json.loads((Path(entry) / MANIFEST_NAME).read_text(encoding="utf-8"))
    blobs_root = Path(entry).parent.parent.parent / "blobs"
    for item in manifest.get("files") or ():
        blob = _blob_path(blobs_root, item["sha256"])
        if _sha256(blob) != item["sha256"]:
            return "内容块哈希不符：{}".format(item.get("path"))
    return None


def _discard(entry):
    """丢掉一个坏条目：先改名再删，避免"删到一半又有人物化"的半状态。"""
    trash = Path(entry).with_name("{}.trash-{}".format(Path(entry).name, os.getpid()))
    try:
        os.rename(entry, trash)
    except OSError:
        return
    shutil.rmtree(trash, ignore_errors=True)


def _materialize(entry, case_dir):
    """条目 → run 的 case 目录：媒体硬链接、元数据复制并按路径前缀改写。"""
    manifest_path = Path(entry) / MANIFEST_NAME
    if not manifest_path.is_file():
        raise CaseStoreError("条目清单不存在：{}".format(manifest_path))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    produced_at = manifest.get("produced_at") or str(entry)
    blobs_root = Path(entry).parent.parent.parent / "blobs"
    for item in manifest.get("files") or ():
        blob = _blob_path(blobs_root, item["sha256"])
        target = Path(case_dir) / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            target.unlink()
        if item.get("media"):
            _link_or_copy(blob, target)
        else:
            _copy_rebased(blob, target, item["path"], produced_at, str(case_dir))
            # 元数据必须是这个 run 可写的：`ensure_official_fields` 会就地回填
            # `annotation.json`，续跑与人工修标注也要写。`_copy_rebased` 沿用了 blob 的
            # 0444，这里补上写位（副本有自己的 inode，改它不影响仓库）。
            #
            # **媒体不补**：媒体是硬链接，`chmod` 改的是共用的 inode，等于把只读保护关掉。
            # 跑批侧本来也不写 `input.wav` / `input.mp4`（解码出来的 PCM、抽出的帧都写到
            # 别的文件里），所以只读没有代价。
            _make_writable(target)
    _drop_stale(case_dir, manifest)


#: 转换产物里"有没有"会改变含义的文件/目录。换协议重摊时，上一份留下的必须清掉：
#: 新协议不再产视频而旧 `input.mp4` 还在，推流侧会照推一段不属于这份数据的画面。
#: 只列这几个而不是整个目录：`output.wav` / `transcript.json` / `frames/` 是**跑批产物**，
#: 不属于转换结果，删了会丢模型轨。
STALE_CANDIDATES = ("input.mp4", "clips")


def _drop_stale(case_dir, manifest):
    """条目里没有、而 case 目录里还留着的转换产物 → 删掉。"""
    present = {item["path"].split("/")[0] for item in manifest.get("files") or ()}
    for name in STALE_CANDIDATES:
        if name in present:
            continue
        target = Path(case_dir) / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()


def _make_writable(target):
    target = Path(target)
    try:
        mode = target.stat().st_mode
        os.chmod(target, mode | 0o200)
    except OSError:
        # 权限改不了不该让摊平失败：读是够的，只是这个 run 不能就地改它。
        return


def _link_or_copy(source, target):
    """硬链接；跨卷或不支持时回落复制。

    `EXDEV`：不同文件系统。`EPERM` / `EACCES` / `EMLINK`：文件系统不允许多链接
    （部分网络盘、或链接数上限）。三种都只让存储退化成"各存一份"，不该让跑批失败。
    """
    try:
        os.link(str(source), str(target))
        return
    except OSError as error:
        if error.errno not in (18, 1, 13, 31):  # EXDEV / EPERM / EACCES / EMLINK
            raise
    shutil.copy2(str(source), str(target))


def _copy_rebased(source, target, relative, produced_at, case_dir):
    """文本类文件：复制字节，并把产出时的暂存路径换成这个 run 的 case 目录。

    这一步不是可选的：`case.json` 的 `case_dir` / `audio` / `video`、`sequence.json` 的
    `clips[].video` 都是**绝对路径**，而条目是在暂存目录里产出的。不改写的话，
    多片段 session 会去读一个已经被删掉的暂存路径。前缀就是「产出时的 case 目录」这一个
    （清单里的 `produced_at`），JSON 逐值替换、其余文本全文替换，键序与缩进由
    `dumps_json` 重新规范化——产出的文本因此仍与「直接摊到 run 目录」逐字节一致。
    """
    relative_path = Path(relative)
    if not any(suffix.lower() in TEXT_SUFFIXES for suffix in relative_path.suffixes):
        shutil.copy2(str(source), str(target))
        return
    # 只换「产出目录」这一个前缀：case 目录里每个绝对路径都以它开头（`case_dir` 本身、
    # `audio` / `video`、`sequence.clips[].video`），换掉它就是全部。
    pairs = [(produced_at, str(case_dir))]
    text = Path(source).read_text(encoding="utf-8")
    if not any(old in text for old, _new in pairs):
        # 没有任何路径要改就逐字节复制：`dumps_json` 会重排键，而"这份产物与以前摊出来的
        # 逐字节相同"本身就是一条有用的性质（跨批对照时可以直接 `cmp`）。
        shutil.copy2(str(source), str(target))
        return
    if relative_path.suffix.lower() in (".json", ".jsonl"):
        text = _rebase_json_text(text, pairs)
    else:
        for old, new in pairs:
            text = text.replace(old, new)
    target.write_text(text, encoding="utf-8")


def _rebase_json_text(text, pairs):
    """JSON 文本里的每个字符串值做前缀替换，其余字节（缩进、键序）由 `dumps_json` 重新规范化。

    解析不了就原样返回——一份不是 JSON 的 `.json` 该由读它的人报错，不该在这里抛。
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    return dumps_json(_rebase_payload(payload, pairs))


def _rebase_payload(value, pairs):
    if isinstance(value, str):
        for old, new in pairs:
            if value.startswith(old):
                return new + value[len(old):]
        return value
    if isinstance(value, list):
        return [_rebase_payload(item, pairs) for item in value]
    if isinstance(value, dict):
        return {key: _rebase_payload(item, pairs) for key, item in value.items()}
    return value


def entries(store_root=DEFAULT_STORE_ROOT):
    """仓库里的全部条目（`store.json` 所在目录），按路径排序。"""
    root = Path(store_root)
    if not root.is_dir():
        return []
    return sorted(path.parent for path in root.glob("*/*/*/" + MANIFEST_NAME))


# ---------------------------------------------------------------------------
# 盘点（只读）：`python3 -m agibot.workflows._shared.case_store report [--store …] [--json]`
# ---------------------------------------------------------------------------

def _inode(path):
    try:
        return path.stat().st_ino
    except OSError:
        return None


def _entry_rows(store_root):
    """每个条目一行：协议、条目目录、case_id、subset、文件数、逻辑字节数。"""
    root = Path(store_root)
    rows = []
    for entry in entries(root):
        try:
            payload = json.loads((entry / MANIFEST_NAME).read_text(encoding="utf-8"))
        except ValueError:
            continue
        files = payload.get("files") or []
        rows.append({
            "protocol": payload.get("protocol") or entry.parent.parent.name,
            "entry": str(entry.relative_to(root)),
            "case_id": payload.get("case_id"),
            "subset": payload.get("subset"),
            "files": len(files),
            "bytes": sum(int(item.get("size") or 0) for item in files),
        })
    return rows


def _blob_files(store_root):
    blobs = Path(store_root) / "blobs"
    return [path for path in blobs.glob("*/*") if path.is_file()] if blobs.is_dir() else []


def _shared_bytes(cases_root, blob_inodes):
    """一份 `001_cases/` 的总字节与其中和仓库 blob 同 inode（硬链接）的字节。

    总量包含元数据及可能位于 `001_cases` 的 SUT 产物，所以比例衡量的是整个目录的共享程度，
    不只是媒体覆盖率，不会机械地等于 100%。
    """
    shared = total = 0
    for path in Path(cases_root).rglob("*"):
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        total += size
        if _inode(path) in blob_inodes:
            shared += size
    return shared, total


def inventory(store_root=DEFAULT_STORE_ROOT, output_dir=OUTPUT_DIR):
    """盘点仓库与各批 `001_cases/` 的复用情况，返回可直接 JSON 化的 dict。只读，不删任何东西。"""
    store_root = Path(store_root)
    output_dir = Path(output_dir)
    rows = _entry_rows(store_root)
    protocols = {}
    for row in rows:
        protocols[row["protocol"]] = protocols.get(row["protocol"], 0) + 1
    blobs = _blob_files(store_root)
    blob_inodes = {_inode(path) for path in blobs}
    cases_roots = []
    for cases_root in sorted(output_dir.glob("**/001_cases")):
        shared, total = _shared_bytes(cases_root, blob_inodes)
        cases_roots.append({
            "path": str(cases_root.relative_to(output_dir.parent)),
            "bytes": total,
            "shared_bytes": shared,
            "shared_ratio": round(shared / total, 4) if total else None,
        })
    return {
        "store": str(store_root),
        "entries": len(rows),
        "protocols": protocols,
        "logical_bytes": sum(row["bytes"] for row in rows),
        "blob_bytes": sum(path.stat().st_size for path in blobs),
        "cases_roots": cases_roots,
    }


def _print_inventory(payload):
    print("仓库：{}".format(payload["store"]))
    print("  条目 {}（{}）；blob {} 字节，条目逻辑总量 {} 字节".format(
        payload["entries"], payload["protocols"] or "—",
        payload["blob_bytes"], payload["logical_bytes"]))
    print()
    print("| 001_cases | 占用 | 与仓库共享 | 比例 |")
    print("| --- | --- | --- | --- |")
    for row in sorted(payload["cases_roots"], key=lambda item: -item["bytes"]):
        ratio = "—" if row["shared_ratio"] is None else "{:.0%}".format(row["shared_ratio"])
        print("| `{}` | {:.0f} MB | {:.0f} MB | {} |".format(
            row["path"], row["bytes"] / 1e6, row["shared_bytes"] / 1e6, ratio))


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="python3 -m agibot.workflows._shared.case_store",
                                     description="case 仓库工具")
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="盘点仓库占用与各批 001_cases 的硬链接共享（只读）")
    report.add_argument("--store", default=str(DEFAULT_STORE_ROOT),
                        help="仓库根，默认 output/_case_store")
    report.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    payload = inventory(args.store)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_inventory(payload)
    return 0


__all__ = [
    "DEFAULT_STORE_ROOT",
    "MANIFEST_NAME",
    "MEDIA_SUFFIXES",
    "CaseStoreError",
    "ensure",
    "entries",
    "fingerprint",
    "inventory",
    "material_of",
    "media_identity",
    "rooted",
    "store_enabled",
    "store_root_of",
    "verify_entry",
]


if __name__ == "__main__":
    raise SystemExit(main())
