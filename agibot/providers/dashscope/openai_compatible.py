import json

from agibot.providers.dashscope.base_client import BaseAliyunClient, is_rate_limit_error
from agibot.providers.dashscope.exceptions import AliyunAPIError


class OpenAICompatibleClient(BaseAliyunClient):
    """通过 OpenAI 兼容协议调用阿里云百炼模型（compatible-mode/v1）。"""

    def __init__(self, config, timeout=None, session=None, rate_limiter=None, retry_ledger=None):
        kwargs = {"session": session, "rate_limiter": rate_limiter, "retry_ledger": retry_ledger}
        if timeout is not None:
            kwargs["timeout"] = timeout
        super().__init__(
            base_url=config.openai_compatible_base_url,
            api_key=config.api_key,
            **kwargs,
        )

    def chat_completions(self, model, messages, stream=False, **extra_params):
        """调用 /chat/completions 接口。

        非流式返回完整响应 dict；stream=True 时返回逐条 SSE data 内容的生成器。
        """
        payload = {"model": model, "messages": messages, "stream": stream}
        payload.update(extra_params)

        if not stream:
            return self.post("chat/completions", json=payload)

        return self._stream_with_retry(payload)

    def _stream_with_retry(self, payload):
        """流式调用。**限流在这一层重试，不在 `_send_with_retry` 里。**

        流式下限流是以 200 + 一条 data 事件回来的，HTTP 状态码那一层完全看不见，所以只能等
        `_iter_sse` 抛出来再重发整条请求。

        **只在还没吐出任何一条 chunk 时才重试**：已经吐过 chunk 就说明调用方手里有半份内容
        （合成任务那边是半段 PCM），重发一遍会把两次的内容拼在一起，得到一条听起来结巴的音频
        ——那比直接失败更糟，因为它是静默的。

        **每一次限流都记进观测账本**（任务 #77）：不记的话账本里落成的是「N 次请求全部 200、
        0 次重试」——因为重试在这一层是**重发整条 POST**，每一次重发在 `_send_with_retry`
        眼里都是一次全新的、成功的请求。一批被限了三次的流量于是看起来完美干净，那是一句
        长得像观测值的推断（I3）。本项目所有智能体默认走流式，四条付费链全在这个盲区里。
        """
        attempt = 0
        while True:
            response = self.post("chat/completions", json=payload, stream=True)
            yielded = False
            try:
                for event in self._iter_sse(response):
                    yielded = True
                    yield event
                return
            except AliyunAPIError as error:
                attempt += 1
                rate_limited = is_rate_limit_error(error)
                # 记账要在 `raise` 之前：抛出去这条痕迹就没人收了
                giving_up = yielded or attempt > self.max_retries or not rate_limited
                if rate_limited:
                    self._note_stream_rate_limit(payload, error, retried=not giving_up)
                if giving_up:
                    raise
                self._sleep(self._backoff(attempt))

    @staticmethod
    def _iter_sse(response):
        # `try/finally` 而不是让调用方自己管：调用方提前 `.close()` 这个生成器（比如现场反应
        # decide() 判定 SKIP 后不想等收尾 token）会在这里的 `yield event` 处抛入
        # `GeneratorExit`，没有这层 `finally` 就只能等 `response` 被 GC 时才可能释放底层连接
        # ——不确定、也不是本函数的职责该依赖的时机。正常耗尽（`break`/`StopIteration`）和异常
        # 路径（下面的 `AliyunAPIError`）也一并走这里关闭，`response.close()` 本身可重复调用。
        try:
            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                if not raw_line.startswith("data:"):
                    continue
                data = raw_line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                # 流式下服务端的错误是**以 200 + 一条 data 事件**的形式来的，`post()` 那层的
                # status_code 检查完全看不见它。不在这里拦，调用方拿到的就是「一条 chunk 都没有」
                # ——实测 2026-09-01 `limit_burst_rate`（发得太密）就是这样，合成任务据此写出一个
                # 44 字节的空 WAV 还打印「已生成」，剧本智能体那边则表现为凭空的空回复。
                if isinstance(event, dict) and event.get("error"):
                    error = event["error"]
                    raise AliyunAPIError(
                        "流式响应中返回错误: {}: {}".format(
                            error.get("code") or "unknown", error.get("message") or error
                        ),
                        response_body=data,
                    )
                yield event
        finally:
            response.close()

    def embeddings(self, model, input_text, **extra_params):
        payload = {"model": model, "input": input_text}
        payload.update(extra_params)
        return self.post("embeddings", json=payload)
