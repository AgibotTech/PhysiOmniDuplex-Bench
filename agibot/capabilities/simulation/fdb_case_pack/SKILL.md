# fdb_case_pack — 把一段音轨/视频摊成 FDB 判据认的样本目录

## 何时用

手上有一段**音轨或视频**，要把它变成 `full_duplex_bench` 判据能直接读的样本目录
（`<out_dir>/<subset>/<case_id>/{input.wav, input.mp4, annotation.json, media.json, case.json}`）时。

典型场景：把自己拍的视频、文生视频的成品、或已经混好的 wav 纳入 FDB 口径的评测。

## 何时别用

- 素材已经是摊好的样本目录 → 不需要本能力。
- 要从剧本造一段会话（含 TTS、混音、多轨标注）→ 不在本工程范围。
- 要跑评测 → `workflow.full_duplex_bench`；本能力只准备输入，不判任何指标。

## 输入与输出

输入：`text` 是一份 **case spec**（JSON 字符串或对象）：

| 字段 | 含义 |
| --- | --- |
| `case_id` / `subset` | 输出目录 = `<out_dir>/<subset>/<case_id>/` |
| `audio` / `video` | 二选一；给 `video` 时抽音轨、处理后贴回画面成 `input.mp4` |
| `script` | 拷成 `script.txt`（标注环节要读） |
| `annotation` | 已有标注（路径或对象）；给了就落 `annotation.json` |
| `task` / `overlap_kind` / `windows` | 覆盖标注里的同名项（**只改写出的副本**，源文件不动） |
| `mute_spans` | 这些区间写成**严格零**（参考设备播报），段外逐样本不变 |
| `source` | provenance，原样写进 `media.json` |

参数：`out_dir`（必填）。

输出：`case.json`（判据与推流直接读的摊平字段）+ `case.media.json`。
目录里另有 `input.wav`（16 kHz mono s16le）、`input.mp4`（有画面时；视频流直拷、
音轨换成 `input.wav` 那条，**音画已对齐**），以及可选的 `script.txt` / `annotation.json`。

**转换协议号 `PACK_PROTOCOL` 是跨批次复用的键**（`workflows/_shared/case_store`）：

凡是会改变产出字节的实现改动（ffmpeg 参数、采样率、静音口径、官方字段派生、`case.json`
字段集、`sequence.json` 形状……）都必须把它加一。加一是手动的——代码哈希只能说明"实现变了"，
说明不了"该不该重摊"。忘记加一的后果是：新批次会拿到与当前协议不一致的媒体与派生标注，而
`input.wav` 的哈希其实相同，报告上看不出来。协议号变了就各自一套数据，互不复用。

**还会补标注字段与标注文件**（`official_fields` / `official_files`）：

| 文件 | 触发条件 |
| --- | --- |
| `pause.json` | `task == pause_handling`（逐窗口一条） |
| `turn_taking.json` | `task == smooth_turn_taking` |
| `interrupt.json` | `task == user_interruption` |
| `metadata.json` | `task == overlap_handling` |
| `output.json` | 有 `transcript.json` 时（`begin_time`/`end_time` → 官方 `timestamp`） |

官方那几个 eval 脚本（`Full-Duplex-Bench` 仓库的 `v1_v1.5/evaluation/`）
读的是这些文件而不是 `annotation.json`，产出之后可以直接指向我们的样本目录跑。

**不抽帧**。帧率是**跑批时的选择**（`full_duplex_bench --fps`），不是素材属性；
抽帧由推流侧的 `extract_frames(video, dest, fps)` 按当次帧率现做。预抽会把帧率与这份
数据绑死（换一个值就得重建数据集），还会让"帧数 ÷ 时长"与推流侧记的 fps 悄悄脱钩。

`media.json` 里记着 `has_video` / `video_fps` / `mute_spans` 段数——判据只看 `input.wav`，
看不出它被改过，不记下来同一段素材的两个版本就没法归因。

### 官方标注字段的派生规则

| 字段 | 来源 |
| --- | --- |
| `timestamp` / `window` | `windows[0]`（摊平字段同口径） |
| `timestamps` | `windows` 全列表 |
| `text` / `label_text` | 事件常量 `[PAUSE]` / `[TURN-TAKING]` |
| `context` / `context_text` | `start < windows[0][0]` 的**全部** user span 文本 |
| `interrupt` / `current_turn_text` | 与 `windows[0]` 重叠的那一段：`user_interruption` 取 user span，其余取 device span |

都是 `setdefault` 语义——**只补缺，不覆盖**源标注已有的值。

## 示例

没有 CLI 子命令——它是 `full_duplex_bench` 的 `import_cases()` 里逐条调用的垫片：

```python
FdbCasePackTask().run_case(dumps_json(spec), out_dir="output/x/001_cases")
# → output/x/001_cases/<subset>/<case_id>/{input.wav, input.mp4, media.json, case.json}

# 推流侧按当次帧率现抽（同一目录重复调用会复用；换 fps 则清掉已有帧）
frames = extract_frames(case_dir / "input.mp4", case_dir / "frames", fps=2.0)
```

## 验收

零模型调用，可逐字节复核：

1. `input.wav` 是 16 kHz 单声道 s16le（`ffprobe` 核）；
2. `mute_spans` 覆盖的样本**全为 0**、区间外与源逐字节相同（唯一允许的例外是 wav 头）；
   `input.mp4` 的音轨**同样**要满足这一条——它必须是 `pcm_s16le`，AAC 会把静音编出残差；
3. `case.json` 的键集与官方数据摊平出来的那份一致——下游 `run_sut` / `evaluate` 只读这些键，
   缺一个就是 None，错在这里最难查；
4. 有画面的样本目录里**不该有 `frames/`**——有就说明帧率被预抽焊死了。

## 已知坑

- **`version` 写 `"v1"`，不是 `v1.0`/`v1.5`**。写成官方版本号会让自家数据被套上官方 JSD 真值。
- **mp4 音轨不能用 AAC**。实测 AAC 把严格零的静音段编成峰值 45–123 的残差，
  "段内非零样本 0 个"这条保证就失效了——拿 mp4 音轨跑 VAD 会把设备播报当成轻声说话。
  PCM 在 mp4 里合法，代价是每场多 3–4 MB。
- **别把抽帧搬回建数据集那一步**。帧率是跑批参数（豆包 2 FPS 上限、MOSS 无上限、
  稀疏对照还会降到 1 fps），预抽等于把它焊死在这份数据上。抽出来的帧存在
  `<case_dir>/frames/` + 一个 `.fps` 标记，换帧率时已有帧会被清掉——不清会混进上一批的帧数。
- **静音写严格零而不是低电平**：FDB 的 `input.wav` 空档就是数字静音，判据的
  `speech_spans` 用相对门限，低电平会被当成"有人在轻声说话"。
- **覆盖 `task`/`windows` 只作用于副本**：真实拍摄那批的标注是别的批次算的，
  改源文件会让那次批次的指标无法复现。
- **`device_spans` 不是可选的静音项**。真实拍摄的素材里设备播报是外放录进去的，
  而判据假设被测系统听到的是电信号——不静音，VAD 会把设备播报算成"用户在说话"
  （实测 POV_11 从 6 段变 14 段）；
  代价是「设备说话时模型让不让出话轮」这条信息没有了，那段是死寂不是有人说话。
- **`context` 取全部前置 user span，不是最后一句**。官方语义是「被打断之前用户说的那一段」；
  取最后一句会编出假话题——POV_12 的窗口在 12.08 s，最后一句前置台词是「去买杯奶茶吧」，
  而真正的原话题是开头那句「洗手间怎么走」。
- **`interrupt` / `current_turn_text` 取第一个窗口，不是最后一个**。官方 `interrupt.json`
  只有一个 `timestamp`；取最后一个窗口会挑到会话末尾的短应答（POV_06 会挑出「不受影响」
  而不是真正打断用户的「陶艺课只剩两个正式名额了」）。
- **`smooth_turn_taking` 的窗口是启发式**。这批素材没有人工标的换人点，用 VAD 最大间隙
  补，并在标注里写 `windows_basis: "vad_max_gap"`。实测 3 场的落点在音频的 13% / 73% / 80%，
  而官方人工标记在 44–55%——**分布明显不同，读指标时必须看到这一条**。
- **不造 `context.wav` / `interrupt.wav` 等音频切片**。官方 eval 脚本没有一处读它们
  （`eval_user_interruption.py` 只读 `interrupt.json` 的文本）。
