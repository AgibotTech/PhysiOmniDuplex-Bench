# FDB 全双工时机 · 操作手册

> 判据见 [`../reference/fdb_metrics.md`](../reference/fdb_metrics.md)；通用流程（四项确认、预检、并行、续跑、故障）见 [`common.md`](common.md)。

## 入口

```bash
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut dashscope_duplex --fps 2
```

只跑自采视频 case；官方 FDB 数据包入口（`--data-root` / zip 直读）已删除。

## 关键参数

| 参数 | 说明 |
| --- | --- |
| `--sut` | `dashscope_duplex` / `doubao_duplex` / `moss_live` / `gpt_realtime` / `gemini_live` / `existing`（复用已有 `output.wav`）/ `none` |
| `--case-spec` | 默认 `data/cases/fdb` |
| `--frames` / `--no-frames` | 默认开；纯音频对照批显式写 `--no-frames` |
| `--fps` | 抽帧率 |
| `--limit` | 只跑前 N 场 |
| `--existing-root` | `--sut existing` 时从哪读已有产物 |
| `--retry-underrun` | 播放欠载重试次数 |

## 零成本核对

```bash
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut none --limit 2
```

## 产物

```
output/<batch>/<name>_<start-time>/
  001_cases/<subset>/<case_id>/{input.wav,input.mp4,annotation.json,output.wav,run.json}
  002_metrics/<subset>/<case_id>/<case_id>.json
  _run/report.{md,json}
  _run/event_metrics.{json,md}
output/<batch>/_reports/FDB_REPORT.{md,json}   # 挂在批次下时收尾自动刷新
output/<batch>/_reports/rule_fdb.md            # 细则副本（以 docs/reference/fdb_metrics.md 为准）
```

跨批次对照（例如基线批次与语义 VAD 批次交错成一张总表）：

```bash
python3 -m agibot.workflows.full_duplex_bench.fdb_report <run 目录...> \
    --label "Qwen Omni (server VAD)" --label "^Semantic VAD" --out <md 路径>
```

`--label` 与目标一一对应，`^` 开头是上一行的子行；多个目标不给 `--out` 且公共父目录是
`output/` 时直接报错，不往 `output/` 根目录写。

## 注意

- 换 SUT 必须开新目录：续跑判据是「产物存在」，会读到旧系统的产物。
- 没有 `--re-evaluate`：判据代码或输入一变，同目录续跑自动重算指标。
- 事件级指标是唯一对外口径。
- MOSS 并发上限 = 1，`--sut all` 是串行。
- 前缀截断 case（`annotation.clip_policy = "prefix"`）跑 SUT 时会等这一轮说完、保留尾巴，不裁到输入长度。
