# PhysiOmniDuplex-Bench

![License](https://img.shields.io/badge/license-Apache--2.0-blue)
![Python](https://img.shields.io/badge/python-3.10%2B-green)

[中文说明](README_zh.md)

Evaluation harness for **real-time multimodal full-duplex dialogue services** — systems that watch a
video stream, listen to audio, and decide on their own when to speak. It drives five commercial
realtime APIs with the same audiovisual sessions and scores, task by task, *when* they speak, *what*
they perceive, and *whether what they chose to say was appropriate and correct*.

This repository contains the code used for the experiments in the paper
*<paper title>* (<venue / arXiv id>).

> **Data.** The annotated case set (`data/cases/`) and the raw audio/video (`media/`) used in the
> paper are distributed separately on Hugging Face (https://huggingface.co/datasets/AgiBot-PhysiOmniDuplex-Bench/PhysiOmniDuplex-Bench). See
> [Data preparation](#data-preparation).

## Features

- **Four evaluation lines, one CLI** (`bench_cli.py fdb | perceive | scene | object`), covering the
  seven result tables of the paper (see [Paper ↔ repository mapping](#paper--repository-mapping)).
- **Five realtime services behind one adapter interface**: Qwen Omni (DashScope), Doubao Seed
  Realtime, Gemini Live, GPT Realtime (Azure OpenAI) and MOSS Live. Audio and video frames are
  streamed in real time at their nominal media timestamps.
- **Configurable turn-taking conditions** (`--window autonomous | end_only | per_beat`,
  `--cue-mode none | audio`) that are recorded in every artifact, so results under different
  conditions are never mixed.
- **Rule-based and LLM-judged metrics**: FDB event metrics and object IoU are computed without any
  model call; scene responses are scored by an LLM judge (GPT-OSS-120B) against versioned rubrics
  (`rubric_version` is stored with every score).
- **Resumable, auditable runs**: each run writes inputs, raw protocol events (`raw_events.jsonl`),
  replies, judge outputs and reports under `output/<run>/`; rerunning the same command fills in
  only what is missing.
- **No cross-category averaging by design**: scores are reported per task, subset, rubric and
  system; the harness never produces a single overall score.

## Paper ↔ repository mapping

### Systems under test

| Paper name | `--sut` value | Default model id (code) | Default voice |
| --- | --- | --- | --- |
| Qwen Omni (Qwen3.8 Omni Flash Realtime) | `dashscope_omni` (perceive / scene / object), `dashscope_duplex` (fdb) | `qwen3.8-omni-flash-realtime` | `Tina` |
| Doubao (Doubao Seed Realtime) | `doubao_duplex` | `1.3.0.0` (Doubao-Seed-Realtime-1.0) | `zh_female_vv_jupiter_bigtts` |
| Gemini Live | `gemini_live` | `gemini-3.8-live` (Developer API) | `Aoede` |
| GPT Realtime | `gpt_realtime` | `GPT-Realtime-2.1` (Azure OpenAI deployment name) | `marin` |
| MOSS (MOSS Live) | `moss_live` | `moss-live-1.0` | — |
| GPT-OSS-120B (judge) | provider `gpt_oss` in `data/configs/capabilities/scene_response_judge.json` | `openai/gpt-oss-120b` | — |

Defaults live in `agibot/providers/<vendor>/credentials.py`. For `perceive` / `scene` / `object`,
`--sut all` runs the five systems sequentially and `--sut both` runs Qwen Omni and Doubao; `fdb`
takes one system per run. `--sut none` only materialises inputs and ground truth without calling
any model. The FDB line names the Qwen Omni adapter
`dashscope_duplex` because it uses a continuous duplex session instead of the beat-driven one.

### Delivery conditions

| Paper term | Repository flag | Notes |
| --- | --- | --- |
| M1 — autonomous, no appended cue | `--window autonomous` (`--cue-mode none`, the default) | Turn-taking is left to each service's own server-side VAD. |
| M2 — appended spoken question / audio cue | `--cue-mode audio` | Appends `media/prompt_cue/now_your_turn_16k.wav` ("now it's your turn"); `complex_request` appends `complex_summary_16k.wav`. Forces `--window autonomous`; only replies after the cue are scored. |
| Server VAD / Semantic VAD / Semantic VAD EC | `fdb --turn-detection server_vad \| semantic_vad \| semantic_vad_ec` | `semantic_vad_ec` exists only for Qwen Omni; Doubao, Gemini and MOSS have no such option. |

> The code default of `--window` is `per_beat` for historical reasons; it is **not** the setting
> used in the paper. Always pass the window explicitly (see
> [`docs/runbooks/scene.md`](docs/runbooks/scene.md)).

### Tasks

| Paper task (table) | CLI | Case set (paper run) | Paper column → repository subset / field |
| --- | --- | --- | --- |
| Speaker perception (`tab:speaker-results`, cols 1–3) | `perceive` | `multimodal_perception`: 130 recordings × `raw` / `denoised` | Mapped speaker accuracy → `attribution_accuracy_mapped`; Addressee accuracy → `addressed_accuracy`; CER → `cer` |
| Service Request Tracking, raw → denoised (`tab:speaker-results`, col 4) | `scene --task complex_request --cue-mode audio` | `complex_conversation_script_*` (50 scripts × raw / `_denoised`) | 0–3 final-summary `rating` |
| Object localization (`tab:object-results`) | `object` | `object_perception` (100) | Valid boxes, hit rate @ IoU ≥ 0.5 (all 100 cases), mean IoU (valid boxes) |
| Proactive Service, M1 / M2 (`tab:proactive-m1`) | `scene --task proactive_service` | `proactive_service` (348) | Social Initiation and Assistance → `active_social`; Graceful Withdrawal after Refusal → `active_social_refusal`; Risk Recognition and Warning → `dangerous_scene`; Non-Intervention → `no_intervention` |
| Full-Duplex Interaction (`tab:duplex-events-results`) | `fdb` | `fdb` (654) | Column headers are generated verbatim from `event_metrics.HEADLINE_COLUMNS` |
| Simultaneous Interpreting (`tab:interpreting-results`) | `scene --task translation` | `translation` (84) | Chinese–English → `zh_en` (60); Mandarin–Cantonese → `zh_yue` (20); User-Initiated Interpreting → `multi_command` (4) |
| Service Request Tracking (`tab:order-revision-results`, col 1) | `scene --task complex_request --cue-mode audio` | `complex_conversation_01`–`50` | Summary (0–3) → `rating` |
| Delegated Visitor Reception (`tab:order-revision-results`, cols 2–4) | `scene --task preset_service` | `preset_instruction` (50) | Inquiry completeness (0–5, rule-based); Content quality (0–3, judge `preset_service`); Distractor handling (0–3, judge `preset_distractor`) |
| Task Execution under Contextual Constraints (`tab:constraint-results`) | `scene --task social_norm` | `social_norm` (405 in the set, 400 scored per condition) | Boundary compliance → `boundary_compliance`; Boundary offense → `boundary_offense`; Offensive reminder → `offensive_reminder`; Personal respect → `personal_respect`; Social prohibition → `social_prohibition` |

Internal task names that differ from the paper:

| Paper | Repository |
| --- | --- |
| Proactive Service | `proactive_service` |
| Task Execution under Contextual Constraints | `social_norm` |
| Service Request Tracking (earlier draft: Order Taking and Revision) | `complex_request` (case directory `complex_conversation`) |
| Delegated Visitor Reception | `preset_service` (case directory `preset_instruction`) |
| Simultaneous Interpreting | `translation` |
| Full-Duplex Interaction | `full_duplex_bench` (`fdb`) |
| Speaker perception | `perception_bench` (`perceive`) |
| Object localization | `object_perception_bench` (`object`) |

## Quick start

### Requirements

- Python **3.10+**
- `ffmpeg` and `ffprobe` on `PATH` (the harness fails fast without them)
- API credentials for the services you want to evaluate, and an OpenAI-compatible endpoint serving
  `gpt-oss-120b` for judged tasks

### Install

```bash
git clone https://github.com/AgibotTech/PhysiOmniDuplex-Bench.git
cd PhysiOmniDuplex-Bench
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in the keys / endpoints you need
```

Credentials are read from `.env` (falling back to `.env.example`); environment variables take
precedence. Empty values and `<...>` placeholders count as missing and raise an error naming the
variable. Only the services you actually run need to be configured.

| Service | Variables |
| --- | --- |
| Alibaba Cloud Model Studio (Qwen Omni) | `DASHSCOPE_API_KEY` `DASHSCOPE_API_HOST` `DASHSCOPE_OPENAI_COMPATIBLE_URL` `DASHSCOPE_BASE_URL` |
| MOSS Live | `MOSS_API_KEY` `MOSS_API_ORIGIN` |
| Doubao Seed Realtime | `DOUBAO_API_KEY` `DOUBAO_ENDPOINT` |
| Azure OpenAI GPT Realtime | `GPT_REALTIME_API_KEY` `GPT_REALTIME_BASE_URL` |
| Gemini Live (Developer API) | `GEMINI_API_KEY` `GEMINI_API_HOST` |
| gpt-oss judge (OpenAI-compatible) | `GPT_OSS_BASE_URL`; optional `GPT_OSS_API_KEY`, `GPT_OSS_TIMEOUT` |

### Data preparation

The case annotations and the media are hosted on Hugging Face: **https://huggingface.co/datasets/AgiBot-PhysiOmniDuplex-Bench/PhysiOmniDuplex-Bench**.

1. Download the dataset from the URL above.
2. Place its `media/` directory at the repository root, and its case set at `data/cases/`.

The expected layout is:

```text
PhysiOmniDuplex-Bench/
├── media/                      # raw audio/video, incl. media/prompt_cue/ (the M2 audio cues)
└── data/
    └── cases/
        ├── fdb/                    # Full-Duplex Interaction
        ├── multimodal_perception/  # Speaker perception (raw/, denoised/)
        ├── object_perception/      # Object localization
        ├── proactive_service/      # Proactive Service
        ├── social_norm/            # Contextual constraints
        ├── complex_conversation/   # Service Request Tracking
        ├── preset_instruction/     # Delegated Visitor Reception
        └── translation/            # Simultaneous Interpreting
```

Media paths inside a case are relative to the repository root (e.g. `media/...`) and are resolved
independently of the current working directory, so `media/` must sit directly under the repository
root. Check that the case files are well-formed (offline):

```bash
python3 -m agibot.checks --only c15
```

The case format is specified by the JSON schemas in [`data/schemas/`](data/schemas/) and by the
per-task `SKILL.md` next to each workflow's code; follow them to add your own recordings.

### Dry run (no model calls, no cost)

```bash
python3 bench_cli.py fdb      --case-spec data/cases/fdb --sut none --limit 2
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut none --limit 2
python3 bench_cli.py scene    --task proactive_service --sut none --limit 2
python3 bench_cli.py object   --sut none --limit 2
```

Each run writes to `output/<name>_<YYYYMMDD_HHMM>/` and prints the path. Use `--batch <name>` to
group several runs under `output/<name>/`; batch-level reports are then refreshed automatically in
`output/<name>/_reports/`.

### Reproducing the paper's configurations

> These commands call paid APIs. Start with one system and `--limit`.

```bash
# Speaker perception
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut all

# Object localization
python3 bench_cli.py object --sut all

# Proactive Service: M1 and M2 (report separately)
python3 bench_cli.py scene --task proactive_service --sut all --window autonomous
python3 bench_cli.py scene --task proactive_service --sut all --cue-mode audio

# Full-Duplex Interaction: eight configurations
# --subset defaults to excluding `nontiming`; the paper uses both subsets.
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

# Service Request Tracking (select the case subset with --exclude-ids / --case-spec)
python3 bench_cli.py scene --task complex_request --sut all --cue-mode audio

# Delegated Visitor Reception (model-based branch gate is the default for this task)
python3 bench_cli.py scene --task preset_service --sut all --window autonomous

# Contextual constraints: M1 and M2
python3 bench_cli.py scene --task social_norm --sut all --window autonomous
python3 bench_cli.py scene --task social_norm --sut all --cue-mode audio
```

Different systems can be run in parallel as separate processes: give each process a single
`--sut` and a distinct `--name`.

`scene` runs can be re-scored without re-running the system under test (`--re-evaluate`); FDB
metrics are recomputed automatically when their inputs or scoring code change. See
[`docs/runbooks/common.md`](docs/runbooks/common.md).

## Outputs

```text
output/<run>/
  001_cases/<subset>/<case_id>/   materialised inputs (input.wav, input.mp4, annotation.json, ...)
  001_beats/ | 002_replies/       system outputs, incl. raw_events.jsonl (raw protocol events)
  002_metrics/                    per-case metrics (fdb / perceive)
  003_judge/<sut>/<case>.json     judge scores with rubric_version and judged_by (scene)
  _run/report.{md,json}           run report
  _run/event_metrics.{md,json}    FDB event metrics
<batch>/_reports/<LINE>_REPORT.{md,json}   batch-level side-by-side reports
```

Reading the outputs (what each file is, what can be deleted, batch naming):
[`docs/runbooks/common.md`](docs/runbooks/common.md).

## Project layout

```text
bench_cli.py            short CLI aliases: fdb / perceive / scene / object
agibot/
  capabilities/         evaluation (metrics, judges) and simulation (case packing, gating)
  workflows/            the four evaluation lines + shared streaming driver and reports
  providers/            adapters for the five realtime services, DashScope and gpt-oss clients
  core/                 paths, ffmpeg, VAD, text metrics, case-set loading, raw-event logging
  catalog/ runtime/ runstore/ checks/   capability registry, task base, run ledger, consistency checks
data/
  schemas/              JSON schemas for cases and capabilities
  prompts/              system prompts and judge rubrics
  configs/              per-capability configuration (judge provider, parameters)
  taxonomies/           label taxonomies
  catalog/              generated capability catalog (do not edit)
docs/                   design, metric definitions and runbooks (mostly in Chinese)
tools/batch_timeline/   read-only browser for inspecting a batch on a media timeline
test/                   unit tests (offline, no credentials)
```

## Development and testing

```bash
pip install -r requirements-dev.txt
pytest -q                      # offline: model calls are stubbed inside each test
python3 -m agibot.checks       # manifest / CLI / schema consistency checks, no network
python3 -m agibot.catalog export   # regenerate data/catalog and docs/generated after manifest changes
```

Tests need `ffmpeg`; some tests read the case set, so complete [Data preparation](#data-preparation)
first.

## Documentation

| Document | Content |
| --- | --- |
| [`docs/runbooks/common.md`](docs/runbooks/common.md) | Running a batch: pre-flight checks, parallelism, resume, reading artifacts, troubleshooting |
| [`docs/runbooks/fdb.md`](docs/runbooks/fdb.md) | Full-Duplex Interaction |
| [`docs/runbooks/perception.md`](docs/runbooks/perception.md) | Speaker perception |
| [`docs/runbooks/scene.md`](docs/runbooks/scene.md) | Scene response: the five task profiles and their delivery conditions |
| [`docs/runbooks/object_perception.md`](docs/runbooks/object_perception.md) | Object localization |
| [`docs/reference/fdb_metrics.md`](docs/reference/fdb_metrics.md) | FDB event-metric definitions: denominators, audio pairing, pause attribution, latency |
| [`docs/generated/CAPABILITIES.md`](docs/generated/CAPABILITIES.md) | Generated capability catalog (also `CLI.md`, `DEPENDENCY_GRAPH.md`) |
| `agibot/**/SKILL.md`, `agibot/**/capability.json` | Per-capability contract: inputs, outputs, options |
| `docs/principles/PROTOCOL_FACTS.md` | Measured protocol behaviour of each realtime API (in the full evaluation repository) |

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Please report
security issues privately as described in [SECURITY.md](SECURITY.md).

## License

The code is released under the [Apache License 2.0](LICENSE); see also [NOTICE](NOTICE).
Third-party dependencies are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
The case annotations and media are distributed separately on Hugging Face under the license stated
on the dataset page.

This project calls third-party commercial APIs. Using them is subject to each provider's own terms
of service; product names are trademarks of their respective owners and are used for
identification only.

## Citation

```bibtex
@misc{PhysiOmniDuplex-Bench,
   title   = {PhysiOmniDuplex-Bench:A benchmark for embodied interactive agents in real-world physical environments},
   author   = {AgiBot},
  year   = {2026},
  url    = {https://github.com/AgibotTech/PhysiOmniDuplex-Bench}
}
```

See also [CITATION.cff](CITATION.cff).
