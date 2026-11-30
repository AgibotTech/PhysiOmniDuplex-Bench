"""归一化框的几何运算：IoU 与一对一配对。

坐标一律是 `[x1, y1, x2, y2]`、归一化到 0~1、左上右下顺序——这是模型输出与真值共同的约定
（`tasks.normalize_boxes` 已经把模型的错形状挡在外面了）。放在 core 是因为**多条评测线都要用**：
`perception_eval` 用它把模型框与真值框配对，`object_perception_bench` 也复用同一份 IoU。
两边各写一份会让「IoU ≥ 0.5」这个阈值在两处悄悄分叉。
"""


def iou(left, right):
    """两个框的交并比。退化框（宽或高 ≤ 0）返回 0，不抛错——模型偶尔会给出零宽框。"""
    lx1, ly1, lx2, ly2 = (float(value) for value in left)
    rx1, ry1, rx2, ry2 = (float(value) for value in right)
    inter_w = min(lx2, rx2) - max(lx1, rx1)
    inter_h = min(ly2, ry2) - max(ly1, ry1)
    if inter_w <= 0 or inter_h <= 0:
        return 0.0
    intersection = inter_w * inter_h
    union = ((lx2 - lx1) * (ly2 - ly1) + (rx2 - rx1) * (ry2 - ry1) - intersection)
    return 0.0 if union <= 0 else intersection / union


def match_boxes(predicted, expected, threshold=0.5):
    """一对一配对，按 IoU 从高到低贪心。返回 `[(pred_index, gt_index, iou), …]`。

    贪心而不是匈牙利：框数是 2~5 个量级，最优分配与贪心的差别只会在两个框互相重叠时出现，
    而那种情况本身就该判成"分不开"。贪心的结果可复现，最优分配的实现要引入一个新依赖。
    """
    pairs = []
    for pred_index, pred in enumerate(predicted or ()):
        for gt_index, gt in enumerate(expected or ()):
            score = iou(pred, gt)
            if score >= threshold:
                pairs.append((score, pred_index, gt_index))
    pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_pred, used_gt, matched = set(), set(), []
    for score, pred_index, gt_index in pairs:
        if pred_index in used_pred or gt_index in used_gt:
            continue
        used_pred.add(pred_index)
        used_gt.add(gt_index)
        matched.append((pred_index, gt_index, round(score, 4)))
    return matched
