"""代码版本：manifest 里那句「这批数据是哪一版代码跑出来的」（[12] §4 的 `code_version`）。

单独一个模块而不是塞进 `io_utils`：这是全仓库唯一一处要去看 git 工作区状态的代码，而且它
**允许失败**（不是 git 仓库、机器上没有 git、git 卡住）。失败时返回 `None` 让调用方写 `null`，
绝不编一个版本号出来——一个假的 `code_version` 比没有更糟，它会让人以为那批数据可复现。

`+dirty` 不是装饰：本仓库的实现长期躺在未提交/未跟踪的文件里（`git status` 一眼可见），
只写 `git:<sha>` 等于宣称「这批数据能用这个 commit 重建」，而事实是重建不出来。

**但 `+dirty` 的分辨率不够**（任务 #88）：HEAD 停在 09-02 之后 6 天的活全没提交，于是
`bulk50`／M2／护栏包／m3slice 四批产物的 `code_version` **一字不差**都是 `git:b6d1f76+dirty`，
而 #79–#85 六处修复全落在那个窗口里。同一趟跑批还可能**跨代码改动**：进程用的是 import 那一刻
载入的字节，磁盘上的新代码要等下次启动才生效——m3slice 里 5 场就这么在「修完之后」产出了
修复前的字段。所以这里补一个 `loaded_code_hash()`：对**进程实际载入的**本仓库 `.py` 算聚合
sha256，写进 manifest 的 `hashes.code`。

**它证的是同一性，不是等价性**：改一行注释、动一个测试同样会让它变。所以它能回答「这两批
产物是不是同一份代码跑出来的」，**不能**回答「这两批结论可不可比」。反过来同一性也是它唯一
能给的东西——一个跨了 10 天的 2000 场跑批，出了问题时要能划出「哪些场次受影响」的边界。
"""

import hashlib
import importlib
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from agibot.core.paths import ROOT_DIR

# git 只是取个版本号，不该拖住跑批。超时就当读不到（返回 None）
GIT_TIMEOUT_SECONDS = 5

#: 聚合哈希的算法标签，进哈希的原文第一行。算法改了（换排序、换分隔符、把测试排除掉）就该改这个
#: 数字——否则两个用不同算法算出来的串放在一起比，「不相等」会被读成「代码不一样」。
CODE_IDENTITY_ALGORITHM = "code-identity/1"


def _git(root, *args):
    """跑一条 git 命令，返回 stdout；任何不顺（没装 git、不是仓库、超时、非零退出）都返回 None。"""
    try:
        done = subprocess.run(
            ["git", "-C", str(root)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", "replace")


@lru_cache(maxsize=None)
def code_version(root=None):
    """`"git:<短 sha>"` / `"git:<短 sha>+dirty"` / `None`（读不出来）。

    **`dirty` 把未跟踪文件也算进去**：本项目有整批源文件（`task/verify_*`、`pipeline/…/verify*.py`
    等）至今没进版本库，只算「已跟踪文件被改过」会把这种情况报成干净。`output/` 与
    `assets/` 已在 `.gitignore` 里，跑一次批不会因此变 dirty。

    结果按仓库根缓存：2000 场会话不该跑 4000 次 git（值在一次跑批里也不该变）。要在同一个
    进程里重新取（测试用），调 `code_version.cache_clear()`。
    """
    root = Path(root) if root else ROOT_DIR
    revision = (_git(root, "rev-parse", "--short", "HEAD") or "").strip()
    if not revision:
        return None
    status = _git(root, "status", "--porcelain")
    if status is None:
        # HEAD 读到了、工作区状态读不到：不能说它干净，也不能说它脏
        return "git:{}+unknown".format(revision)
    return "git:{}{}".format(revision, "+dirty" if status.strip() else "")


#: 读不出来的文件在清单里记这个，**不是从清单里删掉**：删掉的话它对聚合哈希毫无贡献，
#: 于是「这个文件读不到」与「这个文件不存在」算出同一个串（I3：判不了不能写成没问题）。
UNREADABLE_CODE_FILE = "unreadable"


def _cache_key(root):
    """把 `None` 与显式的仓库根归一成同一个键。

    两个入口此前一个用键 `()`（无参调用）、一个用键 `(None,)`（`loaded_code_hash` 内部
    `loaded_code_files(None)`），两次首次调用之间只要有模块被惰性 import，两份快照就不一致——
    `loaded_code_hash()` 会基于新集合算，而直接调 `loaded_code_files()` 仍拿旧快照，
    `TestCodeIdentityHash` 因此偶发红（01_baseline F26）。归一是纯 bug 修复，不改口径。
    """
    return str(Path(ROOT_DIR if root is None else root).resolve())


@lru_cache(maxsize=None)
def _loaded_code_files(root_key):
    """进程此刻已载入的本仓库 `.py`：`((仓库相对路径, "sha256:<hex>" | "unreadable"), ...)`，按路径排序。

    **口径是「已载入」而不是「盘上有」**（任务 #88）。两者的差别正是这一项要解决的问题：
    跑批进程执行的是 import 那一刻载入的字节，跑批中途改磁盘不影响它。拿「盘上所有 `.py`」
    算哈希会写进「磁盘的新代码」，而产出这批数据的是旧代码——那是把推断写成观测（I3），
    比不记还糟。所以走 `sys.modules`。

    **快照时间就是第一次调用的时间，之后整个进程复用**（`lru_cache`）。所以调用方要在**跑批开头**
    主动叫一次把时间钉住，别等到第一份 manifest 落盘时才隐式触发。已知局限：启动后才被 import
    的模块（惰性 import）不在这个集合里；`file_count` 落在产物里就是为了让集合大小可见。

    读得到 `__file__`、后缀是 `.py`、且在仓库根以内才算。`.pyc`、标准库、site-packages 都不算——
    第三方版本属于环境记录，与「本仓库这一版实现」是两件事。
    """
    root = Path(root_key)
    seen = {}
    # 取一份快照再遍历：跑批时别的线程 import 一个模块就会让 `sys.modules` 变，
    # 直接迭代它会撞 "dictionary changed size during iteration"
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not path or not str(path).endswith(".py"):
            continue
        try:
            resolved = Path(path).resolve()
            relative = resolved.relative_to(root)
        except (OSError, ValueError):
            # `ValueError`：不在仓库根以内（标准库、site-packages）。`OSError`：路径解析不了
            continue
        seen[relative.as_posix()] = resolved
    return tuple((name, _content_sha256(path)) for name, path in sorted(seen.items()))


def loaded_code_files(root=None):
    return _loaded_code_files(_cache_key(root))


# 缓存控制挂在公开名上（`lru_cache` 的那几个属性不能直接转发给包装函数）：
# `provenance.pin_code_snapshot` 与测试要清缓存、测试要绕过缓存取任意根的快照。
loaded_code_files.cache_clear = _loaded_code_files.cache_clear
loaded_code_files.cache_info = _loaded_code_files.cache_info
loaded_code_files.__wrapped__ = lambda root=None: _loaded_code_files.__wrapped__(_cache_key(root))


def loaded_code_hash(root=None):
    """`loaded_code_files()` 的聚合哈希：`"sha256:<hex>"`，一个文件都没有时 `None`。

    进哈希的原文是 `算法标签\\n` + 每行 `路径\\t哈希`，路径排过序 ⇒ **同一份代码在同一台机器上
    算两次相同**，而文件集合的变化（多 import 一个模块、少一个）也会让它变——集合本身是被证的
    东西的一部分。

    **集合随入口而变**（任务 #89）：同一次跑批，`python3 -c` 直调、`bench_cli.py` CLI、
    `agibot.checks` 三条入口载入的本仓库模块数分别是 3 / 280 / 更多，于是同一份源码算出三个
    不同的哈希。跨入口补算产物时这会让「代码没变」被读成「代码变了」。要比较**跨入口**的
    代码身份，用 `scoped_code_hash(paths)`；本函数保留原义（整个进程的载入集合），供
    「这一趟进程到底执行了哪些字节」这类审计问题使用。

    返回 `None` 而不是空串的哈希：`sys.modules` 里一个本仓库文件都没有，说明这个调用方压根不是
    从本仓库跑起来的，那时编一个值出来毫无意义。
    """
    return _hash_of(loaded_code_files(root))   # 与直接调用共用同一个缓存键


def _relative_dir(path, root):
    """目录 → 仓库相对的 posix 前缀（`agibot/workflows/full_duplex_bench`）。不在仓库内返回 `None`。"""
    try:
        relative = Path(path).resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return None
    return relative.as_posix().rstrip("/")


def scoped_code_files(paths, root=None):
    """**只在给定目录内**取已载入的 `.py`：`((仓库相对路径, "sha256:<hex>"), ...)`，按路径排序。

    `loaded_code_files()` 的集合包含整个进程载入的东西，而一个 workflow 真正负责的只是它自己
    加上 `compose` 闭包 —— CLI 顺带载入的 parser / checks / 别的 workflow 与它算出的数无关。
    按目录取子集，得到的是**入口无关**的代码身份：同一份源码，不论从哪条入口起来，
    只要 scope 里的文件没变，哈希就一样。
    """
    root = Path(root or ROOT_DIR)
    prefixes = tuple(prefix for prefix in (_relative_dir(path, root) for path in paths) if prefix)
    if not prefixes:
        return ()
    return tuple((name, digest) for name, digest in loaded_code_files(root)
                 if any(name == prefix or name.startswith(prefix + "/") for prefix in prefixes))


def scoped_code_hash(paths, root=None):
    """`scoped_code_files(paths)` 的聚合哈希（算法同 `loaded_code_hash`，故两者可互相解释）。"""
    return _hash_of(scoped_code_files(paths, root=root))


def pin_code_snapshot(paths, root=None):
    """把代码身份的快照范围钉到 `paths`，并**强制载入**其中每个模块，返回 scoped 哈希。

    两件事各自解决一个不确定性：

    1. **载入集合不全**。`loaded_code_hash` 的口径是「已载入」，而 workflow 的能力是惰性
       import 的（`run.py` 里 `from ... import X` 写在函数体内），钉快照时它们可能还没进来。
       这里主动 import 一遍，让 scope 内的集合完整。
    2. **载入集合过多**。CLI 入口会额外载入 parser / checks / 其它 workflow。按 `paths`
       过滤把它们排除在外，于是同一份源码从任何入口算出的值相同。

    快照之前**先清缓存**：`_loaded_code_files` 是 `lru_cache` 的，若本进程早先有别的调用方
    触发过快照，不清就会沿用那个更早、更小的集合。

    scope 里某个模块 import 失败会直接抛 `RuntimeError` 并列出全部失败项——**不吞**：
    吞掉的话那个文件对哈希毫无贡献，「导不进来」与「不存在」算出同一个串（I3）。
    """
    root = Path(root or ROOT_DIR)
    failures = []
    for path in _python_files(paths, root):
        module = _module_name(path, root)
        if module is None:
            continue
        try:
            importlib.import_module(module)
        except Exception as error:  # noqa: BLE001 —— 收集全部失败项后一次报出来
            failures.append(f"{module}（{type(error).__name__}: {error}）")
    if failures:
        raise RuntimeError("pin_code_snapshot 无法载入：" + "；".join(failures))
    loaded_code_files.cache_clear()
    return scoped_code_hash(paths, root=root)


def _python_files(paths, root):
    for path in paths:
        path = Path(path)
        if path.is_file() and path.suffix == ".py":
            yield path
            continue
        if not path.is_dir():
            continue
        for candidate in sorted(path.rglob("*.py")):
            if "__pycache__" in candidate.parts:
                continue
            yield candidate


def _module_name(path, root):
    """`.py` 路径 → 可 import 的模块名。`__init__.py` 归到包名，仓库外的返回 `None`。"""
    relative = _relative_dir(path, root)
    if relative is None or not relative.endswith(".py"):
        return None
    module = relative[:-3].replace("/", ".")
    if module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    return module or None


def _hash_of(files):
    if not files:
        return None
    preimage = CODE_IDENTITY_ALGORITHM + "\n" + "".join("{}\t{}\n".format(name, digest) for name, digest in files)
    return "sha256:" + hashlib.sha256(preimage.encode("utf-8")).hexdigest()


# 测试要绕过缓存取任意根的快照（`sys.modules` 被替换成空字典后缓存里还是旧快照）
loaded_code_hash.__wrapped__ = lambda root=None: _hash_of(
    _loaded_code_files.__wrapped__(_cache_key(root)))


def _content_sha256(path):
    digest = hashlib.sha256()
    try:
        with open(str(path), "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return UNREADABLE_CODE_FILE
    return "sha256:" + digest.hexdigest()


__all__ = [
    "CODE_IDENTITY_ALGORITHM",
    "GIT_TIMEOUT_SECONDS",
    "UNREADABLE_CODE_FILE",
    "code_version",
    "loaded_code_files",
    "loaded_code_hash",
    "pin_code_snapshot",
    "scoped_code_files",
    "scoped_code_hash",
]
