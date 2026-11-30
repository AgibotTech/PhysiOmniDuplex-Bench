# 物品感知评测 · 操作手册

> 实现见 `agibot/workflows/object_perception_bench/SKILL.md`；通用流程见 [`common.md`](common.md)。

## 入口

```bash
python3 bench_cli.py object --case-spec data/cases/object_perception --sut dashscope_omni
```

## 关键参数

| 参数 | 说明 |
| --- | --- |
| `--sut` | 单家 / `both`（前两家）/ `all`（五家串行） |
| `--case-spec` | 默认 `data/cases/object_perception` |
| `--chunk-ms` | 推流分块（默认 20） |
| `--fps` | 抽帧率 |
| `--limit` | 只跑前 N 场 |
| `--re-evaluate` | 只重算 IoU（零模型调用） |
| `--case-id` | 点名几条 case（可重复） |

## 零成本核对

```bash
python3 bench_cli.py object --case-spec data/cases/object_perception --sut none --limit 2
```

## 产物

```
001_cases/<case_id>/{input.mp4,annotation.json,...}
000_gt/<case_id>.json
002_metrics/<sut>/<case_id>.json
_run/report.{md,json}
<批次>/_reports/OBJECT_REPORT.{md,json}   # 挂在批次下且 ≥2 个 run 时自动刷新
```

## 注意

- 不调裁判：IoU 是纯计算；`--re-evaluate` 零模型调用。
- 坐标契约 0～1000 归一化；`iou_if_pixels` 是违约检测器。
- 跑批必须补推解码末帧，否则模型看不到最后一帧。
