"""`core/paths.resolve_spec_paths`：批次清单里的相对路径按工程根解析，不按 cwd。

清单要进版本库，里面写的是 `media/<subset>/x.mp4` 这种相对路径。按 cwd 解析的话，
从别的目录调 CLI 会把每条 case 都判成"素材不存在"——`fdb_case_pack` 用 `is_file()`
判素材，错判的结果是"没给剧本"而不是报错，最难查。
"""

import json
from pathlib import Path

from agibot.core.paths import ROOT_DIR, resolve_path, resolve_spec_paths
from test.conftest import requires_cases


def test_relative_path_is_rooted_at_project_root():
    assert resolve_path("media/video_pov/POV_01.mp4") == ROOT_DIR / "media/video_pov/POV_01.mp4"


def test_absolute_path_is_left_alone(tmp_path):
    absolute = tmp_path / "x.mp4"
    assert resolve_path(str(absolute)) == absolute


def test_none_stays_none():
    assert resolve_path(None) is None


def test_spec_paths_and_provenance_are_resolved():
    spec = {
        "case_id": "c1",
        "subset": "demo",
        "video": "media/demo/c1.mp4",
        "script": "data/fdb_cases/001_cases/c1/script.txt",
        "label_from": "data/fdb_cases/002_label/c1.json",
        "mute_spans": [[0.0, 1.0]],
        "source": {"origin": "real_footage", "run": "output/some_run",
                   "script": "output/mix_run/001_generate_scenario_script/c1.script.json"},
    }
    resolved = resolve_spec_paths(spec)

    assert resolved["video"] == str(ROOT_DIR / "media/demo/c1.mp4")
    assert resolved["script"] == str(ROOT_DIR / "data/fdb_cases/001_cases/c1/script.txt")
    assert resolved["label_from"] == str(ROOT_DIR / "data/fdb_cases/002_label/c1.json")
    # `source.script` 是 provenance 里唯一参与运行期推导的路径（混音 run 的目录由它推）
    assert resolved["source"]["script"] == str(
        ROOT_DIR / "output/mix_run/001_generate_scenario_script/c1.script.json")
    # 非路径字段原样保留，原 spec 不被就地改写
    assert resolved["mute_spans"] == [[0.0, 1.0]]
    assert resolved["source"]["origin"] == "real_footage"
    assert spec["video"] == "media/demo/c1.mp4"


def test_inline_annotation_object_is_not_treated_as_path():
    annotation = {"task": "pause_handling", "spans": []}
    resolved = resolve_spec_paths({"case_id": "c1", "subset": "demo",
                                   "audio": "media/demo/c1.wav", "annotation": annotation})
    assert resolved["annotation"] == annotation


@requires_cases
def test_committed_cases_only_use_portable_paths():
    """进版本库的 case 文件必须可移植：素材路径相对工程根，不能用 ~ 或绝对路径。"""
    import json as _json

    from agibot.core.case_set import CASE_ROOT

    files = sorted(CASE_ROOT.rglob("*.json"))
    assert files, "data/cases/ 下没有任何 case 文件"
    for path in files:
        case = _json.loads(path.read_text(encoding="utf-8"))
        for key, value in (case.get("media") or {}).items():
            if key not in ("video", "audio") or not isinstance(value, str):
                continue
            assert not value.startswith("/"), f"{path.name} media.{key}={value}"
            assert not value.startswith("~"), f"{path.name} media.{key}={value}"
