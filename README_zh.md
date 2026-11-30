# PhysiOmniDuplex-Bench

![License](https://img.shields.io/badge/license-Apache--2.0-blue)
![Python](https://img.shields.io/badge/python-3.10%2B-green)

[English](README.md)

面向**实时多模全双工对话服务**的评测工具：被测系统一边看视频流、一边听音频，自己决定什么时候开口。
本工具用同一批音视频会话驱动五家商用实时接口，按任务分别评测它们**何时**开口、**感知**到了什么，
以及**自己决定说的话是否得体、是否正确**。

本仓库是论文 *<论文标题>*（<发表处 / arXiv 编号>）实验部分所用的代码。

> **数据**：论文所用的标注 case 集（`data/cases/`）与原始音视频（`media/`）单独发布在 Hugging Face
> （https://huggingface.co/datasets/AgiBot-PhysiOmniDuplex-Bench/PhysiOmniDuplex-Bench），见 [数据准备](#数据准备)。

## 特性

- **四条评测线、一个命令行入口**（`bench_cli.py fdb | perceive | scene | object`），覆盖论文的七张结果表
  （见 [论文 ↔ 本工程对照](#论文--本工程对照)）。
- **五家实时服务共用一套适配接口**：Qwen Omni（百炼 DashScope）、Doubao Seed Realtime、Gemini Live、
  GPT Realtime（Azure OpenAI）、MOSS Live。音频与视频帧按素材名义时刻实时推送。
- **轮次口径可配**（`--window autonomous | end_only | per_beat`、`--cue-mode none | audio`），
  并写进每一份产物，不同口径的结果不会混在一起。
- **规则指标与模型裁判并存**：FDB 事件指标与物品 IoU 不调用任何模型；场景回复由 LLM 裁判
  （GPT-OSS-120B）按带版本的细则打分（每条分数都记 `rubric_version`）。
- **可续跑、可审计**：每次运行把输入、原始协议事件（`raw_events.jsonl`）、回复、裁判输出和报告写到
  `output/<run>/`；重跑同一条命令只补缺的部分。
- **刻意不做跨类平均**：分数按任务、子集、细则、系统分别报告，不产出单一总分。

## 论文 ↔ 本工程对照

### 被测系统（模型名）

| 论文名 | `--sut` 取值 | 代码默认模型 id | 默认音色 |
| --- | --- | --- | --- |
| Qwen Omni（Qwen3.8 Omni Flash Realtime） | `dashscope_omni`（perceive / scene / object）、`dashscope_duplex`（fdb） | `qwen3.8-omni-flash-realtime` | `Tina` |
| Doubao（Doubao Seed Realtime） | `doubao_duplex` | `1.3.0.0`（Doubao-Seed-Realtime-1.0） | `zh_female_vv_jupiter_bigtts` |
| Gemini Live | `gemini_live` | `gemini-3.8-live`（Developer API） | `Aoede` |
| GPT Realtime | `gpt_realtime` | `GPT-Realtime-2.1`（Azure OpenAI deployment name） | `marin` |
| MOSS（MOSS Live） | `moss_live` | `moss-live-1.0` | — |
| GPT-OSS-120B（裁判） | `data/configs/capabilities/scene_response_judge.json` 中的 provider `gpt_oss` | `openai/gpt-oss-120b` | — |

默认值见 `agibot/providers/<厂商>/credentials.py`。`perceive` / `scene` / `object` 中，`--sut all`
依次跑五家，`--sut both` 跑 Qwen Omni 与豆包；`fdb` 每次只跑一家。`--sut none` 只生成输入与真值，
不调用任何模型。FDB 线的 Qwen Omni 适配器叫 `dashscope_duplex`，因为它走连续双工会话而不是逐拍驱动。

### 投放口径

| 论文术语 | 本工程参数 | 说明 |
| --- | --- | --- |
| M1：自主，不追加 cue | `--window autonomous`（`--cue-mode none`，默认） | 轮次完全交给各家服务端 VAD 判定。 |
| M2：末尾追加语音提问 / audio cue | `--cue-mode audio` | 追加 `media/prompt_cue/now_your_turn_16k.wav`（「现在轮到你了」）；`complex_request` 追加 `complex_summary_16k.wav`。会强制 `--window autonomous`；只对 cue 之后的回复打分。 |
| Server VAD / Semantic VAD / Semantic VAD EC | `fdb --turn-detection server_vad \| semantic_vad \| semantic_vad_ec` | `semantic_vad_ec` 只有 Qwen Omni 有；豆包、Gemini、MOSS 没有这个选项。 |

> `--window` 的代码默认值是 `per_beat`（历史遗留），**不是**论文所用口径。请始终显式指定
> （见 [`docs/runbooks/scene.md`](docs/runbooks/scene.md)）。

### 任务

| 论文任务（表） | 命令 | case 集（论文批） | 论文列 → 本工程子集 / 字段 |
| --- | --- | --- | --- |
| Speaker perception（`tab:speaker-results` 第 1–3 列） | `perceive` | `multimodal_perception`：130 段 × `raw` / `denoised` | Mapped speaker accuracy → `attribution_accuracy_mapped`；Addressee accuracy → `addressed_accuracy`；CER → `cer` |
| Service Request Tracking，raw → denoised（`tab:speaker-results` 第 4 列） | `scene --task complex_request --cue-mode audio` | `complex_conversation_script_*`（50 个剧本 × 原声 / `_denoised`） | 0–3 终态汇总 `rating` |
| Object localization（`tab:object-results`） | `object` | `object_perception`（100） | 有效框数、IoU ≥ 0.5 命中率（分母为全部 100 场）、平均 IoU（仅有效框） |
| Proactive Service，M1 / M2（`tab:proactive-m1`） | `scene --task proactive_service` | `proactive_service`（348） | Social Initiation and Assistance → `active_social`；Graceful Withdrawal after Refusal → `active_social_refusal`；Risk Recognition and Warning → `dangerous_scene`；Non-Intervention → `no_intervention` |
| Full-Duplex Interaction（`tab:duplex-events-results`） | `fdb` | `fdb`（654） | 表头由 `event_metrics.HEADLINE_COLUMNS` 逐字生成 |
| Simultaneous Interpreting（`tab:interpreting-results`） | `scene --task translation` | `translation`（84） | Chinese–English → `zh_en`（60）；Mandarin–Cantonese → `zh_yue`（20）；User-Initiated Interpreting → `multi_command`（4） |
| Service Request Tracking（`tab:order-revision-results` 第 1 列） | `scene --task complex_request --cue-mode audio` | `complex_conversation_01`–`50` | Summary（0–3）→ `rating` |
| Delegated Visitor Reception（`tab:order-revision-results` 第 2–4 列） | `scene --task preset_service` | `preset_instruction`（50） | Inquiry completeness（0–5，规则分）；Content quality（0–3，裁判细则 `preset_service`）；Distractor handling（0–3，裁判细则 `preset_distractor`） |
| Task Execution under Contextual Constraints（`tab:constraint-results`） | `scene --task social_norm` | `social_norm`（集内 405 场，每个口径评 400 场） | Boundary compliance → `boundary_compliance`；Boundary offense → `boundary_offense`；Offensive reminder → `offensive_reminder`；Personal respect → `personal_respect`；Social prohibition → `social_prohibition` |

论文任务名与本工程任务名不同的：

| 论文 | 本工程 |
| --- | --- |
| Proactive Service | `proactive_service` |
| Task Execution under Contextual Constraints | `social_norm` |
| Service Request Tracking（旧稿名 Order Taking and Revision） | `complex_request`（case 目录 `complex_conversation`） |
| Delegated Visitor Reception | `preset_service`（case 目录 `preset_instruction`） |
| Simultaneous Interpreting | `translation` |
| Full-Duplex Interaction | `full_duplex_bench`（`fdb`） |
| Speaker perception | `perception_bench`（`perceive`） |
| Object localization | `object_perception_bench`（`object`） |

## 快速开始

### 环境要求

- Python **3.10+**
- `ffmpeg` 与 `ffprobe` 在 `PATH` 上（缺了直接报错）
- 要评测的服务的 API 凭据；需要裁判的任务还需一个提供 `gpt-oss-120b` 的 OpenAI 兼容端点

### 安装

```bash
git clone https://github.com/AgibotTech/PhysiOmniDuplex-Bench.git
cd PhysiOmniDuplex-Bench
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # 再填入需要的密钥与端点
```

凭据从 `.env` 读取（没有 `.env` 时读 `.env.example`），系统环境变量优先。空值与 `<...>` 占位符都算未配置，
会报错并指出变量名。只需配置实际要跑的服务。

| 服务 | 变量 |
| --- | --- |
| 阿里云百炼（Qwen Omni） | `DASHSCOPE_API_KEY` `DASHSCOPE_API_HOST` `DASHSCOPE_OPENAI_COMPATIBLE_URL` `DASHSCOPE_BASE_URL` |
| MOSS Live | `MOSS_API_KEY` `MOSS_API_ORIGIN` |
| Doubao Seed Realtime | `DOUBAO_API_KEY` `DOUBAO_ENDPOINT` |
| Azure OpenAI GPT Realtime | `GPT_REALTIME_API_KEY` `GPT_REALTIME_BASE_URL` |
| Gemini Live（Developer API） | `GEMINI_API_KEY` `GEMINI_API_HOST` |
| gpt-oss 裁判（OpenAI 兼容） | `GPT_OSS_BASE_URL`；可选 `GPT_OSS_API_KEY`、`GPT_OSS_TIMEOUT` |

### 数据准备

标注 case 与素材发布在 Hugging Face：**https://huggingface.co/datasets/AgiBot-PhysiOmniDuplex-Bench/PhysiOmniDuplex-Bench**。

1. 从上面的地址下载数据集。
2. 把其中的 `media/` 目录放到项目根目录下，case 集放到 `data/cases/`。

放好后的目录结构：

```text
PhysiOmniDuplex-Bench/
├── media/                      # 原始音视频，含 media/prompt_cue/（M2 的提示音）
└── data/
    └── cases/
        ├── fdb/                    # Full-Duplex Interaction
        ├── multimodal_perception/  # Speaker perception（raw/、denoised/）
        ├── object_perception/      # Object localization
        ├── proactive_service/      # Proactive Service
        ├── social_norm/            # Contextual constraints
        ├── complex_conversation/   # Service Request Tracking
        ├── preset_instruction/     # Delegated Visitor Reception
        └── translation/            # Simultaneous Interpreting
```

case 里的媒体路径相对仓库根目录（如 `media/...`），解析时不依赖当前工作目录，因此 `media/` 必须直接放在仓库根目录下。
检查 case 文件格式是否正确（不联网）：

```bash
python3 -m agibot.checks --only c15
```

case 格式以 [`data/schemas/`](data/schemas/) 里的 JSON schema 为准，各任务另见代码旁的 `SKILL.md`；
添加自己的录制素材时按此格式准备。

### 零成本试跑（不调用模型、不花钱）

```bash
python3 bench_cli.py fdb      --case-spec data/cases/fdb --sut none --limit 2
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut none --limit 2
python3 bench_cli.py scene    --task proactive_service --sut none --limit 2
python3 bench_cli.py object   --sut none --limit 2
```

每次运行写到 `output/<name>_<YYYYMMDD_HHMM>/` 并打印路径。用 `--batch <名字>` 可把多个 run 收进
`output/<名字>/`，批次报告会自动刷新到 `output/<名字>/_reports/`。

### 复现论文配置

> 以下命令会调用付费接口。建议先单家、加 `--limit` 试跑。

```bash
# Speaker perception
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut all

# Object localization
python3 bench_cli.py object --sut all

# Proactive Service：M1 与 M2（分开报告）
python3 bench_cli.py scene --task proactive_service --sut all --window autonomous
python3 bench_cli.py scene --task proactive_service --sut all --cue-mode audio

# Full-Duplex Interaction：八个配置
# --subset 默认排除 `nontiming`；论文两个子集都用。
FDB="python3 bench_cli.py fdb --case-spec data/cases/fdb --subset timing --subset nontiming"
$FDB --sut dashscope_duplex                                    # Qwen Omni (server VAD)
$FDB --sut dashscope_duplex --turn-detection semantic_vad      # Qwen Omni, Semantic VAD
$FDB --sut dashscope_duplex --turn-detection semantic_vad_ec   # Qwen Omni, Semantic VAD EC
$FDB --sut doubao_duplex                                       # Doubao
$FDB --sut gemini_live                                         # Gemini Live
$FDB --sut gpt_realtime                                        # GPT Realtime (server VAD)
$FDB --sut gpt_realtime --turn-detection semantic_vad          # GPT Realtime, Semantic VAD
$FDB --sut moss_live                                           # MOSS

# Simultaneous Interpreting
python3 bench_cli.py scene --task translation --sut all --window autonomous

# Service Request Tracking（用 --exclude-ids / --case-spec 选定 case 子集）
python3 bench_cli.py scene --task complex_request --sut all --cue-mode audio

# Delegated Visitor Reception（该任务默认使用模型分支门控）
python3 bench_cli.py scene --task preset_service --sut all --window autonomous

# Contextual constraints：M1 与 M2
python3 bench_cli.py scene --task social_norm --sut all --window autonomous
python3 bench_cli.py scene --task social_norm --sut all --cue-mode audio
```

多家系统可以拆成独立进程并行跑：每个进程只给一家 `--sut`，`--name` 各不相同。

`scene` 可以不重跑被测系统、只重新打分（`--re-evaluate`）；FDB 指标在输入或判分代码变化时自动重算。
见 [`docs/runbooks/common.md`](docs/runbooks/common.md)。

## 产物

```text
output/<run>/
  001_cases/<subset>/<case_id>/   生成的输入（input.wav、input.mp4、annotation.json 等）
  001_beats/ | 002_replies/       系统输出，含 raw_events.jsonl（原始协议事件）
  002_metrics/                    逐场指标（fdb / perceive）
  003_judge/<sut>/<case>.json     裁判分，带 rubric_version 与 judged_by（scene）
  _run/report.{md,json}           单 run 报告
  _run/event_metrics.{md,json}    FDB 事件指标
<batch>/_reports/<LINE>_REPORT.{md,json}   批次级多家并排报告
```

各文件的含义、哪些能删、批次怎么命名，见 [`docs/runbooks/common.md`](docs/runbooks/common.md)。

## 目录结构

```text
bench_cli.py            短命令入口：fdb / perceive / scene / object
agibot/
  capabilities/         evaluation（指标、裁判）与 simulation（case 打包、门控）
  workflows/            四条评测线，以及共用的流式驱动与报告
  providers/            五家实时服务的适配器，DashScope 与 gpt-oss 客户端
  core/                 路径、ffmpeg、VAD、文本指标、case 集加载、原始事件记录
  catalog/ runtime/ runstore/ checks/   能力注册、任务基类、运行账本、一致性检查
data/
  schemas/              case 与能力清单的 JSON schema
  prompts/              系统提示词与裁判细则
  configs/              各能力配置（裁判 provider、参数）
  taxonomies/           标签体系
  catalog/              自动生成的能力清单（不要手改）
docs/                   设计、指标定义与操作手册（以中文为主）
tools/batch_timeline/   只读的批次浏览器，按媒体时间轴查看一批结果
test/                   单元测试（离线、无需凭据）
```

## 开发与测试

```bash
pip install -r requirements-dev.txt
pytest -q                      # 离线：模型调用都在各测试内打桩
python3 -m agibot.checks       # 清单 / CLI / schema 一致性检查，不联网
python3 -m agibot.catalog export   # 改了清单后重新生成 data/catalog 与 docs/generated
```

测试需要 `ffmpeg`；部分测试会读取 case 集，请先完成 [数据准备](#数据准备)。

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/runbooks/common.md`](docs/runbooks/common.md) | 跑批：环境预检、并行、续跑、读产物、故障排查 |
| [`docs/runbooks/fdb.md`](docs/runbooks/fdb.md) | 全双工时机 |
| [`docs/runbooks/perception.md`](docs/runbooks/perception.md) | 说话人感知 |
| [`docs/runbooks/scene.md`](docs/runbooks/scene.md) | 场景回复：五个任务剖面与邀请口径 |
| [`docs/runbooks/object_perception.md`](docs/runbooks/object_perception.md) | 物品感知 |
| [`docs/reference/fdb_metrics.md`](docs/reference/fdb_metrics.md) | FDB 事件级指标细则：分母、音频配对、pause 归属、时延 |
| [`docs/generated/CAPABILITIES.md`](docs/generated/CAPABILITIES.md) | 自动生成的能力清单（另有 `CLI.md`、`DEPENDENCY_GRAPH.md`） |
| `agibot/**/SKILL.md`、`agibot/**/capability.json` | 各能力的契约：输入输出、参数 |
| `docs/principles/PROTOCOL_FACTS.md` | 各家实时接口的实测协议行为（在完整评测仓库中） |

## 贡献

欢迎提交 Issue 与 PR，见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全问题请按 [SECURITY.md](SECURITY.md) 私下上报。

## 许可证

代码采用 [Apache License 2.0](LICENSE) 发布，另见 [NOTICE](NOTICE)。第三方依赖见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。标注 case 与素材单独发布在 Hugging Face，许可证以数据集页面的声明为准。

本工程会调用第三方商用接口，使用须遵守各厂商自己的服务条款；文中产品名为各自所有者的商标，仅用于指代。

## 引用

```bibtex
@misc{<cite_key>,
  title  = {<论文标题>},
  author = {<作者>},
  year   = {2026},
  url    = {https://github.com/AgibotTech/PhysiOmniDuplex-Bench}
}
```

另见 [CITATION.cff](CITATION.cff)。
