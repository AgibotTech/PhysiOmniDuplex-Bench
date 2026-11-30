"""物品感知的判据（skill: object_box_eval）：模型调工具报的框 vs 真值框，算 IoU。

**纯函数，零模型调用**：输入是一条 case 的真值与 `reports`（`turns.extract_reports` 的产物），
输出一份指标 dict。`ObjectBoxEvalTask` 是给 workflow 用的接口；`--re-evaluate` 与单元测试都只走这里。
`cue_start_s` 要探测视频、读会话时间轴，由 `object_perception_bench` 算好放进 spec。

## 取哪一次回报

模型可能调多次工具（尾部 cue 之前被画面自触发了一次、cue 之后又调了一次）。**评的是它对
cue 的回答**，所以只看 **cue 开始之后** 到达的回报；cue 之前的回报单列为 `premature_reports`，
不参与打分、也不当成错——那是「它没等问句就先猜」，与「答错位置」是两种要修的地方。

cue 之后若有多次回报，**取最后一次合规的**：模型改口时以最终说法为准（同 `perception_eval`
「一场一回合」的口径之外，这里一个 case 本来就只有一个问句，最终答案只有一个）。次数记在
`reports_after_cue`，读的人能看出它有没有反复。

## 指标

| 键 | 含义 | 分母 |
| --- | --- | --- |
| `iou` | 最终合规回报的框与真值的 IoU；没有合规回报是 `null` | — |
| `hit@0.3 / 0.5 / 0.75` | `iou >= 阈值` | **全部 case**（没答 / 答不合规算没命中） |
| `center_hit` | 预测框中心落在真值框内 | 同上 |
| `status` | `measured` / `no_report` / `invalid_report` / `no_cue_report` | — |
| `iou_if_pixels` | **诊断**：把模型的原始数值当像素读会得多少 IoU | — |

**没答与答错分开记，且都不是 0 分**：`status != measured` 时 `iou = null`，汇总里单列
「回报率」与「合规率」。把没调工具直接记成 IoU=0 会把「工具调用能力」与「定位能力」混成
一个数——前者是 instruction following，后者才是感知。命中率的分母仍取全部 case，是因为
「该答而没答」对用户来说就是没找到；两个口径都给出（`hit_*` 取全部，`hit_*_of_answered`
取已作答），读的人自己选，不替他选。

阈值 0.3 / 0.5 / 0.75 不是我定的及格线：数据集 README 明说「未增加模型评分阈值」。这里给
三档只是让读的人看到曲线形状；不选一个当「正确率」。

## 坐标是 0～1000 归一化，不是像素

工具与指令都写明「0～1000，与画面尺寸无关」（2026-11-27 起）。判据先把模型给的数按
`x * width / 1000`、`y * height / 1000` 换算成像素，再与像素真值算 IoU——**IoU 与尺度无关**，
所以这个约定只影响「我们怎么读」，不改变定位能力本身。

改这个约定的代价是丢掉了像素约定自带的一个检测器：像素约定下「越界」是常态（豆包 10/10 个框
超出 640），一眼就能看出「这家没按约定输出」；归一化之后同样的违约只是「左上角一个很小的框」，
完全合规、完全在界内。所以**每一次 measured 都额外记一份 `iou_if_pixels`**：把原始数值直接
当像素算出来的 IoU。它是纯算术、零模型调用。若它明显高于 `iou`，说明这家其实在按像素作答，
`report.py` 会在 run 级汇总里报警。

也要注意宽高比：640×400 归一化后 x、y 的尺度比是 1.6，画面里的正方形在归一化空间里是长条。
模型若默认给「方形框」，会系统性地偏。
"""

import json
import math
from pathlib import Path

from agibot.core.io_utils import dumps_json
from agibot.core.media.geometry import iou as _geometry_iou
from agibot.runtime.task import BaseTask, TaskResult

#: IoU 的命中曲线点。**故意不做成「及格线」**：数据集 README 明说未设评分阈值。
#: 改这个元组会让所有已落盘 `002_metrics` 与新报告对不上，必须 `--re-evaluate` 整批重算。
IOU_THRESHOLDS = (0.3, 0.5, 0.75)

#: 工具契约里的坐标上限（0～1000 归一化）。改它等于换一份输入契约：工具 schema、提示词、
#: 判据三处必须同时改，并且旧 run 目录不能续跑（`coord_contract` 在 `_RESUME_KEYS` 里）。
COORD_MAX = 1000.0

#: 坐标契约的名字，写进每条指标与 `run_summary`。判据与外层 `run.py` 用同一个常量，
#: 避免「报告说一套、判据做一套」。
COORD_CONTRACT = "norm_0_1000"


def norm_to_pixels(bbox, width, height):
    """0～1000 归一化框 → 像素框。`width` / `height` 是**真值所在那一帧**的尺寸。

    真值本身是像素（标注工具量的），模型答的是归一化值；两者只有在同一个尺度上才能算 IoU。
    **不夹取**：换算后仍可能落在画面外（模型可能给出 x2 = 1200），那照旧是定位错误、由 IoU 罚，
    越界量记 `out_of_frame`——与换算前相比只是换了一把尺，纪律不变。
    """
    x_scale, y_scale = float(width) / COORD_MAX, float(height) / COORD_MAX
    x1, y1, x2, y2 = (float(value) for value in bbox)
    return [x1 * x_scale, y1 * y_scale, x2 * x_scale, y2 * y_scale]


def pixels_to_norm(bbox, width, height):
    """像素框 → 0～1000 归一化。`norm_to_pixels` 的逆，测试与「人工核对某条答题」时用。"""
    x_scale, y_scale = COORD_MAX / float(width), COORD_MAX / float(height)
    x1, y1, x2, y2 = (float(value) for value in bbox)
    return [x1 * x_scale, y1 * y_scale, x2 * x_scale, y2 * y_scale]


def iou_xyxy(a, b):
    """两个 `[x1, y1, x2, y2]` 框的 IoU。退化框（面积 ≤ 0）按 0 处理，不抛错。

    **委托给 `agibot.core.media.geometry.iou`**：全仓只留一份实现。那份模块的注释写明了理由
    ——`perception_eval` 也在用同一个 IoU，各写一份会让「IoU ≥ 0.5」这个阈值
    在不同评测线之间悄悄分叉。这里保留薄包装只是因为调用点在 20 多处、且本线的框是像素尺度
    （geometry 那份是给 0~1 归一化框用的，但 IoU 与尺度无关，函数体通用）。
    """
    return _geometry_iou(a, b)


def center_in(pred, truth):
    """预测框中心是否落在真值框内（含边界）。"""
    cx, cy = (pred[0] + pred[2]) / 2.0, (pred[1] + pred[3]) / 2.0
    return truth[0] <= cx <= truth[2] and truth[1] <= cy <= truth[3]


def validate_bbox(raw):
    """回报的 `bbox_xyxy` 是否合规。返回 `(bbox 或 None, 错误说明 或 None)`。

    **只做格式校验，不修**：4 个有限数、`x1 < x2`、`y1 < y2`。**不要求落在 0～1000 内**——
    模型给出 1200 是坐标系理解或定位出错，不是「没按格式答」，强行判不合规会把
    「定位偏了」误记成「没按格式答」。越界量在换算成像素后单列 `out_of_frame`。
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None, f"bbox_xyxy 必须是 4 个数的数组，实际 {raw!r}"
    values = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None, f"bbox_xyxy 含非数值：{item!r}"
        if not math.isfinite(float(item)):
            return None, f"bbox_xyxy 含非有限数：{item!r}"
        values.append(float(item))
    if not (values[0] < values[2] and values[1] < values[3]):
        return None, f"bbox_xyxy 不满足 x1<x2 且 y1<y2：{values}"
    return values, None


def _out_of_frame(bbox, width, height):
    """框超出画面的像素量（四边之和）；0 = 完全在画面内。"""
    return round(max(0.0, -bbox[0]) + max(0.0, -bbox[1])
                 + max(0.0, bbox[2] - width) + max(0.0, bbox[3] - height), 3)


def evaluate_case(truth, reports, *, cue_start_s):
    """一条 case 的指标。

    `truth`：`{"bbox_xyxy", "width", "height"}`；`reports`：`extract_reports` 的行
    （`at_s` 是协议层到达的**会话墙钟**秒数）；`cue_start_s`：cue 开始推送的**会话墙钟**
    秒数（由 `feed_timeline` 换算，见 `run.cue_start_wall_s`）。

    两个时钟必须同源（`feed_timeline` 的零点与 `raw_events.t_s` 相同，见
    `stream.StreamState.feed_timeline`）。`cue_start_s is None`（拿不到零点）时**不猜**：
    所有回报都当「cue 之后」，并在 `cue_split` 里标 `unavailable`，读的人知道切分没做。

    回报的 `bbox_xyxy` 按契约是 0～1000 归一化（`norm_to_pixels` 换算后才与像素真值比）；
    原始数值原样留在 `pred_bbox_norm`，`pred_bbox` 是换算后的像素框。
    """
    width, height = int(truth["width"]), int(truth["height"])
    gt = [float(value) for value in truth["bbox_xyxy"]]
    ordered = sorted(reports or (), key=lambda row: row.get("at_s", 0.0))
    if cue_start_s is None:
        before, after, split = [], ordered, "unavailable"
    else:
        before = [row for row in ordered if row.get("at_s", 0.0) < cue_start_s]
        after = [row for row in ordered if row.get("at_s", 0.0) >= cue_start_s]
        split = "feed_timeline"

    result = {
        "status": None, "iou": None, "pred_bbox": None, "pred_bbox_norm": None,
        "gt_bbox": gt, "coord_contract": COORD_CONTRACT,
        "center_hit": None, "out_of_frame": None, "error": None,
        "premature_reports": len(before), "reports_after_cue": len(after),
        "valid_reports_after_cue": 0, "cue_split": split,
    }
    for threshold in IOU_THRESHOLDS:
        result[f"hit@{threshold}"] = False

    if not ordered:
        result["status"] = "no_report"
        return result
    if not after:
        result["status"] = "no_cue_report"
        return result

    valid = []
    last_error = None
    for row in after:
        bbox, error = (validate_bbox(row.get("bbox_xyxy"))
                       if row.get("ok") else (None, row.get("error") or "回报不合规"))
        if bbox is not None:
            valid.append((row, bbox))
        else:
            last_error = error
    result["valid_reports_after_cue"] = len(valid)
    if not valid:
        result["status"] = "invalid_report"
        result["error"] = last_error
        return result

    row, reported = valid[-1]
    bbox = norm_to_pixels(reported, width, height)
    iou = iou_xyxy(bbox, gt)
    result.update({
        "status": "measured", "iou": round(iou, 4), "pred_bbox": bbox,
        "pred_bbox_norm": reported,
        "center_hit": center_in(bbox, gt), "out_of_frame": _out_of_frame(bbox, width, height),
        # 诊断：同一组数**当像素读**会得多少 IoU。约定的检测器——见模块头「坐标是 0～1000」。
        "iou_if_pixels": round(iou_xyxy(reported, gt), 4),
        "answered_at_s": row.get("at_s"),
    })
    for threshold in IOU_THRESHOLDS:
        result[f"hit@{threshold}"] = iou >= threshold
    return result


def evaluate_file(truth_path, turns_path, *, cue_start_s):
    """读 `000_gt/<id>.json` 与 `turns.jsonl`，返回指标 dict（落盘由调用方做）。"""
    truth = json.loads(Path(truth_path).read_text(encoding="utf-8"))
    reports = []
    if Path(turns_path).is_file():
        for line in Path(turns_path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                reports.append(json.loads(line))
    metrics = evaluate_case(truth, reports, cue_start_s=cue_start_s)
    metrics["case_id"] = truth.get("case_id")
    return metrics


class ObjectBoxEvalTask(BaseTask):
    """一个 case 一份指标。`text` 是一份 spec（JSON 字符串或对象）：
    `case_id` / `gt` / `turns` / `cue_start_s`（可为 null）/ [`sut`] / [`model`]。
    """

    config_name = "object_box_eval"
    needs_model = False
    main_suffix = ".json"

    def run_case(self, text):
        spec = json.loads(text) if isinstance(text, str) else dict(text or {})
        if not spec.get("case_id"):
            raise ValueError("spec 缺 case_id")
        gt_path, turns_path = Path(spec["gt"]), Path(spec["turns"])
        if not gt_path.is_file():
            raise FileNotFoundError(f"{gt_path} 不存在（先跑真值）")
        if not turns_path.is_file():
            raise FileNotFoundError(f"{turns_path} 不存在（这场没跑过模型）")
        metrics = evaluate_file(gt_path, turns_path, cue_start_s=spec.get("cue_start_s"))
        metrics["model"] = spec.get("model")
        metrics["sut"] = spec.get("sut")
        return TaskResult(dumps_json(metrics), ".json")
