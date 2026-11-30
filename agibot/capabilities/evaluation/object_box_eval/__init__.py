"""物品感知判据（skill: object_box_eval）：工具回报的框 vs 真值框，IoU / 中心命中 / 三档命中。"""

from agibot.capabilities.evaluation.object_box_eval.evaluate import (
    COORD_CONTRACT,
    COORD_MAX,
    IOU_THRESHOLDS,
    ObjectBoxEvalTask,
    center_in,
    evaluate_case,
    evaluate_file,
    iou_xyxy,
    norm_to_pixels,
    pixels_to_norm,
    validate_bbox,
)

__all__ = ["COORD_CONTRACT", "COORD_MAX", "IOU_THRESHOLDS", "ObjectBoxEvalTask", "center_in",
           "evaluate_case", "evaluate_file", "iou_xyxy", "norm_to_pixels", "pixels_to_norm",
           "validate_bbox"]
