"""批次时间轴目录发现与只读组装层。页面永远不直接读取底层产物。"""

import json
import re
from pathlib import Path
from urllib.parse import quote

from tools.batch_timeline import model

UNBATCHED = "__unbatched__"
RESERVED = {
    "archive", "_case_store", "_case_store_history", "_case_briefs", "_event_labels",
    "_review_proxy", "_batch_timeline_proxy",
}
ID = re.compile(r"^[^/\\\x00]+$")
MEDIA_NAMES = {"input_video": "input.mp4", "input_audio": "input.wav", "output_audio": "output.wav"}


class BundleError(ValueError):
    """选择不存在、越界或尚不支持。"""


def _read_json(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_run(path):
    return path.is_dir() and any((path / name).is_dir() for name in
                                 ("001_cases", "001_beats", "002_replies", "002_metrics", "_run"))


def _contained(path, root, *, file=False):
    root = Path(root).resolve()
    path = Path(path).resolve()
    if not path.is_relative_to(root) or (file and not path.is_file()):
        raise BundleError("路径不在 output 根内或不存在")
    return path


def _segment(value, label):
    value = str(value or "")
    if not ID.fullmatch(value) or value in (".", ".."):
        raise BundleError(f"非法{label}")
    return value


def _has_fdb_case(run):
    """`001_cases` 已摊、`002_metrics` 还没落（只收回复）时，靠 case 里的 `run.json` 认 FDB。

    场景线 case 摊的是 `case.json` / `media.json`，没有 `run.json`；只看 `001_cases`
    存在会把没跑裁判的场景 run 误判成全双工。
    """
    cases_root = run / "001_cases"
    if not cases_root.is_dir():
        return False
    for subset in sorted(cases_root.iterdir()):
        if not subset.is_dir() or subset.is_symlink():
            continue
        for case in sorted(subset.iterdir()):
            if case.is_dir() and not case.is_symlink() and (case / "run.json").is_file():
                return True
    return False


def _run_kind(run):
    """返回 adapter id、支持状态和识别证据。目录形状优先，名称仅作弱证据。

    感知线与全双工都会摊出 001_cases/002_metrics，且感知线的 002_metrics 按 SUT 名字
    分一层目录、与 001_cases 的子集名对不上；只靠这两个目录会把感知 run 当成 FDB。因此
    专用目录（002_replies / 001_beats / 000_gt）必须先判。
    """
    evidence = []
    if (run / "002_replies").is_dir():
        evidence.append("002_replies")
        return "scene_response_bench", False, evidence
    for marker in ("000_gt", "001_beats"):
        if (run / marker).is_dir():
            evidence.append(marker)
            return "perception_bench", True, evidence
    if (run / "001_cases").is_dir() and (run / "002_metrics").is_dir():
        evidence.extend(["001_cases", "002_metrics"])
        return "full_duplex_bench", True, evidence
    meta = _read_json(run / "_run" / "report.json").get("meta") or {}
    keys = set(meta) if isinstance(meta, dict) else set()
    if keys & {"replies", "judge", "rubrics"}:
        evidence.append("report_meta:scene")
        return "scene_response_bench", False, evidence
    if keys & {"gt", "boxes", "tools_kind"}:
        evidence.append("report_meta:perception")
        return "perception_bench", False, evidence
    if _has_fdb_case(run):
        evidence.append("001_cases:run.json")
        return "full_duplex_bench", True, evidence
    text = json.dumps(meta, ensure_ascii=False).lower()
    if "full_duplex" in text or "eval_fdb" in run.name:
        evidence.append("report_or_name:fdb")
        return "full_duplex_bench", (run / "001_cases").is_dir(), evidence
    return "unknown", False, evidence


def discover(output_root):
    """发现正式 batch 与 output 根下的旧 run；保留 unsupported run 供页面解释。"""
    root = _contained(output_root, output_root)
    batches = {}
    unbatched = []
    for child in sorted(root.iterdir()):
        if child.name in RESERVED or child.name.startswith(".") or not child.is_dir() or child.is_symlink():
            continue
        if _is_run(child):
            unbatched.append(child)
            continue
        runs = [item for item in sorted(child.iterdir())
                if item.is_dir() and not item.is_symlink() and _is_run(item)]
        if runs:
            batches[child.name] = runs
    if unbatched:
        batches[UNBATCHED] = unbatched
    return batches


#: 支持的 adapter → 对应版本号。两条都查 `001_cases`，用这张表换版本号，不用改调用点。
ADAPTER_VERSIONS = {"full_duplex_bench": model.ADAPTER_VERSION,
                    "perception_bench": model.PERCEPTION_ADAPTER_VERSION}


def catalog(output_root):
    batches = []
    for batch_id, runs in discover(output_root).items():
        rows = []
        for run in runs:
            adapter, supported, evidence = _run_kind(run)
            cases = _case_rows(run, adapter) if supported else []
            rows.append({
                "id": run.name, "label": run.name,
                "adapter": {"id": adapter,
                            "version": ADAPTER_VERSIONS.get(adapter) if supported else None,
                            "supported": supported},
                "evidence": evidence,
                "case_count": len(cases),
                "subset_count": len({row["subset_id"] for row in cases}),
            })
        batches.append({"id": batch_id,
                        "label": "未归批次 / legacy" if batch_id == UNBATCHED else batch_id,
                        "runs": rows})
    return {"schema_version": model.SCHEMA_VERSION, "batches": batches}


def resolve_run(output_root, batch_id, run_id):
    batch_id = _segment(batch_id, "批次")
    run_id = _segment(run_id, "run")
    root = Path(output_root).resolve()
    path = root / run_id if batch_id == UNBATCHED else root / batch_id / run_id
    if path.is_symlink() or (batch_id != UNBATCHED and path.parent.is_symlink()):
        raise BundleError("run 不允许通过符号链接选择")
    path = _contained(path, root)
    if not _is_run(path):
        raise BundleError("run 不存在")
    return path


def _perception_sut(run):
    """感知 run 的 SUT 子目录名——`001_beats/<sut>/` 与 `002_metrics/<sut>/` 按它分层。

    现有数据每个 run 只有一家 SUT；多家并存时取排序后第一个（防御性处理，不是本期
    要支持的场景：要同场对比多家还是得分开成不同 run 目录）。
    """
    for root_name in ("001_beats", "002_metrics"):
        root = run / root_name
        if root.is_dir():
            suts = sorted(item.name for item in root.iterdir() if item.is_dir() and not item.is_symlink())
            if suts:
                return suts[0]
    return None


def _case_rows(run, adapter="full_duplex_bench"):
    rows = []
    cases_root = run / "001_cases"
    if not cases_root.is_dir():
        return rows
    sut = _perception_sut(run) if adapter == "perception_bench" else None
    for subset in sorted(cases_root.iterdir()):
        if not subset.is_dir() or subset.is_symlink():
            continue
        for case in sorted(subset.iterdir()):
            if not case.is_dir() or case.is_symlink():
                continue
            if adapter == "perception_bench":
                metrics = run / "002_metrics" / sut / f"{case.name}.json" if sut else None
                gt = run / "000_gt" / f"{case.name}.json"
                rows.append({
                    "subset_id": subset.name, "case_id": case.name,
                    "search_text": f"{subset.name} {case.name}",
                    "input_video": (case / "input.mp4").is_file(),
                    "input_audio": (case / "input.wav").is_file(),
                    "output_audio": False,
                    "annotation": gt.is_file(),
                    "metrics": bool(metrics and metrics.is_file()),
                    "status": "measured" if metrics and metrics.is_file() else "missing_metrics",
                })
            else:
                metrics = run / "002_metrics" / subset.name / f"{case.name}.json"
                rows.append({
                    "subset_id": subset.name, "case_id": case.name,
                    "search_text": f"{subset.name} {case.name}",
                    "input_video": (case / "input.mp4").is_file(),
                    "input_audio": (case / "input.wav").is_file(),
                    "output_audio": (case / "output.wav").is_file(),
                    "annotation": (case / "annotation.json").is_file(),
                    "metrics": metrics.is_file(),
                    "status": (_read_json(metrics).get("status") if metrics.is_file() else "missing_metrics"),
                })
    return rows


def list_cases(output_root, batch_id, run_id):
    run = resolve_run(output_root, batch_id, run_id)
    adapter, supported, evidence = _run_kind(run)
    rows = _case_rows(run, adapter) if supported else []
    subsets = []
    for subset in sorted({row["subset_id"] for row in rows}):
        subsets.append({"id": subset, "cases": [row for row in rows if row["subset_id"] == subset]})
    return {"schema_version": model.SCHEMA_VERSION,
            "run": {"id": run.name, "adapter": {"id": adapter, "supported": supported},
                    "evidence": evidence}, "subsets": subsets}


def resolve_case(output_root, batch_id, run_id, subset_id, case_id):
    run = resolve_run(output_root, batch_id, run_id)
    subset_id, case_id = _segment(subset_id, "subset"), _segment(case_id, "case")
    cases_root = (run / "001_cases").resolve()
    candidate = run / "001_cases" / subset_id / case_id
    if candidate.is_symlink() or candidate.parent.is_symlink():
        raise BundleError("case 不允许通过符号链接选择")
    case = _contained(candidate, cases_root)
    if not case.is_dir():
        raise BundleError("case 不存在")
    return run, case


def media_file(output_root, batch_id, run_id, subset_id, case_id, role):
    if role not in MEDIA_NAMES:
        raise BundleError("未知媒体角色")
    _run, case = resolve_case(output_root, batch_id, run_id, subset_id, case_id)
    return _contained(case / MEDIA_NAMES[role], output_root, file=True)


def _endpoint(prefix, selection, role):
    parts = [selection[key] for key in ("batch_id", "run_id", "subset_id", "case_id")]
    return "/{}/{}/{}".format(prefix, "/".join(quote(value, safe="") for value in parts), role)


def case_bundle(output_root, batch_id, run_id, subset_id, case_id, *, probe=None, proxy=True,
                state=None):
    run, case = resolve_case(output_root, batch_id, run_id, subset_id, case_id)
    adapter, supported, _evidence = _run_kind(run)
    if not supported or adapter not in ADAPTER_VERSIONS:
        raise BundleError(f"run 类型 {adapter} 尚未支持时间轴")
    selection = {"batch_id": batch_id, "run_id": run_id,
                 "subset_id": subset_id, "case_id": case_id}
    endpoints = {role: _endpoint("media", selection, role) for role in MEDIA_NAMES}
    endpoints["input_video_proxy"] = _endpoint("proxy", selection, "input_video") if proxy else None
    media_meta = {}
    if probe:
        for role, name in MEDIA_NAMES.items():
            path = case / name
            if path.is_file():
                media_meta[role] = probe(path)
    if adapter == "full_duplex_bench":
        metrics = run / "002_metrics" / subset_id / f"{case_id}.json"
        payload = model.build_fdb_case(case, metrics, selection, Path(output_root).resolve(),
                                       endpoints, media_meta)
    else:
        sut = _perception_sut(run)
        if not sut:
            raise BundleError("感知 run 没有找到 SUT 子目录")
        gt_path = run / "000_gt" / f"{case_id}.json"
        beats_dir = run / "001_beats" / sut / case_id
        metrics = run / "002_metrics" / sut / f"{case_id}.json"
        description_path = run / "002_metrics" / sut / f"{case_id}.description.json"
        payload = model.build_perception_case(case, gt_path, beats_dir, metrics, description_path,
                                              selection, Path(output_root).resolve(),
                                              endpoints, media_meta)
    video = case / MEDIA_NAMES["input_video"]
    if proxy and video.is_file():
        codec = (media_meta.get("input_video") or {}).get("codec")
        if codec and codec != "h264":
            # 代理只在浏览器真的解不了源编码时才按需转（见 /api/proxy?warm=1），
            # 不在这里无脑起转码——绝大多数机器能硬解 HEVC，白转是白烧 CPU。
            payload["media"]["input_video"]["proxy_state"] = state(video) if state else "idle"
        else:
            payload["media"]["input_video"]["proxy_state"] = "not_needed"
    payload["provenance"]["run_evidence"] = _run_kind(run)[2]
    return payload
