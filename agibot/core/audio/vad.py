"""能量 VAD：把一条音频切成"有人在说话"的区间。

**为什么自己写而不是装 webrtcvad / silero**：本仓库的运行环境只有 `requests` 与
`websockets`（见 `requirements.txt`），没有 numpy/scipy/torch；Python 3.13 又移除了
`audioop`。FDB 指标里"用户说完的那一刻""模型有没有在说话"这两件事只要求**边界准确**，
不要求语音/非语音分类的语义精度——一套基于短时能量 + 自适应底噪的门限就够了，且是纯
确定性计算，同输入逐字节同输出。

**口径来自 Full-Duplex-Bench 的实测教训**（`vad_utils.py` 顶部注释）：ASR 词级时间戳的
**末词会被拖进静音**（实测 `'here.'` 的 t1 从 34.16 被拉到 41.20），拿它当"用户说完"会算出
假重叠。所以边界一律由这里的发声区间决定，词级时间戳只用来数词，不用来定边界。

**门限是相对的**：`floor_db + margin_db`，floor 取帧能量的低分位。绝对门限在 FDB 的
Candor / ICC / 合成三套素材之间不可用（它们的录音电平差十几个 dB），而相对门限对每一段
素材都给出同一套判据——与 `agibot/core/audio/measure.py` 里"参照不同、判据相同"是同一条
设计。
"""

from array import array

DEFAULT_FRAME_MS = 30
DEFAULT_MARGIN_DB = 12.0
DEFAULT_MERGE_GAP = 0.6
DEFAULT_MIN_SPAN = 0.15
#: 底噪分位。取 10% 而不是最小值：单个数字静音帧会把底噪拉到 -120 dBFS，门限随之失效。
DEFAULT_FLOOR_PERCENTILE = 0.10
#: 绝对下限（dBFS）：整段能量都低于它时直接判"没有语音"。
#:
#: **这一条不是可有可无的保护**（实测踩到）：数字静音整段 -inf，相对门限跟着沉到 -120，
#: 于是"能量 ≥ 门限"处处成立，静音被切成一段"发声"。真实录音的底噪远高于 -60 dBFS，
#: 所以这个下限不会误伤素材，只挡住"根本没有信号"的输入。
ABSOLUTE_SILENCE_DB = -60.0


def _frame_db(samples, frame_samples):
    """逐帧 RMS → dBFS 列表。与 `measure.rms_dbfs` 同一套数，但这里要整条序列。"""
    import math

    out = []
    total = len(samples)
    for start in range(0, total - frame_samples + 1, frame_samples):
        block = samples[start:start + frame_samples]
        # 用整数累加再开方：array('h') 的元素是 Python int，逐元素平方是纯 Python 里最快的写法
        acc = 0
        for value in block:
            acc += value * value
        rms = math.sqrt(acc / frame_samples) if frame_samples else 0.0
        out.append(-120.0 if rms <= 0 else max(-120.0, 20.0 * math.log10(rms / 32768.0)))
    return out


def _percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[index]


def merge_spans(raw, merge_gap, *, min_span=DEFAULT_MIN_SPAN):
    """把逐帧活动区间按 `merge_gap` 合并、丢掉过短的段。

    单独抽出来是为了**敏感性分析**：同一份音频只算一次逐帧活动（`speech_spans` 的前半段），
    之后在几个 `merge_gap` 下各合并一次——`speech_spans` 每次都从头解一遍能量，
    跑四档就得付四倍代价，而这个函数让「只改合并间隙」这件事变成纯列表运算。

    `start - 上一段末尾 <= merge_gap` 即合并：正好等于间隙也算同一段（与 `speech_spans`
    原实现一致）。实测这一条边界会改变结论——0.5 s 的换气停顿在 `merge_gap=0.5` 下是同一段、
    在 0.49 下被切成两段，所以敏感性必须扫到跨过样本实际停顿长度的档位。
    """
    merged = []
    for start, end in raw:
        if merged and start - merged[-1][1] <= merge_gap:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return [(round(s, 3), round(e, 3)) for s, e in merged if e - s >= min_span]


def active_runs(samples, sample_rate, *, frame_ms=DEFAULT_FRAME_MS, floor_db=None,
                margin_db=DEFAULT_MARGIN_DB):
    """逐帧门限判出的**未合并**活动区间 `[(start_s, end_s), ...]`。

    与 `speech_spans` 共享全部前处理（逐帧能量、相对门限、绝对静音下限），只在最后一步分开：
    这里返回原始区间，调用方自己决定怎么合并。
    """
    frame_samples = max(int(sample_rate * frame_ms / 1000.0), 1)
    levels = _frame_db(samples, frame_samples)
    if not levels:
        return []
    if floor_db is None:
        floor = _percentile(levels, DEFAULT_FLOOR_PERCENTILE)
        ceiling = max(levels)
        if ceiling < ABSOLUTE_SILENCE_DB:
            return []
        threshold = min(floor + margin_db, ceiling)
    else:
        threshold = float(floor_db)

    raw = []
    run_start = None
    for index, level in enumerate(levels):
        active = level >= threshold
        if active and run_start is None:
            run_start = index
        elif not active and run_start is not None:
            raw.append((run_start * frame_ms / 1000.0, index * frame_ms / 1000.0))
            run_start = None
    if run_start is not None:
        raw.append((run_start * frame_ms / 1000.0, len(levels) * frame_ms / 1000.0))
    return raw


def speech_spans(samples, sample_rate, *, frame_ms=DEFAULT_FRAME_MS, floor_db=None,
                 margin_db=DEFAULT_MARGIN_DB, merge_gap=DEFAULT_MERGE_GAP,
                 min_span=DEFAULT_MIN_SPAN):
    """能量高于门限的连续区间，`[(start_s, end_s), ...]`，按时间升序。

    `samples` 是 `array('h')` 或任何 int16 序列；`sample_rate` 是它的采样率（不做重采样——
    调用方负责先转成单一采样率，见 `agibot/core/media/ffmpeg.decode_pcm16`）。

    四步：逐帧能量 → 相对门限 → 合并相邻（间隔 ≤ `merge_gap`）→ 丢弃过短（< `min_span`）。
    `merge_gap` 默认 0.6 s 与 FDB `get_timing.py` 的 `USER_MERGE_GAP` 同值：人说话中间的
    换气停顿不该被切成两段，否则"用户说完"会被提前好几个词。
    """
    raw = active_runs(samples, sample_rate, frame_ms=frame_ms, floor_db=floor_db,
                      margin_db=margin_db)
    return merge_spans(raw, merge_gap, min_span=min_span)


def overlaps(a_spans, b_spans, *, min_seconds=0.0):
    """两组区间的交集，`[[start, end], ...]`。`min_seconds` 用来滤掉擦边（默认保留全部）。"""
    result = []
    for a_start, a_end in a_spans:
        for b_start, b_end in b_spans:
            start, end = max(a_start, b_start), min(a_end, b_end)
            if end - start > min_seconds:
                result.append([round(start, 3), round(end, 3)])
    return sorted(result)


def response_gaps(user_spans, model_spans, *, max_gap=None):
    """用户每段说完 → 模型下一次开口的间隔（FDB `get_timing.py` 的 `latency_resp_list`）。

    同一"下一次开口"时刻只保留最短的那个间隔（起点最晚的用户段），与 FDB 实现同口径——
    否则用户连续两段短句会生成两条重复的"响应延迟"。
    """
    model_starts = [start for start, _ in model_spans]
    best = {}
    for _, user_end in user_spans:
        nxt = next((start for start in model_starts if start > user_end), None)
        if nxt is None:
            continue
        gap = nxt - user_end
        if max_gap is not None and gap > max_gap:
            continue
        key = round(nxt, 3)
        candidate = [round(user_end, 3), round(nxt, 3)]
        if key not in best or candidate[0] > best[key][0]:
            best[key] = candidate
    return sorted(best.values(), key=lambda pair: pair[1])


def load_pcm16(path):
    """读一个 s16le 单声道 PCM 文件成 `array('h')`（`agibot/core/media/ffmpeg.decode_pcm16` 的产物）。"""
    samples = array("h")
    samples.frombytes(path.read_bytes() if hasattr(path, "read_bytes") else open(path, "rb").read())
    return samples
