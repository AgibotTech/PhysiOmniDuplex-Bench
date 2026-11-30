# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - <release date>

### Added

- First public release of the evaluation code used in the paper.
- Four evaluation lines behind `bench_cli.py`: `fdb` (full-duplex event metrics), `perceive`
  (speaker perception), `scene` (proactive service, contextual constraints, service request
  tracking, delegated visitor reception, simultaneous interpreting) and `object` (object
  localization).
- Adapters for five realtime services: Qwen Omni (`qwen3.8-omni-flash-realtime`), Doubao Seed
  Realtime (`1.3.0.0`), Gemini Live (`gemini-3.8-live`), GPT Realtime (`GPT-Realtime-2.1`) and MOSS
  Live (`moss-live-1.0`).
- GPT-OSS-120B judge with versioned rubrics; delivery conditions M1 (`--window autonomous`) and
  M2 (`--cue-mode audio`).

### Data

- The case annotations (`data/cases/`) and media (`media/`) used in the paper are distributed
  separately on Hugging Face (https://huggingface.co/datasets/AgiBot-PhysiOmniDuplex-Bench/PhysiOmniDuplex-Bench); see "Data preparation" in the README.
