# duplex_video — 把双工评测的两条音轨渲染成 mp4

## 何时用

要把一段双工评测的证据（用户轨、模型轨、以及"哪几段是标注的事件窗口"）变成人一眼能看的东西：
波形起伏 = 音量，顶部色块 = 停顿/打断窗口，双轨上下叠 = 谁在什么时候说。零模型调用。

它也是**纯音频数据接视频评测的口子**：将来数据自带画面时，把 `user_audio` 换成 `input.mp4`、
多抽一路画面即可，判据层不用动。

## 何时别用

- 要**生成**画面（首帧+音频→说话视频、按分镜拼镜头）：不在本工程范围。本能力是零计费的 ffmpeg 拼接。
- 要判指标：用 `full_duplex_bench`。视频只是证据载体，判据不读它。

## 输入与输出

端口：`text`（仅作命名）、`user_audio`、`model_audio`（可选）、`markers`（可选，`[[start, end], ...]`）。
参数：无。输出：一段 mp4（单轨=用户波形 + 原音轨；双轨=上下叠 + `amix` 混合音轨）。

## 示例

```bash
python3 bench_cli.py duplex_video --user-audio output/x/001_cases/timing/st_001/input.wav \
    --model-audio output/x/001_cases/timing/st_001/output.wav \
    --markers-json '[[6.601, 7.298]]'
```

workflow 里 `full_duplex_bench --video` 会按样本批量调用同一套渲染。

## 验收

无常设验收能力。ffmpeg 产物在 `test/capabilities/test_full_duplex_bench.py` 里核 `probe()`：
有音轨、有视频轨、时长与源一致。

## 已知坑

- **本机 ffmpeg 没有 `drawtext` 滤镜**（只有 `drawbox`/`showwaves`/`vstack`/`amix` 这些），所以
  只画色块、不画文字。不要为了加标签去引字体——缺滤镜时 ffmpeg 直接失败。
- **渲染落在临时目录再以字节返回**：run 目录里只出现完整文件。直接写到 step 目录会让中断留下
  半截 mp4，被续跑判据当成已完成。
- 双轨视频的音轨是 `amix` 混出来的，**不是**原音轨。要听单个系统请直接放 wav。
