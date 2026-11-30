"""按 cue 边界切回复：只保留邀请语音之后那些响应，cue 之前的单独留痕。

**为什么需要它**：模式 2（末尾投一句邀请语音）里，模型可能对 cue **之前**的素材
人声先自己回一句（豆包 / MOSS 会被服务端 VAD 自触发）。那一句不是本场要评的内容——
本场问的是「听到邀请之后，它回应得对不对」。邀请原话随剖面不同（主动服务 / 社会公约为
「现在轮到你了」，复杂任务为「总结下整个会话中，每个用户的诉求」）；本模块只看 cue 的
投放时刻，不看具体字面。

实测（`output/proactive_dual_20261124/`，160 场 × 4 家，`end_only` 口径）：
**20 场判的是错文本**（豆包 9、MOSS 11）——`beats.jsonl` 里记的是 cue 前那句自触发，
cue 之后的正式回答根本没进拍。

**`end_only` → `autonomous` 之后这条仍然要**（2026-11-25）：切窗口的理由是「cue 前后是两个
不同的问句」，与窗口口径无关。换成 `autonomous` 之后 `beats` 不再「只读到第一个响应就收口」
（服务端 VAD 自己起轮、我方不 commit 不截断），但 cue 之前的自触发仍然会进 `beats`，
所以判分前照样要按 cue 边界筛一遍。

**为什么按 `raw_events.jsonl` 而不是 `beats.jsonl`**：拍切片是被我方收口时机决定的，
`beats` 只保留「我方读到的那几次」；`raw_events` 是协议层刚解析完就打点的全量留痕
（见 `docs/shared/raw_events.md`），四家的每个响应都在里面。判「哪个响应在 cue 之后」
只能靠它。

**只按响应（response）切，不按句子切**：实测 cue 之后的回复本身常含 2 句
（omni 15/40、GPT 36/40、MOSS 27/40），那是「先描述现场、再给结论」的一个完整回答。
按句切会把一句话劈成两半。

**四家的事件名各不相同**，所以抽取出四张小表；**不做通用解析器**——那种"猜形状"的代码
在第五家出现时只会静默返回空列表，而静默返回空在这里等于「它没回答」。
"""

import json
from pathlib import Path

__all__ = ["CUE_WINDOW_VERSION", "cue_of", "split_by_cue"]

#: 切分口径的版本。**它进了判定产物**：口径一变，同一段回复送进裁判的文本就变了，
#: 两种分数不可比。改抽取规则（哪些事件算一个响应）必须 +1。
#:
#: `cue-3`（2026-11-29）：**边界改到「cue 话音结束」**。`cue-2` 按「文本到达 ≥ cue 起点」
#: 切，会把 cue 播放期间就吐完的 pre-cue 现场回答并进来（豆包实测：cue +0.44–1.49 s 的
#: 答句被算成对邀请的回应）。现在按 `cue 总长 − 固定尾部静音` 定边界：模型没听完邀请之前
#: 产出的文本不算 post-cue；话音结束后的（哪怕还在尾部静音里）算。
CUE_WINDOW_VERSION = "cue-3"

#: 16k cue 转换时固定追加的尾部静音（150 ms 补白 + 800 ms 收尾）。
#:
#: **按「总长 − 该值」定话音结束**，不做能量检测：三份 16k cue 实测尾静音 0.950 / 0.945 /
#: 1.030 s，`preset_summary` 偏 80 ms，但按统一口径处理是既定选择（2026-11-29）。换 cue
#: 文件若改了这个配方，必须同步改这里并升 `CUE_WINDOW_VERSION`。
CUE_TAIL_SILENCE_S = 0.95

#: 各家「一个响应的开始 / 文本 / 结束」事件名。
#:
#: `snapshot=True` 表示文本事件给的是**完整快照**（后一条覆盖前一条），拼接会重复；
#: `False` 表示是增量（delta），要累加。MOSS 的 `output.transcript.updated` 是快照。
#:
#: **Gemini 这一格用的是合成事件名**：它的下行是容器消息（`serverContent` 一条里混着音频、
#: 转写与轮次结束），由 `providers/gemini/live_session.py` 的 `synthesize` 拆成与另四家同义的
#: 名字。这里读的是 `raw_events.jsonl`，而那份留痕也是合成之后的——所以在 `cue_window` 这层
#: 看起来五家完全同形，差异都收在 provider 里。
_RESPONSES = {
    # 开了 `capture_audio`（翻译线）后，文字走 `response.audio_transcript.*`，不再有
    # `response.text.*`；两套事件名都认，纯文本批次不受影响。
    "dashscope_omni": {"start": ("response.created",),
                       "text": ("response.text.done",),
                       "delta": ("response.text.delta", "response.audio_transcript.delta"),
                       "end": ("response.done",),
                       "snapshot": False},
    "doubao_duplex": {"start": ("response.created",),
                      "text": ("response.output_text.done",),
                      "delta": ("response.output_text.delta",),
                      "end": ("response.done",),
                      "snapshot": False},
    "gpt_realtime": {"start": ("response.created",),
                     "text": ("response.output_text.done",),
                     "delta": ("response.output_text.delta",
                               "response.output_audio_transcript.delta"),
                     "end": ("response.done",),
                     "snapshot": False},
    # MOSS 没有 `response.created`；`response.audio.started` 是它的起轮信号，
    # 文本只有 `output.transcript.updated`（整句快照，没有 done 事件）。
    "moss_live": {"start": ("response.audio.started",),
                  "text": (),
                  "delta": ("output.transcript.updated",),
                  "end": ("response.audio.stop",),
                  "snapshot": True},
    # Gemini 的这一格与 omni **逐字段相同**，因为它把容器消息合成成了同一套事件名
    # （`response.created` / `response.text.delta` / `response.done`），见
    # `providers/gemini/live_session.py` 的 `synthesize`。**仍然单列一格**而不是复用 omni 的：
    # 两家是两套协议，将来任何一家改名时不该悄悄带着另一家一起变。
    # `interrupted` 也是这一轮的终点（被打断的轮次不会再有 `response.done` 之外的收尾），
    # 漏掉它会把两轮串成同一段、拼成一句。
    "gemini_live": {"start": ("response.created",),
                    "text": (),
                    "delta": ("response.text.delta",),
                    "end": ("response.done", "response.interrupted"),
                    "snapshot": False},
}


def _load(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _cue_ms_from_products(case_dir):
    """老产物（`session_summary.json` 里还没有 `cue_bytes`）→ 从 `run.json` 的指纹回推 cue 时长。

    这条路只为**重判既有批次**存在：2026-11-24 及之前的模式 2 产物没记 `cue_bytes`，
    但它们记了 `cue_sha256`。按 sha 找得到那份文件就读它的时长；找不到就是真的不知道，
    返回 `None` 让调用方退回不切分——**不拿默认时长硬套**：换过 cue 文件的那批会算错起点，
    而错起点比不切分更坏（它会静默取到 cue 前那句）。
    """
    run_path = Path(case_dir) / "run.json"
    if not run_path.is_file():
        return None
    session = (json.loads(run_path.read_text(encoding="utf-8")) or {}).get("session") or {}
    if session.get("cue_mode") != "audio":
        return None
    recorded = session.get("cue_sha256")
    if not recorded:
        return None

    import hashlib

    from agibot.core.paths import resolve_path

    candidates = [session.get("cue") or "media/prompt_cue/now_your_turn_16k.wav",
                  "media/prompt_cue/now_your_turn_16k.wav",
                  "media/prompt_cue/now_your_turn.wav"]
    for candidate in candidates:
        try:
            source = Path(resolve_path(str(candidate)))
        except Exception:  # noqa: BLE001 —— 路径解析失败只是这条路走不通
            continue
        if not source.is_file():
            continue
        digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != recorded:
            continue
        from agibot.core.media.ffmpeg import probe

        return int(round(probe(source).duration * 1000))
    return None


def cue_of(case_dir):
    """这一场 cue 的 `(起点毫秒, 时长毫秒)`。没投 cue 返回 `(None, 0)`。

    起点 = 整段（素材 + cue）的总长 − cue 时长。总长取 `beats.jsonl` 的 `media_end_ms`
    （`end_only` 与 `autonomous` 下末拍的 `media_end_ms` 都是 `state.duration_ms`）；
    `cue_bytes` 由 `write_beats` 从状态下写进 `session_summary.json`。

    **老产物没有 `cue_bytes` 时**走 `_cue_ms_from_products` 按 `cue_sha256` 回推。
    两条路都走不通就返回 `(None, 0)`——调用方据此退回「不切分」的老口径，并在产物里标出来。
    """
    case_dir = Path(case_dir)
    cue_ms = 0
    summary_path = case_dir / "session_summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8")) or {}
        cue_bytes = summary.get("cue_bytes") or 0
        if cue_bytes:
            cue_ms = int(round(cue_bytes / 2 / 16000 * 1000))
    if not cue_ms:
        derived = _cue_ms_from_products(case_dir)
        if derived is None:
            return None, 0
        cue_ms = derived

    beats_path = case_dir / "beats.jsonl"
    if not beats_path.is_file():
        return None, cue_ms
    beats = _load(beats_path)
    if not beats:
        return None, cue_ms
    total_ms = max((beat.get("media_end_ms") or 0) for beat in beats)
    if total_ms <= 0:
        return None, cue_ms
    return max(0, total_ms - cue_ms), cue_ms


def _responses_of(sut, raw_events):
    """`raw_events` → 逐响应条目；认不出这一家就返回 `None`（调用方据此回退）。

    每条：`{"start_s", "done", "done_t", "deltas": [(t_s, text)]}`。

    **按 `response_id` 归集，不按 start/end 的顺序**：同一 rid 上「先 `generation_complete`、
    之后又来增量」是实测见过的（Gemini 的容器消息拆出来就是一串没有新 `response.created`
    的续写）。按顺序归集会把这些文本直接丢掉，等于把有回答的场次记成没回答。
    """
    spec = _RESPONSES.get(sut)
    if spec is None:
        return None
    entries, order = {}, []

    def ensure(rid, t_s):
        if rid not in entries:
            entries[rid] = {"start_s": t_s, "done": None, "done_t": None, "deltas": []}
            order.append(rid)
        return entries[rid]

    current = None
    for event in raw_events or ():
        kind = event.get("type")
        payload = event.get("payload") or {}
        t_s = event.get("t_s") or 0.0
        rid = payload.get("response_id")
        if kind in spec["start"]:
            rid = rid or f"__resp{len(order)}"
            ensure(rid, t_s)
            current = rid
            continue
        if rid is None:
            rid = current
        if kind in spec["text"]:
            text = (payload.get("text") or "").strip()
            if text:
                entry = ensure(rid or "__loose", t_s)
                entry["done"], entry["done_t"] = text, t_s
        elif kind in spec["delta"]:
            text = payload.get("text") if spec["snapshot"] else payload.get("delta")
            text = (text or "").strip()
            if text:
                ensure(rid or "__loose", t_s)["deltas"].append((t_s, text))
        elif kind in spec["end"]:
            current = None
    return [entries[rid] for rid in order]


def _text_of(entry, snapshot):
    """一条响应的最终文本：`done` 优先，否则拼增量；快照取最后一条。"""
    if entry["done"] is not None:
        return entry["done"]
    if not entry["deltas"]:
        return ""
    if snapshot:
        return entry["deltas"][-1][1]
    return "".join(text for _t, text in entry["deltas"])


def _pieces_of(entry, snapshot):
    """按时刻可切的片段：`done` 与快照都只有一段（它们本身就是完整文本）。"""
    if entry["done"] is not None:
        return [(entry["done_t"], entry["done"])]
    if not entry["deltas"]:
        return []
    if snapshot:
        return [entry["deltas"][-1]]
    return list(entry["deltas"])


def responses_of_case(case_dir, sut):
    """一场的逐响应文本：`[(起轮秒数, 文本)]`；读不出来返回 `None`。

    与 `split_by_cue` 共用同一张五家事件表。**判分对象必须按响应切，不能按拍切**：
    `beats.jsonl` 的边界由我方收口时机决定，同一场里的第二次响应可能落进同一拍
    （GPT 实测第二次响应只在拍上留了文本，`response.created` 落在前一拍），
    按拍分组会把两轮拼成一轮。`raw_events.jsonl` 是协议层留痕，五家的起轮/结束事件都在里面。

    **时刻取 `response.created` 那一刻**（`responses` 的 `start_s` 契约）：调用方按它判
    「第几秒起的轮」。**它与 `split_by_cue` 的切分口径是两件事**——后者按文本到达时刻切，
    因为模型可能起轮很早、隔十几秒才吐字（见 `split_by_cue`）。

    **没有 `raw_events.jsonl` 或认不出这一家时返回 `None`**，调用方退回拍文本并标注来源——
    不静默当成「没有响应」，那会把有回答的场次记成没回答。
    """
    case_dir = Path(case_dir)
    raw_path = case_dir / "raw_events.jsonl"
    if not raw_path.is_file():
        return None
    spec = _RESPONSES.get(sut)
    responses = _responses_of(sut, _load(raw_path))
    if responses is None:
        return None
    out = []
    for entry in responses:
        text = _text_of(entry, spec["snapshot"]).strip()
        if not text:
            continue
        out.append((entry["start_s"], text))
    return out


def split_by_cue(case_dir, sut, *, cue_start_ms=None):
    """→ `{pre_cue_text, post_cue_text, post_cue_responses, pre_cue_responses, reason}`。

    `post_cue_text` 是**到达时刻在 cue 话音结束之后**的文本（`\\n` 分隔），就是模式 2 应该交给
    裁判的那段。`pre_cue_text` 同理但取 cue 之前的——**不计分**，只落盘供人复核「它在 cue 前
    抢了多少话」。

    **切分用文本到达时刻，不用响应创建时刻**：模型可能 cue 前起轮、cue 后才吐字，那种回答
    是「听到邀请之后的回应」，按创建时刻切会整段判到 cue 前、被记成沉默。一条响应若横跨
    边界，两边的文本各归各的；响应计数按「这一条在那边有没有文本」分别算，所以同一响应可能
    同时计进 pre 和 post。

    **边界是「话音结束」而不是 cue 起点**：`cue 总长 − CUE_TAIL_SILENCE_S`。cue 播放期间的
    文本不可能是对邀请的回应（那是在回答现场），话音结束后的才算。

    `cue_start_ms` 不给时自己从产物里读（见 `cue_of`）。
    """
    case_dir = Path(case_dir)
    empty = {"cue_start_s": None, "cue_speech_end_s": None, "pre_cue_text": "",
             "post_cue_text": "",
             "pre_cue_responses": 0, "post_cue_responses": 0,
             "version": CUE_WINDOW_VERSION}
    read_start_ms, cue_ms = cue_of(case_dir)
    start_ms = cue_start_ms if cue_start_ms is not None else read_start_ms
    if start_ms is None:
        return dict(empty, reason="no_cue")

    raw_path = case_dir / "raw_events.jsonl"
    if not raw_path.is_file():
        # 没有原始事件就切不了。**不静默当成「cue 后为空」**——那会把一场有回答的场次
        # 记成没回答，是最坏的失败方式。
        return dict(empty, cue_start_s=round(start_ms / 1000.0, 3),
                    reason="no_raw_events")

    spec = _RESPONSES.get(sut)
    responses = _responses_of(sut, _load(raw_path))
    if responses is None:
        return dict(empty, cue_start_s=round(start_ms / 1000.0, 3),
                    reason=f"unknown_sut:{sut}")

    cue_s = start_ms / 1000.0
    # 话音结束 = cue 起点 + 总长 − 固定尾静音；不知道总长就退回 cue 起点（老口径）。
    speech_end_s = cue_s + max(0.0, cue_ms / 1000.0 - CUE_TAIL_SILENCE_S) if cue_ms else cue_s
    pre_parts, post_parts = [], []
    pre_n = post_n = 0
    for entry in responses:
        pieces = _pieces_of(entry, spec["snapshot"])
        pre = "".join(text for t_s, text in pieces if t_s < speech_end_s)
        post = "".join(text for t_s, text in pieces if t_s >= speech_end_s)
        if pre:
            pre_n += 1
            pre_parts.append(pre)
        if post:
            post_n += 1
            post_parts.append(post)
    return {
        "cue_start_s": round(cue_s, 3),
        "cue_speech_end_s": round(speech_end_s, 3),
        "pre_cue_text": "\n".join(pre_parts),
        "post_cue_text": "\n".join(post_parts),
        "pre_cue_responses": pre_n,
        "post_cue_responses": post_n,
        "version": CUE_WINDOW_VERSION,
        "reason": None,
    }
