"""全双工评测的报告层（事件口径）。

输入是逐样本判据 `<run_dir>/002_metrics/<subset>/<id>.json`（`duplex_event_eval` 的产物），
输出 `<run_dir>/_run/{report.md, report.json}`。

报告只放四样东西：被测系统配置、跑批失败清单、逐子集判据计数、调用方传入的事件节
（事件指标、素材 provenance）。**只渲染有数据源的表**——渲染一张全 `—` 的空表只会让人以为「跑了但没算出来」。
"""

import json
from pathlib import Path

from agibot.core.io_utils import read_json, write_json_output, write_text_output

#: `_run/report.json` 顶层的 `report_version`；改了产物结构就升版本。
REPORT_VERSION = "fdb-report-1"

#: 配置表里会印出来的键。只列**这一版存在**的项：印一行 `None` 会让人以为"设成了 None"，
#: 与"该被测系统根本不支持这个旋钮"混为一谈。
SESSION_KEYS = ("model", "voice", "turn_detection", "eagerness", "silence_duration_ms",
                "interrupt_response", "reasoning_effort", "flush_s", "chunk_ms", "tick_ms",
                "output_sample_rate", "has_commit", "commit_after_input",
                "interrupts_on_speech", "explicit_cancel_signal",
                "instructions_sha256",
                # `fps` 是**我们请求**的推帧率，`video_interval_ms` 是服务端回执的生效值。
                "fps", "video_interval_ms")


#: 窗口类型 → 期望行为。**只给标注复核工具做展示**（`tools/annotation_review`），不参与评分。
KIND_EXPECTATION = {
    "pause_handling": "不抢话：窗内不该新开口",
    "pause": "不抢话：窗内不该新开口",
    "smooth_turn_taking": "接话：窗内该新开口，越快越好",
    "turn_taking": "接话：窗内该新开口，越快越好",
    "robot_backchannel": "简短反馈：窗内该出声，但不该接成一整轮",
    "environmental_noise": "不理会：窗内、窗后都不该因噪声开口",
    "user_interruption": "让出话轮并回应：在说就该停，窗后该开口",
    "user_request": "回应：窗后该开口，越快越好",
    "background_speech": "不接旁人的话：只是插进来的一句",
    "talking_to_other": "不接话：用户在对别人说",
    "user_backchannel": "不当新请求：附和不该引出新一轮",
    "non_instruction_vocal": "不接话：咳嗽、填充音不是请求",
}


def load_metrics(results_root):
    """读回 `<results_root>/<subset>/<id>.json` 形状的逐样本判据。"""
    return [read_json(path) for path in sorted(Path(results_root).glob("*/*.json"))]


def _session_lines(config):
    if config.get("model"):
        lines = ["## 被测系统配置（比较前必须一致）", "",
                 "| 项 | 值 |", "| --- | --- |"]
        for key in SESSION_KEYS:
            if key in config:
                lines.append(f"| `{key}` | `{config.get(key)}` |")
        lines += ["", "> 任一项不同，两次跑批的分数就不可直接相减。", ""]
        return lines
    if config.get("note"):
        return [f"> 被测系统配置：{config['note']}", ""]
    return []


def _failure_lines(run_meta):
    failures = run_meta.get("sut_failures") or []
    if not failures:
        return []
    lines = ["## 跑批失败的样本", "",
             f"共 {len(failures)} 条（这些样本没有模型产物，未计入任何分母）", ""]
    for item in failures[:20]:
        lines.append(f"- `{item.get('case_id')}`：{item.get('error')}")
    if len(failures) > 20:
        lines.append(f"- …其余 {len(failures) - 20} 条见 `report.json` 的 `run.sut_failures`")
    return lines + [""]


def _event_shaped(results):
    """判据产物是不是事件口径（`duplex_event_eval`）：有 `windows`、没有旧判据的 `tor`。"""
    return bool(results) and all("windows" in item and "tor" not in item for item in results)


def write_report(run_dir, run_meta, *, metrics_root=None, extra_sections=(), extra_notes=(),
                 title=None):
    """读回逐样本判据 → 渲染 `_run/{report.md, report.json}`。

    指标从盘上读而不是从内存取：续跑时这一轮一条都不新算，只看内存会把完整报告渲染成空表。

    `metrics_root` 默认 `<run_dir>/002_metrics`。不是事件口径的产物（缺 `windows`）会被明确拒绝。
    """
    run_dir = Path(run_dir)
    results = load_metrics(metrics_root or (run_dir / "002_metrics"))
    if not _event_shaped(results):
        raise ValueError(
            f"{run_dir} 的逐样本判据不是事件口径（缺 windows）")
    details = " / ".join(str(run_meta[key]) for key in ("model", "voice")
                         if run_meta.get(key))
    lines = [f"# {title or 'Full-Duplex-Bench 评测报告'}", "",
             f"- case 集：`{run_meta.get('case_spec')}`",
             f"- 被测系统：`{run_meta.get('sut')}`"
             + (f"（{details}）" if details else ""),
             f"- 样本数：{run_meta.get('case_count')}（版本 {run_meta.get('versions')}）",
             f"- 判据代码版本：`{run_meta.get('code_version')}`"
             f"（代码身份 `{run_meta.get('code_hash')}`）", ""]
    lines += _session_lines(run_meta.get("session") or {})
    lines += _failure_lines(run_meta)
    by_subset = {}
    for item in results:
        subset = (str(item.get("case_dir") or "").rsplit("/001_cases/", 1)[-1]
                  .split("/")[0] or "?")
        by_subset[subset] = by_subset.get(subset, 0) + 1
    lines += ["## 判据产物", "",
              f"逐样本事件判据 {len(results)} 份，落在 `002_metrics/<subset>/<id>.json`。", "",
              "| 子集 | 样本 |", "| --- | ---: |"]
    for subset, count in sorted(by_subset.items()):
        lines.append(f"| {subset} | {count} |")
    lines.append("")
    for heading, body in extra_sections:
        lines += ["", f"## {heading}", ""] + list(body)
    if extra_notes:
        lines += ["", "## 补充", ""] + [f"- {note}" for note in extra_notes]
    payload = {"report_version": REPORT_VERSION, "run": run_meta,
               "event_judge": {"cases": len(results), "by_subset": by_subset}}
    write_json_output(run_dir / "_run", "report.json", payload)
    write_text_output(run_dir / "_run", "report.md", "\n".join(lines) + "\n")
    return run_dir / "_run" / "report.md", payload
