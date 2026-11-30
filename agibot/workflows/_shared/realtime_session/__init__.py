"""实时会话适配层的共享件：把五家被测系统的协议包成同一套接口。

被 `perception_bench`（自由会话 + 工具）与 `scene_response_bench`（自由回复）同时使用。
C14 规定 workflow 之间不得互相 import，所以这套适配层放在 `_shared/`。

- `session_factory.py`：**按 SUT 建会话只此一份**（五条分支 + 指令通道真值表）；
- `stream.py`：逐拍驱动循环（`run_stream` / `Beat` / `StreamState` / `write_beats`），
  与 SUT 无关，靠会话对象有没有某个方法分支；
- `omni_stream.py`：Qwen-Omni-Realtime 适配（强制口径有 commit + response.create；自主口径
  `server_vad`、两者都是空操作）；
- `doubao_stream.py`：豆包适配（有 commit、需回执、工具通道可 cancel）；
- `moss_stream.py`：MOSS Live 适配（**没有 commit**，`create_response` 只收 `call_ids`）；
- `gpt_realtime_stream.py`：Azure GPT Realtime 适配（GA 嵌套 schema，`manual` 口径要真 commit）；
- `gemini_stream.py`：Gemini Live 适配（**既没有 commit 也没有 response.create**，
  唯一的邀请是 `clientContent(turnComplete=true)`，且它会打断生成、进对话历史）。
"""

from agibot.workflows._shared.realtime_session.stream import (
    DEFAULT_BEAT_MS,
    DEFAULT_CHUNK_MS,
    DEFAULT_WAIT_S,
    SAMPLE_RATE,
    Beat,
    StreamState,
    run_stream,
    write_beats,
)

__all__ = ["DEFAULT_BEAT_MS", "DEFAULT_CHUNK_MS", "DEFAULT_WAIT_S", "SAMPLE_RATE", "Beat",
           "StreamState", "run_stream", "write_beats"]
