"""`case_store`：跨批次复用转换产物的三条硬规则。

守的都是「写错了不会报错」的类型：

1. **媒体硬链接、元数据复制**——媒体只存一份（这是省下 95% 体积的来源），而 `case.json` /
   `sequence.json` 里是各自 run 的绝对路径、`annotation.json` 还会被就地回填，硬链接它们
   等于让一个 run 的写入污染所有批次；
2. **协议号变了就换一份数据**——不同协议各自一套，互不复用（"有多套协议就转出几套"）；
3. **指纹含媒体的内容身份**——换了源片但路径没变时，不能把旧片段的产物当新的。

不依赖 ffmpeg：转换函数用假的 `produce` 写三个文件（一个媒体 + 两个内嵌绝对路径的 JSON）。
"""

import json
import os
from pathlib import Path

import pytest

from agibot.workflows._shared import case_store
from agibot.workflows._shared.case_store import CaseStoreError
from test.conftest import requires_cases


def _produce(case_dir):
    """假转换：一个"媒体" + 两个内嵌绝对路径的 JSON，形状与 `fdb_case_pack` 一致。"""
    case_dir = Path(case_dir)
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "input.wav").write_bytes(b"RIFF" + b"\x00" * 64)
    (case_dir / "case.json").write_text(json.dumps({
        "case_dir": str(case_dir),
        "audio": str(case_dir / "input.wav"),
        "video": str(case_dir / "input.mp4"),
    }, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (case_dir / "sequence.json").write_text(json.dumps({
        "clips": [{"order": 1, "video": str(case_dir / "clips" / "01.mp4")}],
    }, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (case_dir / "clips").mkdir(exist_ok=True)
    (case_dir / "clips" / "01.mp4").write_bytes(b"MP4" + b"\x01" * 32)


def _material(tmp_path, name="a.mp4", stamp=None):
    source = tmp_path / name
    source.write_bytes(b"SRC" + b"\x02" * 16)
    if stamp is not None:
        os.utime(source, (stamp, stamp))
    return {"case_id": "c1", "subset": "demo", "video": str(source)}


def _ensure(tmp_path, run, spec, *, protocol="pack-v1", store_root=None):
    """`spec` 是扁平 spec（与 `fdb_case_pack.run_case` 同形）；指纹材料在这里折。"""
    case_dir = Path(run) / "001_cases" / "demo" / "c1"
    return case_store.ensure(case_store.material_of(spec), case_dir, _produce,
                             protocol=protocol, subset="demo", case_id="c1",
                             store_root=store_root if store_root is not None
                             else tmp_path / "store")


def test_media_is_shared_by_hardlink_but_metadata_is_copied(tmp_path):
    material = _material(tmp_path)
    first = _ensure(tmp_path, tmp_path / "run1", material)
    second = _ensure(tmp_path, tmp_path / "run2", material)

    assert first["reused"] is False and second["reused"] is True
    a = tmp_path / "run1" / "001_cases" / "demo" / "c1"
    b = tmp_path / "run2" / "001_cases" / "demo" / "c1"

    # 媒体：同一个 inode（磁盘只占一份）
    assert (a / "input.wav").stat().st_ino == (b / "input.wav").stat().st_ino
    assert (a / "clips" / "01.mp4").stat().st_ino == (b / "clips" / "01.mp4").stat().st_ino
    # 元数据：不同 inode（各自可写）
    assert (a / "case.json").stat().st_ino != (b / "case.json").stat().st_ino
    assert (a / "sequence.json").stat().st_ino != (b / "sequence.json").stat().st_ino


def test_metadata_paths_are_rebased_to_the_run_directory(tmp_path):
    """`case.json` / `sequence.json` 里的绝对路径必须是**这个 run 的** case 目录。

    不改写的话，多片段 session（`sequence.json` 的 `clips[].video`）会去读一个已经被删掉
    的暂存路径——那是跑起来才发现的坏，报告上完全看不出来。
    """
    material = _material(tmp_path)
    _ensure(tmp_path, tmp_path / "run1", material)
    _ensure(tmp_path, tmp_path / "run2", material)

    case_dir = tmp_path / "run2" / "001_cases" / "demo" / "c1"
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    sequence = json.loads((case_dir / "sequence.json").read_text(encoding="utf-8"))
    assert case["case_dir"] == str(case_dir)
    assert case["audio"] == str(case_dir / "input.wav")
    assert sequence["clips"][0]["video"] == str(case_dir / "clips" / "01.mp4")
    assert str(tmp_path / "store") not in (case_dir / "sequence.json").read_text(encoding="utf-8")


def test_a_different_protocol_gets_its_own_copy(tmp_path):
    """协议号是复用键的一部分：不同协议各自一套数据，互不串用。"""
    material = _material(tmp_path)
    _ensure(tmp_path, tmp_path / "run1", material, protocol="pack-v1")
    second = _ensure(tmp_path, tmp_path / "run2", material, protocol="pack-v2")

    assert second["reused"] is False
    assert (tmp_path / "store" / "pack-v1").is_dir()
    assert (tmp_path / "store" / "pack-v2").is_dir()
    assert len(case_store.entries(tmp_path / "store")) == 2


def test_the_source_media_identity_is_part_of_the_fingerprint(tmp_path):
    """换了源片、路径没变 → 必须是另一份产物（否则会拿到旧片段的字节）。"""
    material = _material(tmp_path, stamp=1000)
    first = _ensure(tmp_path, tmp_path / "run1", material)
    changed = _material(tmp_path, stamp=2000)
    second = _ensure(tmp_path, tmp_path / "run2", changed)
    assert first["entry"] != second["entry"]
    assert second["reused"] is False


def test_missing_media_is_not_mistaken_for_unchanged(tmp_path):
    """素材不存在时指纹里记 `None`，不抛错——"文件不在了"由转换函数自己报。"""
    material = {"case_id": "c1", "subset": "demo", "video": str(tmp_path / "nope.mp4")}
    identity = case_store.media_identity(material["video"])
    assert identity["size"] is None and identity["mtime_ns"] is None
    assert case_store.fingerprint(case_store.material_of(material))


def test_blobs_are_read_only_so_a_run_cannot_write_through_the_link(tmp_path):
    """硬链接的写入是穿透的：blob 必须只读，否则一个 run 的 `ffmpeg -y` 会改掉所有批次。"""
    material = _material(tmp_path)
    _ensure(tmp_path, tmp_path / "run1", material)
    case_dir = tmp_path / "run1" / "001_cases" / "demo" / "c1"
    with pytest.raises(OSError):
        (case_dir / "input.wav").write_bytes(b"tampered")


def test_metadata_copies_stay_writable(tmp_path):
    """`annotation.json` 要被 `ensure_official_fields` 就地回填，副本不能继承 blob 的 0444。"""
    material = _material(tmp_path)
    _ensure(tmp_path, tmp_path / "run1", material)
    case_dir = tmp_path / "run1" / "001_cases" / "demo" / "c1"
    (case_dir / "case.json").write_text("{}", encoding="utf-8")   # 不该抛
    assert (case_dir / "case.json").read_text(encoding="utf-8") == "{}"
    # 媒体仍然是只读的
    assert not ((case_dir / "input.wav").stat().st_mode & 0o222)


def test_a_broken_entry_is_rebuilt_instead_of_served(tmp_path):
    """条目里的 blob 被删掉时不能把缺文件的目录交出去：重摊一份。"""
    material = _material(tmp_path)
    first = _ensure(tmp_path, tmp_path / "run1", material)
    entry = Path(first["entry"])
    manifest = json.loads((entry / "store.json").read_text(encoding="utf-8"))
    digest = manifest["files"][0]["sha256"]
    (tmp_path / "store" / "blobs" / digest[:2] / digest).unlink()

    second = _ensure(tmp_path, tmp_path / "run2", material)
    assert second["reused"] is False
    assert (tmp_path / "run2" / "001_cases" / "demo" / "c1" / "input.wav").is_file()


def test_full_verification_checks_every_blob(tmp_path):
    material = _material(tmp_path)
    result = _ensure(tmp_path, tmp_path / "run1", material)
    entry = Path(result["entry"])
    assert case_store.verify_entry(entry) is None
    assert case_store.verify_entry(entry, full=True) is None

    manifest = json.loads((entry / "store.json").read_text(encoding="utf-8"))
    digest = manifest["files"][0]["sha256"]
    blob = tmp_path / "store" / "blobs" / digest[:2] / digest
    os.chmod(blob, 0o644)
    blob.write_bytes(b"rotten")
    # 大小不变时快速核对看不出来，逐字节核对能
    assert case_store.verify_entry(entry, full=True) is not None


def test_turning_the_store_off_produces_directly_into_the_case_dir(tmp_path):
    material = _material(tmp_path)
    result = _ensure(tmp_path, tmp_path / "run1", material, store_root="")
    assert result == {"entry": None, "reused": False, "store": False}
    assert (tmp_path / "run1" / "001_cases" / "demo" / "c1" / "input.wav").is_file()
    assert not (tmp_path / "store").exists()


def test_store_root_can_be_switched_by_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_LOOP_CASE_STORE_ROOT", raising=False)
    monkeypatch.delenv("AGENT_LOOP_CASE_STORE", raising=False)
    assert case_store.store_root_of() == case_store.DEFAULT_STORE_ROOT

    monkeypatch.setenv("AGENT_LOOP_CASE_STORE", "off")
    assert case_store.store_root_of() == ""

    monkeypatch.setenv("AGENT_LOOP_CASE_STORE_ROOT", str(tmp_path / "iso"))
    assert case_store.store_root_of() == str(tmp_path / "iso")


def test_protocol_may_not_escape_the_store_root(tmp_path):
    with pytest.raises(CaseStoreError):
        _ensure(tmp_path, tmp_path / "run1", _material(tmp_path), protocol="../escape")


# ---- 与三条 workflow 的接线 ---------------------------------------------------

def _fdb_case_spec(root):
    """造一个最小的自采视频 case 集（一个 case：input.wav + annotation.json）。"""
    from agibot.core.audio.wav import pcm_to_wav

    spec = root / "cases"
    spec.mkdir(parents=True)
    media = root / "media" / "clip.wav"
    media.parent.mkdir(parents=True)
    media.write_bytes(pcm_to_wav(b"\x00\x40" * 32000, 16000, 1, 16))
    (spec / "c1.json").write_text(json.dumps({
        "case_id": "c1", "eval_line": "fdb", "subtask": "c1", "subset": "timing",
        "schema_version": "2", "media": {"audio": str(media)},
        "annotation": {"windows": [{"start": 0.5, "end": 1.0, "kind": "user_request"}]},
    }), encoding="utf-8")
    return spec


def test_import_cases_reuses_the_second_batch_and_keeps_its_own_paths(tmp_path, monkeypatch):
    """同一份 case 摊两次：第二次命中仓库（媒体硬链接），但 `case.json` 是自己的路径。"""
    from agibot.workflows.full_duplex_bench import run as fdb_run

    monkeypatch.setenv("AGENT_LOOP_CASE_STORE_ROOT", str(tmp_path / "store"))
    spec = _fdb_case_spec(tmp_path / "data")
    run1, run2 = tmp_path / "run1", tmp_path / "run2"

    first = fdb_run.import_cases(spec, run1)
    second = fdb_run.import_cases(spec, run2)

    assert len(first) == len(second) == 1
    left = Path(first[0]["case_dir"]) / "input.wav"
    right = Path(second[0]["case_dir"]) / "input.wav"
    assert left.stat().st_ino == right.stat().st_ino, "第二次摊平应命中仓库、链接同一份媒体"
    assert json.loads((Path(second[0]["case_dir"]) / "case.json").read_text())["case_dir"] \
        == second[0]["case_dir"]


@requires_cases
def test_scene_import_reuses_what_another_run_already_packed(tmp_path, monkeypatch):
    """场景回复跑第二家时命中仓库：媒体同一个 inode，`sequence.json` 的片子指向本次 run。

    **用 `preset_instruction` 而不是 `active_social`**：2026-11-24 起 `active_social`
    拆成 signal / refusal 两个单片段数据集，不再有 `sequence`（见
    `docs/implementations/proactive_service.md` §3）。这条断言要测的是
    「多片段 session 的片子也重指到本次 run」，只有还带 `sequence` 的子集能测。
    """
    import shutil
    import sys

    from agibot.core.case_set import load_case_set

    if not shutil.which("ffmpeg"):
        pytest.skip("需要 ffmpeg")

    monkeypatch.setenv("AGENT_LOOP_CASE_STORE_ROOT", str(tmp_path / "store"))
    import agibot.workflows.scene_response_bench.run  # noqa: F401  —— 先加载，再进 sys.modules
    scene_run = sys.modules["agibot.workflows.scene_response_bench.run"]

    cases = [case for case in load_case_set("data/cases/preset_instruction")
             if case["case_id"] == "preset_instruction_01"]
    first = scene_run.import_cases(cases, tmp_path / "run1" / "001_cases")
    second = scene_run.import_cases(cases, tmp_path / "run2" / "001_cases")

    assert first[0]["skipped"] is False and second[0]["skipped"] is False
    one = Path(first[0]["case_dir"])
    two = Path(second[0]["case_dir"])
    assert (one / "input.mp4").stat().st_ino == (two / "input.mp4").stat().st_ino
    sequence = json.loads((two / "sequence.json").read_text(encoding="utf-8"))
    assert sequence["clips"][0]["video"] == str(two / "clips" / ("01.mp4"))
    assert json.loads((two / "case.json").read_text(encoding="utf-8"))["case_dir"] == str(two)


def test_rematerializing_with_a_newer_protocol_drops_files_it_no_longer_produces(tmp_path):
    """换协议重摊时旧条目留下的 `clips/` 必须清掉——多片段 session 会照着它去读片子。"""
    material = _material(tmp_path)

    def produce_without_clips(case_dir):
        case_dir = Path(case_dir)
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "input.wav").write_bytes(b"RIFF" + b"\x00" * 64)
        (case_dir / "case.json").write_text(json.dumps({"case_dir": str(case_dir)}) + "\n",
                                           encoding="utf-8")

    run1 = tmp_path / "run1" / "001_cases" / "demo" / "c1"
    case_store.ensure(case_store.material_of(material), run1, _produce, protocol="pack-v1",
                      subset="demo", case_id="c1", store_root=tmp_path / "store")
    assert (run1 / "clips" / "01.mp4").is_file()

    case_store.ensure(case_store.material_of(material), run1, produce_without_clips,
                      protocol="pack-v2", subset="demo", case_id="c1",
                      store_root=tmp_path / "store")
    assert (run1 / "input.wav").is_file()
    assert not (run1 / "clips").exists()


def test_tampering_a_metadata_copy_does_not_touch_the_store(tmp_path):
    """run 目录里的元数据可写，但改写它不能污染仓库里的那一条。"""
    material = _material(tmp_path)
    first = _ensure(tmp_path, tmp_path / "run1", material)
    entry = Path(first["entry"])
    before = (entry / "store.json").read_text(encoding="utf-8")

    case_dir = tmp_path / "run1" / "001_cases" / "demo" / "c1"
    (case_dir / "case.json").write_text('{"tampered": true}\n', encoding="utf-8")
    case_store.ensure(case_store.material_of(material), tmp_path / "run1" / "001_cases" / "demo" / "c1",
                      _produce, protocol="pack-v1", subset="demo", case_id="c1",
                      store_root=tmp_path / "store")

    # 重新物化会从仓库恢复（不是沿用被改过的那份），仓库本身一字未动
    assert json.loads((case_dir / "case.json").read_text())["case_dir"] == str(case_dir)
    assert (entry / "store.json").read_text(encoding="utf-8") == before


# ---- 子集不同也能共享 ---------------------------------------------------------

def test_batches_over_different_subsets_share_the_cases_they_have_in_common(tmp_path):
    """两批跑不同子集：交集命中，各自新增的只摊新增的那些。"""
    material = _material(tmp_path)
    store = tmp_path / "store"
    run1 = tmp_path / "batch1" / "001_cases"
    run2 = tmp_path / "batch2" / "001_cases"

    def pack(subset, case_id, run):
        spec = dict(material, subset=subset, case_id=case_id)
        case_dir = Path(run) / subset / case_id
        return case_store.ensure(case_store.material_of(spec), case_dir, _produce,
                                 protocol="pack-v1", subset=subset, case_id=case_id,
                                 store_root=store)

    first = pack("pause_handling", "p1", run1)
    second = pack("user_interruption", "u1", run1)
    again = pack("pause_handling", "p1", run2)          # 与第一批的交集
    fresh = pack("overlap_handling", "o1", run2)        # 第二批独有

    assert (first["reused"], second["reused"], fresh["reused"]) == (False, False, False)
    assert again["reused"] is True
    assert again["entry"] == first["entry"]


def test_the_same_media_under_another_subset_gets_its_own_entry_but_shares_the_blob(tmp_path):
    """`subset` / `case_id` 是产物内容的一部分，所以各一份条目；但媒体按内容去重。"""
    material = _material(tmp_path)
    store = tmp_path / "store"
    one = case_store.ensure(case_store.material_of(dict(material, subset="a", case_id="c1")),
                            tmp_path / "r1" / "a" / "c1", _produce, protocol="pack-v1",
                            subset="a", case_id="c1", store_root=store)
    two = case_store.ensure(case_store.material_of(dict(material, subset="b", case_id="c1")),
                            tmp_path / "r2" / "b" / "c1", _produce, protocol="pack-v1",
                            subset="b", case_id="c1", store_root=store)

    assert one["entry"] != two["entry"]
    assert two["reused"] is False
    # 媒体二进制相同 → 同一个 blob，磁盘只占一份
    assert (tmp_path / "r1" / "a" / "c1" / "input.wav").stat().st_ino == \
           (tmp_path / "r2" / "b" / "c1" / "input.wav").stat().st_ino
    assert (tmp_path / "r1" / "a" / "c1" / "clips" / "01.mp4").stat().st_ino == \
           (tmp_path / "r2" / "b" / "c1" / "clips" / "01.mp4").stat().st_ino
    # 元数据两份内容不同（`case_dir` 指向各自的 run），所以 blob 数是 2 份媒体 + 4 份元数据
    blobs = [path for path in (store / "blobs").glob("*/*") if path.is_file()]
    assert len(blobs) == len({path.name for path in blobs}), "同一个内容块不应存两次"
    # 2 份媒体 + 4 份元数据（两个 run 的 case.json / sequence.json 各不同）
    assert len(blobs) == 6
