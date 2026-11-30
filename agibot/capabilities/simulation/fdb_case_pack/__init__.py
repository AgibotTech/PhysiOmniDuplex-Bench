"""把一段音轨或视频摊成 FDB 判据认的样本目录（skill: fdb_case_pack）。

`full_duplex_bench` 的判据只认 `<case_dir>/{input.wav, output.wav, annotation.json}` 这一种形状。
本能力负责把「手上的素材」变成那个形状：抽 16 kHz 音轨、把处理过的音轨贴回画面成 `input.mp4`、
写标注、写 provenance。零模型调用——所有变换都是 ffmpeg 与文件拷贝。

**抽帧不在本能力里做**：帧率是跑批时的选择（`--fps`），不是素材属性。`extract_frames()`
由推流侧按当次帧率调用，抽出来的帧只活在 case 目录的 `frames/` 里过一趟。

**官方标注字段与官方标注文件**：`official_fields()` / `official_files()` 把我们的最小集
标注派生到 Full-Duplex-Bench 官方的形状（`context` / `interrupt` / `timestamp` 等键，
以及 `pause.json` / `turn_taking.json` / `interrupt.json` / `metadata.json`）。
`ensure_official_fields()` 是给存量样本回填用的幂等入口。
"""

from agibot.capabilities.simulation.fdb_case_pack.pack import (
    FdbCasePackError,
    FdbCasePackTask,
    ensure_official_fields,
    extract_frames,
    official_fields,
    official_files,
    official_transcript,
)

__all__ = ["FdbCasePackError", "FdbCasePackTask", "ensure_official_fields",
           "extract_frames", "official_fields", "official_files", "official_transcript"]
