# 感知评测 · 操作手册

> 实现见 `agibot/workflows/perception_bench/SKILL.md`；通用流程见 [`common.md`](common.md)。

## 入口

```bash
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut dashscope_omni
```

## 关键参数

| 参数 | 说明 |
| --- | --- |
| `--sut` | 单家 / `both`（前两家）/ `all`（五家串行） |
| `--case-spec` | 默认 `data/cases/multimodal_perception` |
| `--beat-ms` | 逐拍聚合窗口（默认 3000） |
| `--chunk-ms` | 推流分块（默认 20） |
| `--fps` | 抽帧率 |
| `--re-evaluate` | 不跑 SUT，整批重算判据；说话人描述判分会重调裁判（配 `--no-describe` 关掉） |
| `--no-describe` | 跳过说话人描述判分（省钱） |
| `--no-interrupt` | 关掉服务端 VAD 的打断取消（默认开，正式批保持开启） |
| `--case-id` | 点名几条 case（可重复） |

## 零成本核对

```bash
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut none --limit 2
```

## 产物

```
001_beats/<sut>/<case_id>/turns.jsonl
002_metrics/<sut>/<case_id>.json
002_metrics/<sut>/<case_id>.description.json
_run/report.{md,json}
_run/rule_speaker.md
<批次>/_reports/PERCEPTION_REPORT.{md,json}   # 挂在批次下时自动刷新
<批次>/_reports/rule_speaker.md               # 细则副本（不写 output/ 根目录）
```

## 注意

- 自由会话 `autonomous`：模型只返回工具调用、不产生语音。
- 描述判分每对一次裁判调用；`--no-describe` 可跳过。
- MOSS 单列，不与另几家并列读。
