# Third-Party Notices

This repository does **not** vendor any third-party source code. The components below are installed
separately (via `pip install -r requirements.txt` or the system package manager) and remain under
their own licenses.

## Python dependencies (`requirements.txt`, `requirements-dev.txt`)

| Component | Pinned version | License | Upstream | Used for |
| --- | --- | --- | --- | --- |
| requests | 2.32.5 | Apache-2.0 | https://github.com/psf/requests | HTTP clients (DashScope, gpt-oss) |
| urllib3 | < 2.0 (1.26.x) | MIT | https://github.com/urllib3/urllib3 | Transport for requests |
| websockets | 12.0 | BSD-3-Clause | https://github.com/python-websockets/websockets | Realtime sessions of all five services |
| opencv-python-headless | 4.14.0.94 | Apache-2.0 (bundled components: see the package's `LICENSE-3RD-PARTY.txt`) | https://github.com/opencv/opencv-python | Frame extraction, face-box reference |
| pytest (dev only) | 8.3.5 | MIT | https://github.com/pytest-dev/pytest | Test runner |

Transitive dependencies (e.g. `numpy` via OpenCV, `charset-normalizer`, `idna`, `certifi` via
requests) are installed by pip and carry their own licenses.

## External tools (not distributed)

| Tool | License | Notes |
| --- | --- | --- |
| FFmpeg / ffprobe | LGPL-2.1+ or GPL-2.0+, depending on the build | Invoked as a separate process (`agibot/core/media/ffmpeg.py`); not linked or redistributed. |

## External services (not distributed)

The harness connects at run time to the following services. Their APIs, models and documentation
are not part of this repository; use is governed by each provider's terms of service.

| Service | Adapter |
| --- | --- |
| Alibaba Cloud Model Studio — Qwen Omni Realtime | `agibot/providers/omni`, `agibot/providers/dashscope` |
| Doubao Seed Realtime | `agibot/providers/doubao` |
| Gemini Live (Gemini Developer API) | `agibot/providers/gemini` |
| Azure OpenAI — GPT Realtime | `agibot/providers/gpt_realtime` |
| MOSS Live | `agibot/providers/moss` |
| gpt-oss-120b (self-hosted, OpenAI-compatible) | `agibot/providers/gpt_oss` |
