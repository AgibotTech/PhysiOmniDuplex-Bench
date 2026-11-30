# 通用跑批手册

> **这份文档回答的是「怎么把一批跑起来、跑完、跑对」，不是「为什么这么定口径」。**
> 口径的选择结论在 [`scene.md`](scene.md)，
> 产物清单与故障排查见本文后续小节。
> 各任务的专用操作手册在本目录：`fdb.md` / `perception.md` / `scene.md` / `object_perception.md`。
> 本文是把一次真实全量批（`scene_full_20261126`，7,470 场 × 5 家）踩过的东西固化下来。
>
> 读这份文档的智能体默认**没有上下文**：所有命令都能直接复制执行，路径都相对仓库根。

## 0. 一页纸检查单

```
□ 1. 找用户确认四项（形式 / 口径 / 范围 / 是否并行）—— 不做就跑，违规
□ 2. 环境预检：凭据 / cue 素材 / agibot.checks / pytest
□ 3. 零成本核对：--sut none，两条任务都要过
□ 4. 排除坏素材：--exclude-ids（零成本核对会告诉你是谁）
□ 5. 固定 --batch 与 --start-time，写进启动脚本
□ 6. 起跑（单进程或按家拆进程），日志落 output/_logs/<batch>/
□ 7. 挂监控，只盯「run 结束 / 报错 / 整批完成」
□ 8. 收尾后统计与它自己的产物对账，不要凭日志猜
```

## 1. 跑批前必须找用户确认的四项

`CLAUDE.md` 的硬约定。**任何会真正调用被测系统或裁判（花钱）的跑批，开工前必须先问**，
不因为有默认值就按默认值跑：

| 项 | 要问什么 |
| --- | --- |
| **跑批形式** | `--sut none` 核对标注（零成本）/ 回归集 `--regression-set` / 全量 / 只重判 `--re-evaluate`（perceive / object / scene 同名、语义不同，fdb 没有；见 §17.3） |
| **邀请口径**（仅 `scene`） | `autonomous` / `end_only` / `per_beat`，以及是否两种模式都跑 |
| **被测系统范围** | 单家 / `both`（前两家）/ `all`（五家串行） |
| **是否并行** | 各家限流互不相干，可按「任务 × 家」拆独立进程 |

配套**必须先算清楚的两个数**再问：**总场次**（场 × 口径 × 家）与**估计墙钟**。
用户按这两个数决定跑不跑。

## 2. 环境预检

```bash
cd <仓库根>

# 2.1 凭据：.env 里填好要跑的那几家的密钥（模板见 .env.example，变量表见 README §2）
ls -la .env

# 2.2 模式 2 的 cue 素材（只有 --cue-mode audio 用得到）
ls -la media/prompt_cue/now_your_turn_16k.wav      # 默认 cue
ls -la media/prompt_cue/preset_summary_16k.wav     # 预设指令的末段总结（--summary-cue）

# 2.3 清单与检查（必须 0 error）
python3 -m agibot.catalog export --check
python3 -m agibot.checks

# 2.4 单测（改过代码就必须跑）
python3 -m pytest test/ -q
```

任何一项不绿就**不要起跑**——跑到一半才发现清单不一致，前面的钱白花。

## 3. 零成本核对（`--sut none`）

**这一步不是形式主义。** 它只摊素材、不调模型，能在花钱之前抓出两类致命问题：
素材缺音轨、case 文件与媒体对不上。

```bash
# 场景线：两条任务各跑一次，limit 留空（要覆盖全部素材才会发现坏的那几条）
python3 bench_cli.py scene --task proactive_service --case-spec data/cases/proactive_service \
  --sut none --window autonomous --name smoke_none_proactive

python3 bench_cli.py scene --task social_norm --case-spec data/cases/social_norm \
  --sut none --window autonomous --name smoke_none_social

# 全双工线
python3 bench_cli.py fdb --case-spec data/cases/fdb --sut none --limit 2 --name smoke_none_fdb

# 感知线
python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception --sut none \
  --limit 2 --name smoke_none_perc

# 物品感知线（不走 fdb_case_pack：视频无音轨，输入由它自己造）
python3 bench_cli.py object --sut none --limit 2 --name smoke_none_object
```

**成功标志**：最后一行是 `已生成: …`，且计数等于预期场数（如 `[347/347]`）。

**失败标志**：`FdbCasePackError: <路径> 没有音轨` —— 走第 4 节排除，**不要**去改 `data/cases/`。

## 4. 数据排除（`--exclude-ids`）

数据侧有坏素材或已被取代的旧版 case 时，用 `--exclude-ids` 显式排除，
**不要**为了"让整批跑起来"去删/改 `data/cases/` 或 `media/`。

```bash
--exclude-ids active_social_107
--exclude-ids offensive_reminder_01,personal_respect_01,social_prohibition_01
```

排除结果写进 `run_summary.json` 的 `excluded_ids` / `excluded_count`——
**分母变了要看得见**，"348 场"与"347 场"在报告里不能长得一样。

找旧版 case（示例：`version 0.0.0` 的 15 条）：

```bash
python3 - <<'PY'
import json, pathlib
root = pathlib.Path("data/cases/social_norm")
ids = [p.stem for p in sorted(root.rglob("*.json"))
       if json.loads(p.read_text()).get("version") == "0.0.0"]
print(",".join(ids))
PY
```

## 5. 口径选择（场景线）

**先读 [`scene.md`](scene.md) 的口径表，不要照抄代码默认值**
（`--window` 的默认值是 `per_beat`，那是历史遗留，正式批不能用）。

当前矩阵：

| 任务 | 主批口径 |
| --- | --- |
| C `proactive_service` | 模式 1 `autonomous` + 模式 2 `autonomous --cue-mode audio` |
| D `social_norm` | 模式 1 `autonomous` + 模式 2 `autonomous --cue-mode audio` |
| E `complex_request` | 模式 2 `autonomous --cue-mode audio` |
| F `preset_service` | `autonomous` |

`--cue-mode audio` 会**强制**把窗口改成 `autonomous`（`run.CUE_WINDOW`），
传进来的原值记在 `run_summary.window_requested`。

## 6. 批次命名与续跑锚点（最重要的一条）

**`--batch` 与 `--start-time` 一旦定了就不能改。** 它们是续跑的唯一锚点：
中断后用**完全相同的命令**重跑，已经完成的场次会被跳过，只补没跑完的。

```bash
--batch      scene_full_20261126          # 批次目录：output/<batch>/
--start-time 20261126_0145                # run 目录：output/<batch>/<name>_<start-time>/
--name       m1_proactive_dashscope_omni  # 一次评测里各 run 的唯一名
```

命名建议 `{模式}_{任务}_{家}`，例：`m1_proactive_gpt_realtime`、`m2_social_moss_live`。
**一个 run 一个名字**——同名会续跑进同一个目录。

## 7. 起跑

### 7.1 单进程（简单、慢）

```bash
python3 bench_cli.py scene --task proactive_service --case-spec data/cases/proactive_service \
  --sut all --window autonomous --cue-mode none \
  --batch scene_full_20261126 --start-time 20261126_0145 --name m1_proactive_all
```

`--sut all` = **五家串行**（MOSS 并发上限 = 1，串行是硬约束不是保守选择）。

### 7.2 按家拆进程（推荐）

每家一个进程，各自把「两任务 × 两口径」四个 run 串完。各家限流互不相干，
墙钟约为串行的 1/5。

```bash
LOG=output/_logs/<batch>
mkdir -p "$LOG"
cat > "$LOG/run.sh" <<'SH'
#!/bin/bash
set -u
cd <仓库绝对路径>
BATCH=<batch>; START=<start-time>; LOG=output/_logs/$BATCH
EX_P=<主动服务要排除的 id，没有就留空>
EX_S=<社交规范要排除的 id>

run_one() {   # sut name task cue exclude
  local sut=$1 name=$2 task=$3 cue=$4 ex=$5
  echo "[$(date +%H:%M:%S)] START $name" >> "$LOG/progress.txt"
  python3 bench_cli.py scene --task "$task" --case-spec "data/cases/$task" --sut "$sut" \
    --window autonomous --cue-mode "$cue" --exclude-ids "$ex" \
    --batch "$BATCH" --start-time "$START" --name "$name" >> "$LOG/$sut.log" 2>&1
  echo "[$(date +%H:%M:%S)] END $name rc=$?" >> "$LOG/progress.txt"
}

chain() {
  local sut=$1
  run_one "$sut" "m1_proactive_$sut" proactive_service none "$EX_P"
  run_one "$sut" "m2_proactive_$sut" proactive_service audio "$EX_P"
  run_one "$sut" "m1_social_$sut"    social_norm      none "$EX_S"
  run_one "$sut" "m2_social_$sut"    social_norm      audio "$EX_S"
  echo "DONE $sut $(date +%H:%M:%S)" >> "$LOG/progress.txt"
}

for S in dashscope_omni doubao_duplex moss_live gpt_realtime gemini_live; do
  chain "$S" &
done
wait
echo "ALL DONE $(date +%H:%M:%S)" >> "$LOG/progress.txt"
SH
chmod +x "$LOG/run.sh"
nohup bash "$LOG/run.sh" > "$LOG/launcher.log" 2>&1 &
```

**`--exclude-ids ""`（空串）是合法的**，表示不排除。

**不要按「任务」拆进程去并行同一家**：同一家的限流是共享的，拆了只会互相拖慢，
而且 MOSS 的上限是 1。

### 7.3 另外两条线的并行方式

同样的「按家拆进程」对 `fdb` 与 `perceive` 成立，只是 run 的组成不同：

```bash
# 全双工：每家一个进程，把时机子集串完
for S in dashscope_duplex doubao_duplex moss_live gpt_realtime gemini_live; do
  python3 bench_cli.py fdb --case-spec data/cases/fdb --subset timing \
    --sut $S --batch <batch> --start-time <st> --name fdb_timing_$S &
done

# 感知：每家一个进程
for S in dashscope_omni doubao_duplex moss_live gpt_realtime gemini_live; do
  python3 bench_cli.py perceive --case-spec data/cases/multimodal_perception \
    --sut $S --batch <batch> --start-time <st> --name perc_$S &
done
wait
```

两条线各自的专有开关：

| 线 | 开关 | 说明 |
| --- | --- | --- |
| `fdb` | `--retry-underrun N` | 首跑播放欠载（`max_continuous_s ≥ 0.3 s`）时原地再跑 N 次，首跑留档 `_attempt1/`。默认 0 = 关闭 |
| `fdb` | `--frames` / `--no-frames`、`--fps` | **推帧默认开**（多模全双工）；纯音频对照批必须显式 `--no-frames` 并另起 `--name`。帧率缺省按该家默认（Gemini 1.0、其余 2.0）。**换 fps 会触发重跑** |
| `perceive` | `--re-evaluate` | 不跑 SUT，重算指标（缺产物会列出来而不是补跑）；描述判分会重调裁判，配 `--no-describe` 关掉。四线语义对照见 §17.3 |
| `perceive` | `--case-id` | 点名跑几条，与 `--limit` 二选一 |

### 7.4 两阶段跑批：回复与判分拆开（场景线）

一个 run 内「回复 → 判分」是串行的，判分调的是裁判模型、与被测系统限流互不相干，却会让这一家的
回复链干等。拆成两阶段后被测系统不空闲：

```bash
# 阶段 1：只跑被测系统，--no-judge。每家一条链，四个 run 串行，中间没有判分
python3 bench_cli.py scene --task <task> --sut <sut> ... --no-judge \
  --batch <batch> --start-time <st> --name <run>

# 阶段 2：只判分，--re-evaluate（不重跑被测系统）。与阶段 1 并行，
# 轮询 progress.txt 里的 "REPLY END <run> rc=0"，哪个 run 回复写完就立刻判它
python3 bench_cli.py scene --task <task> --sut <sut> ... --re-evaluate \
  --batch <batch> --start-time <st> --name <run>
```

`--no-judge` 与 `--re-evaluate` 互斥（语义相反，同时给直接报错）。两阶段共用同一组
`--batch / --start-time / --name`，所以阶段 2 判的就是阶段 1 刚写完的那个目录。
旧名 `--re-judge` 不存在、也不留别名，旧脚本里如有要改成 `--re-evaluate`。

**判分速度要按「真调裁判的场次」估，别按总场次估**：沉默场次（`rating: null`）不调裁判、瞬间完成，
会把早期速度灌得很高。按每条十秒量级估（实测一个 136 条真调裁判的 run 约 25 分钟）。模式 2 几乎全开口，一个 run 判完约 1 小时；判分链与回复链并行，整批尾巴约多 1 小时。
`judge()` 是纯串行（没有线程池），裁判限额（30,000 次/分钟）远不是瓶颈；真成了瓶颈再加并发。

**`run_summary.json` 的 `replies` 字段在两阶段下会被阶段 2 覆盖**：阶段 2 整份重写它，
但会保留阶段 1 记下的 `replies.failed`（失败场次清单），标 `preserved_by_re_judge`（这个落盘键名
在开关改名后保留原样，新旧 run 同名）。**早于这个修复判完的 run 若要补齐失败清单**，需按同一口径
（从产物推失败清单，见下）临时写一份补录脚本——现在没有现成脚本。

补录从**产物**推失败清单（摊平清单 − 已落盘回复），不从日志切段——续跑过的日志里 m1 没有摊平清单，
按日志切会整体错位一格。零成本、幂等，回填的记录带 `backfilled_from_artifacts`。

## 8. 监控

进度看 `output/_logs/<batch>/progress.txt`，明细看 `output/_logs/<batch>/<sut>.log`。

```bash
# 各 run 完成了多少（以产物为准，不以日志为准）
python3 - <<'PY'
import pathlib
root = pathlib.Path("output/<batch>")
for d in sorted(root.iterdir()):
    if d.is_dir():
        print(d.name, len(list((d/"002_replies").rglob("run.json"))))
PY
```

挂后台监控时**必须加 `-n 0`**，否则每次重挂都会把文件尾部旧行再报一遍：

```bash
tail -f -n 0 output/_logs/<batch>/progress.txt \
  | grep -E --line-buffered "END m[12]_|DONE |ALL DONE|Traceback|FdbCasePackError|401|403"
```

滤网要**同时覆盖成功与失败**：只盯成功标记的话，进程崩了会静默到超时。

## 9. 暂停与恢复

**暂停**用 `SIGTERM`，不要 `kill -9`——让当前那条 case 正常收尾，不留半成品：

```bash
pkill -TERM -f "output/_logs/<batch>/run.sh"
sleep 2
pkill -TERM -f "bench_cli.py scene"
```

**验证停干净**：`pgrep -fl "bench_cli.py scene"` 无输出。
顺便抽查每个 run 最后一条 case 的 `run.json` 是合法 JSON（`complete: true`）。

**恢复**：原样重跑第 7.2 节的 `nohup bash "$LOG/run.sh"`。
已完成的 run 会在几秒内 `END rc=0` 跳过，只从断点继续。
**`--batch` / `--start-time` / `--name` 必须一字不改。**

## 10. 补跑失败场次

失败的场次**没有产物**，续跑判据就是产物存在，所以补跑会自动只碰缺的那些：

```bash
# 例：只补 gpt 的一个 run
python3 bench_cli.py scene --task proactive_service --sut gpt_realtime \
  --window autonomous --cue-mode none --exclude-ids <同上> \
  --batch <batch> --start-time <start-time> --name m1_proactive_gpt_realtime
```

**注意：重试不是万能的。** 曾有一批 GPT 98 个 case 失败，补跑只补回 93 个，
5 个连续两次都失败（`active_social_74` / `active_social_refusal_16` /
`dangerous_scene_12` / `dangerous_scene_83` / `no_intervention_25`）。
这类要单独查素材，不要无限重试。

## 11. 读产物：**先确认字段名，再统计**

**`run.json` 里没有 `reply_text`**：对着它取文本永远得到 `None`，于是「沉默率 100%」这种假结论
会被写进汇报。

### 场景线

```
output/<batch>/<name>_<start-time>/
  001_cases/<subset>/<case_id>/          # 摊好的样本（input.wav / input.mp4 / annotation.json）
  002_replies/<sut>/<case_id>/
      run.json                # 会话指纹（model / fps / cue_mode / instructions …），**没有回复文本**
      beats.jsonl             # 逐拍：text / diagnostics.spoke / skipped_reason / frame_indices
      cue_window.json         # 模式 2：post_cue_text / pre_cue_text / empty_after_cue / cue_start_s
      session_summary.json    # beat_count / frames_sent / feed_health
      settle.json             # 收口口径与 ended_by
      raw_events.jsonl        # 原始事件（排障用）
  003_judge/<sut>/<case_id>.json  # rating(0–5) / analysis / reply_text / should_intervene / rubric
  _run/run_summary.json           # 批次汇总：fps_by_sut / excluded_ids / window_requested
```

**取回复文本的正确位置**：

| 口径 | 从哪读 | 字段 |
| --- | --- | --- |
| 模式 1（无 cue） | `beats.jsonl` 逐行 | `text`，或 `diagnostics.spoke` 判断有没有开口 |
| 模式 2（有 cue） | `cue_window.json` | `post_cue_text`（判分用的就是这段）、`empty_after_cue` |
| 两种都行 | `003_judge/<sut>/<case_id>.json` | `reply_text`（裁判实际看到的那段） |

### 全双工线

```
001_cases/<subset>/<case_id>/{input.wav,input.mp4,annotation.json,output.wav,run.json}
  run.json: playback{underrun_s,max_continuous_s,episodes} / responses / session / retry
002_metrics/<subset>/<case_id>/<case_id>.json
_run/report.json|report.md
```

### 感知线

```
001_beats/<sut>/<case_id>/turns.jsonl      # 逐回合；续跑判据就是这个文件
```

## 12. 故障速查

| 现象 | 原因 / 处理 |
| --- | --- |
| `FdbCasePackError: … 没有音轨` | 素材只有视频流。用 `--exclude-ids` 排除，**不要改数据** |
| 清单加了参数，CLI 却不生效 | **`agibot/cli/legacy_main.py` 的 handler 是逐个 dest 读的，漏一行就静默用默认值**。加参数必须同步改 handler |
| `--fps` 不生效 / 所有家都 2.0 | 同上；另外 handler 里不能写 `or 2.0`，`None` 是「按该家默认」 |
| `ConnectionResetError` 成簇出现 | 单家短暂网络抖动。补跑即恢复；连续两次失败的 5 类要单独查 |
| omni 报 `1009 Max frame length of 262144 has been exceeded` | **确定性失败，补跑不会好**。网关单个 WebSocket 帧上限 256 KB，推帧 base64 后 ×4/3，原始 JPEG 超过约 **192 KB** 就发不出去。抽帧宽度 1280 时 1080p 真实采集素材（`active_social_51–148`）有 16 条超限。量法：`frames/` 下最大 JPEG 与 192 KB 比；失败的 case 全超、成功的全不超。这类缺口可以选择接受，记在该批 `KNOWN_GAPS.md` |
| 某批全是 `rating: null` | 那是**沉默**，不是 0 分。先确认是不是口径本来就不该开口（如 `no_intervention` 之外的正例） |
| `--sut all` 时某家一节是空的 | 看 `<sut>.log` 尾部；MOSS 并发上限 = 1，必须串行 |
| 续跑把所有场次都重跑 | 会话指纹变了（`model`/`voice`/`instructions`/`fps`/`flush_s` 等），或换了 `--name` |

## 13. 铁律

1. **不做跨类平均**：FDB 不跨子集平均；场景回复不跨 task / 子类 / 厂家求总分。
2. **沉默不是 0 分**（`rating: null`），唯一例外是 `no_intervention` 负例（沉默记满分，规则分）。
3. **别删 `001_cases/`**：重建会改 `input.wav` 哈希，「同一份输入」的前提就没了。
4. **换 SUT 或改提示词要开新 run 目录**：续跑判据是产物存在，会读到旧系统的产物。
5. **两个模式不能直接比**：`proactive_service` 的模式 1 与模式 2 用了**不同的系统提示词**、
   不同的分母、不同的认知负担（边看边说 vs 看完再问）。分行报，不合并、不相减。
6. **报数前先对账**：用产物计数，不要用日志行数猜。

## 14. 换被测系统

`--sut` 决定「怎么拿到模型轨」，判据一行不改。五家的关键差别不是可选项，是协议事实——报告里必须按家分节，不能混成一张表。

### 14.1 全双工时机（`bench_cli.py fdb`）

| `--sut` | 模型 | 有没有 `commit` | 用户插话时 | 收帧 | 备注 |
| --- | --- | --- | --- | --- | --- |
| `dashscope_duplex` | `qwen3.8-omni-flash-realtime`（音色 `Tina`） | 有 | 服务端停，`response.done.status=cancelled` | 是 | 唯一能给出有意义延迟与重叠数的一家 |
| `doubao_duplex` | `1.3.0.0` | 有（服务端自己也判停） | 服务端主动停（约 0.7 s），回 `response.canceled` | 是（≤2 FPS） | 只支持模型号 `1.3.0.0` |
| `moss_live` | `moss-live-1.0` | **没有**（自己判轮次） | 服务端主动停 | 是 | 下行约 1.3 倍速到达，靠写游标对齐 |
| `gpt_realtime` | Azure deployment `GPT-Realtime-2.1`（音色 `marin`） | 有；自主口径用 server VAD | 由 Azure server VAD / 模型决定 | **是**（conversation item，实测；生成窗口内推帧不丢） | 16 kHz 输入在 provider 边界重采样到协议要求的 24 kHz；`--model` 表示 deployment name。协议事实见 [`PROTOCOL_FACTS.md`](../principles/PROTOCOL_FACTS.md) |
| `gemini_live` | `gemini-3.8-live`（Developer API + API key，音色 `Aoede`） | **没有**（也没有 `response.create`） | 服务端判到人声就打断，**不可配** | 收（固定按 1 FPS 处理） | 输入就是 16 kHz，**不重采样**；文本只能读 `outputTranscription`，比 `turnComplete` 晚 0.5–4 s。协议事实见 [`PROTOCOL_FACTS.md`](../principles/PROTOCOL_FACTS.md)（F31 起） |
| `existing` | — | — | — | — | 数据里已有 `output.wav`，零模型调用，用来复现或做判据回归 |
| `none` | — | — | — | — | 只摊素材 |

### 14.2 感知 / 场景回复（`perceive` / `scene`）

`dashscope_omni`（默认）、`doubao_duplex`、`moss_live`、`gpt_realtime`、`gemini_live`；`both` = 前两家，`all` = 五家串行。

**`all` 是串行不是并发**：MOSS 并发上限 = 1，串行是硬约束。

**MOSS 的指标不能与另两家并列**：它没有 `commit`、没有逐拍驱动，一拍有没有数据取决于服务端自己起没起轮。报告里单列一节。

**`scene` 的邀请口径 `--window`**：`per_beat`（代码默认，每拍 commit）、`end_only`（放完整段才给一次）、`autonomous`（任何时刻都不邀请，是否开口完全由服务端 VAD 判定——omni 用 `server_vad`、豆包不 commit、MOSS 本来如此）。三批不能合成一行。

> **默认值不是推荐值。** 选哪个口径、为什么、换了之后怎么读数，见 [`scene.md`](scene.md)。
> 速记：D 社会公约用 `autonomous`；C 主动服务用 `autonomous`（事实基线）+ `end_only`（能力探针）；
> E 复杂会话用模式 2（`--cue-mode audio`，window 强制 `autonomous`）；F 预设指令用 `autonomous`。
> `per_beat` 对有 `commit` 的 SUT 开口率恒为 100%，只能作历史对照。
> 设计与实现细节见 `agibot/workflows/scene_response_bench/` 下的驱动与 `SKILL.md`。

### 14.3 换 SUT 时的旧产物

`output.wav` 的 `run.json` 记着产它的系统。换 `--sut` 后重跑同一目录，会**当场报错**而不是静默跳过——悄悄跳过会让报告头写新系统、数字来自旧系统：

```
RuntimeError: N 个样本已有别的被测系统产出的 output.wav（如 POV_01 ← dashscope_duplex），本次是 doubao_duplex。
```

换 `--name` / `--start-time` 开新目录，或先清掉旧产物。

---

## 15. 花钱的地方

> **跑任何花真钱的批次之前，先找用户确认，把选项摊开让用户选**（本仓库的硬约定，见
> [`AGENTS.md`](../../AGENTS.md) / [`CLAUDE.md`](../../CLAUDE.md)）。至少确认四件事：
> ① 跑批形式（核对 / 回归集 / 全量 / 只重判）；② 邀请口径（`scene` 专有，是否两种都跑）；
> ③ 被测系统范围（单家 / `both` / `all`）；④ **是否多系统并行**（各家限流互不相干，可按「任务 × 家」
> 拆进程并行；MOSS 并发上限 = 1，它的任务必须串行）。
> 零成本的 `--sut none` 核对是默认习惯，但它不能代替这四项确认。

零成本步骤（纯本地文件操作或 ffmpeg）随便重跑；下面这些每次都是真实计费请求：

| 入口 | 花钱的步骤 | 省法 |
| --- | --- | --- |
| `fdb` | 跑 SUT（判据是事件口径，零模型调用） | `--sut none`（只摊平、不跑 SUT）；`--limit N` 只跑前 N 场 |
| `perceive` | 跑 SUT、说话人描述判分（每对一次裁判调用） | `--sut none`（只出真值）、`--no-describe`、`--re-evaluate`（重算已有指标；描述判分会重调裁判，配 `--no-describe` 才不花钱） |
| `scene` | 跑 SUT、裁判打分 | `--sut none`、`--re-evaluate`（只补判口径已变的场次，不重跑 SUT）、`--regression-set <名>`（只跑一批固定 case，名单在 `data/regression_sets/`） |
| `object` | 跑 SUT（**不调裁判**：IoU 是纯计算） | `--sut none`（只出真值）、`--re-evaluate`（重算 IoU，零模型调用）、`--case-id`（点名几条） |

几条省钱的习惯：

- **先 `--sut none --limit 2` 核对素材与标注**，确认无误再放量。
- **判据改了用 `--re-evaluate`**，不要重跑模型（fdb 没有这个开关，见 §17.3）。只想重判一部分场次时，把那几份 `003_judge/<sut>/<case>.json` 挪走（不要删，留作对照），再用同一组 `--batch --name --start-time` 重跑：已有回复跳过、只补判缺的。
- **改了 prompt / 驱动之后先跑回归集**（`--regression-set scene_sampled_20261124_proactive`，127 场），不要直接跑全量。
- **各家限流互不相干，可以按「任务 × 家」拆成独立进程并行**（`--sut` 给单家、`--name` 各不相同）；只有 MOSS 并发上限 = 1，它的几个任务要串成一条链。Gemini 的并发上限本仓库还没实测，先按串行跑。
- **别删 `001_cases/`**。样本目录一旦重建，`input.wav` 的哈希就变了，「同一份输入」这个前提没了，跨批对照也就失效了。

### 15.1 裁判模型：换法、固定参数与「哪些分数能横比」

场景回复裁判（`scene_response_judge`）、说话人描述裁判（`speaker_description_judge`）与预设指令
门控（`preset_branch_gate`）都用 `openai/gpt-oss-120b`，由各自的 `data/configs/capabilities/<能力>.json`
写 `"provider": "gpt_oss"` 决定（客户端在 `agibot/providers/gpt_oss/`，直连、不走环境代理）。固定推理参数为
`temperature=0`、`top_p=1`、`max_tokens=4096`、`seed=42`，支持时按 JSON Schema 约束输出；
`reasoning_effort` 可按能力配置（`low` / `medium` / `high`，默认 `medium`，写在
`data/configs/capabilities/<能力>.json` 的 `reasoning_effort`）。除 `max_tokens`（探针）
与实例级 `reasoning_effort` 外，调用方改固定参数会直接报错，不会静默采用。

读数纪律：

- 每条判分产物都记 `judged_by`（模型 id）。**跨模型、跨参数版本的分数不可横比**——报告按
  `rubric` 分组，不会替你按裁判分开；换裁判必须开新 run，旧分数按 `judged_by` 筛。
- `preferred_models` 里**不要混两家**：候选列表里第一个可用者会被选中，同一批里出现两个
  裁判时分数就不可比了，而报告里只会多出一列 `judged_by` 的差异。
- 地址/密钥/超时在 `.env` 的 `GPT_OSS_BASE_URL` / `GPT_OSS_API_KEY` / `GPT_OSS_TIMEOUT`。

---

## 16. 常见故障

### `MediaToolError: 需要 ffmpeg 但未安装`

`ffmpeg` / `ffprobe` 必须在 PATH 上。本仓库不负责安装，也不降级：

```bash
brew install ffmpeg          # macOS
ffmpeg -version | head -1
```

### `ValueError: 缺少配置 XX_API_KEY（…）：请在 …/.env.example 中填写`

工程根没有 `.env`，读到的是密钥为空的 `.env.example`。`cp .env.example .env` 后填上要跑的那几家的
密钥。只跑一家时，缺另外几家不影响——但**别用 `--sut all`**。

### `ValueError: 缺少配置 XX（…）：请在 …/.env 中填写`

`.env` 里这一项缺行、为空或仍是 `<...>` 占位符。公开端点的值见 `.env.example`，非公开地址向维护者索取；变量表见 README §2。

### `FdbCasePackError: 素材不存在：media/video_capture_formal/DQ-001__….mp4`

（`media/` 的目录名没变——case 里的 `media.video` 仍指向 `media/video_capture_formal/`；
变的是 `data/cases/fdb/` 下的组织方式。）

素材没放回来。按 `media/MANIFEST.md` 补齐后校验：

```bash
cd media && shasum -a 256 -c MANIFEST.sha256
```

### `FdbCasePackError: XXX 没有音轨`

`fdb_case_pack` 需要音轨才能抽 16 kHz 单声道 wav。纯画面素材不能直接进这条线。

### 报告只印事件指标

FDB 的事件指标口径见 [`fdb_metrics.md`](../reference/fdb_metrics.md)。

### `--sut all` 时 MOSS 一节是空的

MOSS 并发上限 = 1，且它没有逐拍驱动。看报告里 MOSS 的分节说明；两家的数字不能并列。

### 回复停在半句 / `settle.json` 里 `ended_by: "cap"`

素材放完后，`settle()` 会等到这一轮说完再收（硬上限 30 s）：

- `ended_by: "turn_end"`：正常。
- `ended_by: "cap"`：撞了 30 s 上限，这一轮一直没等到结束事件。看同目录 `raw_events.jsonl` 的最后几条：还在推音频 / 转写就是真的说了 30 s 以上；什么都没有就是连接异常。
- `ended_by: "fixed_window"`：多段 session 的**段间**收尾，固定 3 s、不等说完——属设计内（不改变打断），没说完的部分在下一段继续收到。
- 没有 `window` 字段的产物是旧口径：那时收尾固定 3 s，MOSS 的长回复会被截在半句（`settle_policy` 缺失即旧口径）。

### fdb 前缀切片的模型轨比输入长

`clip_policy=prefix` 的 case（`video_capture` 子集）事件就在片尾，跑 SUT 时会**等这一轮说完、保留尾巴**，不裁到输入长度。
看 `001_cases/<subset>/<id>/run.json`：`tail = {policy, tail_s, ended_by, open_turns_at_close}`，`session.tail_policy`
是 `turn_end(...)`；其余 case 是 `input_length`（FDB 口径）。两种口径的出声率不能合成一行。

### 场景回复里某一批全是 `rating: null`

`skipped_reason` 会说是哪一种：

- `no_reply`：模型没说话。这是**有效结果**，不进均值分母；
- 其它：看 `settle.json` / `run.json`，多半是推流或收口的问题。

### 画面类结果异常（`frames_sent=0`）

`run.json` 里 `frames_sent` 是实际推上去的帧数；`frames_deferred` **恒 0**——五家都按名义素材时刻正常推帧，不做生成窗口压制（官方文档只说明图片进图像缓冲区、随 `input_audio_buffer.commit` 提交）。`frames_sent=0` 表示「这次关了 `--no-frames`，或这条样本没有 `input.mp4`」。**`--frames` 默认开**（测的是多模全双工），纯音频对照批要显式写 `--no-frames`。

---

## 17. 续跑

### 17.1 接上中断的运行

`--batch` + `--name` + `--start-time` 三个值一样就命中同一个目录；判据是「产物已存在」。
**暂停/恢复的完整做法（含 `SIGTERM`、验证停干净、补跑失败场次）见
本文 §9–§10。**

**一次评测的所有 run 都该给 `--batch`**：平铺在 `output/` 根下会与别的批次混在一起，
事后分不清哪个属于哪一次。批次命名规则见本文「批次命名」一节。

### 17.2 什么时候会自动重算

| 情形 | 行为 |
| --- | --- |
| 主产物已在、代码身份一致、输入不比它新 | 跳过 |
| 判据代码改过（该 scope 目录里任一 `.py` 变了） | 自动重算 |
| 输入文件比产物新 | 自动重算 |
| 中途断掉的场次 | 整场重跑（场景回复 / 感知不做逐拍续跑） |
| 换了 `--sut` | 报错，不静默复用 |

### 17.3 什么时候要显式重算

阈值、分母口径、诊断项变了 → `--re-evaluate`。代码身份只认「文件变没变」，认不出「口径变了」。

perceive / object / scene 三条线的开关同名（旧名 `--re-judge` 已删），但语义按线不同；fdb 没有这个开关：

| 线 | `--re-evaluate` 做什么 | 花不花钱 |
| --- | --- | --- |
| `fdb` | **没有这个开关**。每条 `002_metrics` 记了判据代码身份 `_code_hash`；判据代码改过（阈值也在代码里）、`run.json` / `annotation.json` 比指标新、或 `status` 不是 `measured`，同目录续跑就自动重算。要强制重算某几场，把对应 `002_metrics/<subset>/<id>.json` 挪走再续跑 | 否 |
| `perceive` | 不跑 SUT，整批强制重算 `002_metrics`（含配对）；缺产物的场次只列出、不补跑 | 规则指标否；说话人描述判分会重调裁判（`--no-describe` 关掉） |
| `object` | 不跑 SUT，整批强制重算 IoU（`object_box_eval`） | 否 |
| `scene` | 不跑 SUT、不重摊素材，**只补判口径已变**（细则版本 / cue 切分 / 判分对象）或缺判定的场次；已是当前口径的不重判 | **是**（裁判调用） |

---

## 18. 报告怎么看

报告落在 `output/<run>/_run/{report.md,report.json}`。run 挂在批次下（`--batch`）时，各线还会自动刷新
`<批次>/_reports/<LINE>_REPORT.{md,json}`（`SCENE` / `PROACTIVE` / `SOCIAL_NORM` / `COMPLEX` /
`TRANSLATION` / `FDB` / `PERCEPTION` / `OBJECT`），json 顶层带 `report_version`；重出入口都在包内
（`python3 -m …`），多目标重出不给 `--out` 且会落到 `output/` 根目录时直接报错。落点与入口全表见
本文「批次命名」一节。

run 报告开头固定写三样：

1. **被测系统的会话配置**（model / voice / 指令 sha256 / VAD 参数）——同一批音频换一个 voice 或改一句 prompt，行为就变了，不记这些就没法判断「是系统变好了还是 prompt 换了」；
2. **判据代码身份**（`git:<sha>` + 载入代码的聚合哈希）——它证的是**同一性**，不是等价性：改一行注释同样会让它变；
3. **单次测量不可跨系统相减**的声明。

场景回复的报告顶部还有一行 `instructions_sha256` 三家并列：不一致时直接告警「本批不可横向比较」。

---

## 19. 从零复现一次

前两步（装环境、校素材）只做一次；第 3 步之后的**完整跑批流程**（四项确认、零成本核对、
并行启动、监控、续跑、补跑）见 本文。

```bash
# 0. 环境
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ffmpeg -version | head -1

# 1. 凭据（只放你要跑的那家）
ls config/

# 2. 素材
(cd media && shasum -a 256 -c MANIFEST.sha256)
```

### 19.1 真跑

```bash
python3 bench_cli.py fdb --case-spec data/cases/fdb \
        --sut dashscope_duplex --fps 2
```
