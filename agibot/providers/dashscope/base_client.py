import time

import requests

from agibot.providers.dashscope.exceptions import AliyunAPIError

DEFAULT_TIMEOUT = 60
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 1

# 限流要重试，别的错误状态码不要。5xx 也许该重试，但那要先知道这个接口是不是幂等——
# 一条已经开始生成的请求重发一遍是**再花一次钱**，所以这里只放明确「等一下再来」的那一种
DEFAULT_RETRY_STATUSES = (429,)

# 流式下限流是**以 200 + 一条 data 事件**的形式来的（见 `openai_compatible._iter_sse`），
# HTTP 状态码那一层看不见它，只能按错误码认。实测遇到过的：`limit_burst_rate`（发得太密）
RATE_LIMIT_CODES = frozenset(
    {
        "limit_burst_rate",
        "limit_requests",
        "rate_limit_exceeded",
        "throttling",
        "throttling.ratequota",
        "throttling.userlimit",
    }
)

# `Retry-After` 是服务端说的「等这么久」，比我们的指数退避准。但它也可能给一个荒唐的大数，
# 那样整批就卡死在一条请求上，所以夹一个上限
MAX_RETRY_AFTER_SECONDS = 60


def rate_limit_code(error):
    """这个 `AliyunAPIError` 是限流吗？是的话是**哪一种**限流码；不是则 None。

    两种形状都要认：非流式是 HTTP 429（返回 `"http_429"`），流式是 200 + 一条带
    `limit_burst_rate` 的 data 事件（返回那个错误码本身）。

    **返回码而不是布尔**，是因为流式那一侧的观测账本要按码分开数（任务 #77）：
    `limit_burst_rate`（发得太密，慢下来就好）与 `limit_requests`（配额用完了，慢下来也没用）
    对人的含义完全不同，混成一句「撞了 N 次限流」等于把两种处置合并成一种。
    `is_rate_limit_error` 就是它的布尔壳，判定逻辑只此一份。

    **按长度倒序匹配**：`throttling` 是 `throttling.ratequota` 的前缀，正序会把后者认成前者，
    于是明细里永远看不到那个更具体的码。
    """
    if getattr(error, "status_code", None) in DEFAULT_RETRY_STATUSES:
        return "http_429"
    body = str(getattr(error, "response_body", "") or "")
    text = "{} {}".format(error, body).lower()
    for code in sorted(RATE_LIMIT_CODES, key=len, reverse=True):
        if code in text:
            return code
    return None


def is_rate_limit_error(error):
    """这个 `AliyunAPIError` 是限流吗？

    调用方（比如智能体的外层重试）要靠这个区分「等一下再来」和「这条请求本身有问题」。
    """
    return rate_limit_code(error) is not None


class BaseAliyunClient:
    """封装阿里云百炼模型服务的通用 HTTP 调用逻辑，供具体协议客户端复用。"""

    def __init__(
        self,
        base_url,
        api_key,
        timeout=DEFAULT_TIMEOUT,
        session=None,
        max_retries=DEFAULT_MAX_RETRIES,
        retry_backoff_seconds=DEFAULT_RETRY_BACKOFF_SECONDS,
        sleep_fn=time.sleep,
        retry_statuses=DEFAULT_RETRY_STATUSES,
        rate_limiter=None,
        retry_ledger=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = session or requests.Session()
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self._sleep = sleep_fn
        # 可配而不是硬写：给 `()` 就退回「只重试传输层异常」的老行为
        self.retry_statuses = tuple(retry_statuses or ())
        # **主动**限流（`common.ModelRateLimiter`，任务 #68）。上面的 429 重试是**被动**的：
        # 撞了限流才退避，而撞上那一下已经付出了代价——50 场那批就在转写侧撞了一次 429，
        # 重试用尽后那条 cue 被记成 skip，一条 cue 永久没核到（不是「慢了一点」）。
        #
        # 只按 duck typing 认一个 `.acquire(model)`，**不 import `common`**：`common/
        # model_registry.py` 已经 `from aliyun_model.exceptions import ...`，反向再引一次就是
        # 包初始化期的循环导入，而那种错的现场是一条与限流毫无关系的 ImportError。
        self.rate_limiter = rate_limiter
        # **被动**那一侧的观测（`common.RetryLedger`，任务 #75/#77）。同样只按 duck typing 认两个
        # 方法——`.note(model, statuses, exhausted)` 与 `.note_stream_rate_limit(model, code,
        # retried)`，**不 import `common`**，理由同上：`common/` 已经反向依赖 `aliyun_model`。
        #
        # 为什么必须记：重试用尽的 429 会以异常传出去、留下 `verdict=skip`，而**重试一次就成功
        # 的 429 在任何产物里都不留痕**——`render_log.json` 只记 model/voice/instructions。
        # 于是「这批没撞过限流」在这之前只能靠推断，而不变量 I3 不许把推断写成观测。
        # 计数**不落盘**（不变量 I4：撞几次受网络与他人用量影响，同 seed 两次跑批不会相同），
        # 只进 `RetryLedger.report()` 打给人看。
        self.retry_ledger = retry_ledger

    def _headers(self, extra_headers=None):
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _request(self, method, path, json=None, params=None, headers=None, stream=False):
        url = f"{self.base_url}/{path.lstrip('/')}"
        response = self._send_with_retry(method, url, json, params, headers, stream)

        if stream:
            if not response.ok:
                raise AliyunAPIError(
                    f"阿里云模型服务返回错误状态码 {response.status_code}",
                    status_code=response.status_code,
                    response_body=response.text,
                )
            return response

        if not response.ok:
            raise AliyunAPIError(
                f"阿里云模型服务返回错误状态码 {response.status_code}",
                status_code=response.status_code,
                response_body=response.text,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise AliyunAPIError(f"无法解析阿里云模型服务响应: {exc}") from exc

    def _send_with_retry(self, method, url, json, params, headers, stream):
        """发请求，传输层异常与限流状态码都退避重试。

        **限流必须重试**：服务端返回 429 时给的话就是「请把请求摊匀一点」，不重试等于把一条
        本来会成功的调用当成失败。实测两次现形——WP-W 的批量测量里 143 条真实调用有 26 条
        429，以及全量 `pytest` 自己被限流红了一条。

        只重试 `retry_statuses` 里的状态码，不碰 5xx：那要先知道接口幂等不幂等，而一条已经
        开始生成的请求重发一遍是再花一次钱。

        **令牌在每一次 attempt 前面取，重试那几次也算**（任务 #68）：重试是真发出去的请求，
        照样占配额；而且刚撞过 429 正是最该慢下来的时刻，那时候免掉限流等于往火上浇油。

        **每一次尝试的状态码都记进 `retry_ledger`**（任务 #75）：这里是全项目唯一的重试判定处，
        钩在这里 TTS / 转写 / 写手 / 裁决四条链一次覆盖完。这一层只看得见**非流式**的限流
        ——流式限流是 200 + 一条 `limit_burst_rate` 数据事件（见 `RATE_LIMIT_CODES`），在这里
        长得和成功一模一样，由 `_note_stream_rate_limit` 在流式那一层单独记（任务 #77）。
        """
        attempt = 0
        statuses = []
        # 取键与「要不要过桶」在循环外算一次：重试的每一次尝试都是同一条请求，两个判断不该
        # 因为重试而漂（任务 #90）
        model = self._request_model(json, params)
        gated = self._quota_applies(params)
        while True:
            self._acquire_quota(model, gated)
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    json=json,
                    params=params,
                    headers=self._headers(headers),
                    timeout=self.timeout,
                    stream=stream,
                )
            except requests.RequestException as exc:
                statuses.append(None)
                attempt += 1
                if attempt > self.max_retries:
                    self._note_request(model, statuses, exhausted=True, gated=gated)
                    raise AliyunAPIError(f"请求阿里云模型服务失败: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue

            statuses.append(response.status_code)
            if response.status_code not in self.retry_statuses:
                self._note_request(model, statuses, exhausted=False, gated=gated)
                return response
            attempt += 1
            if attempt > self.max_retries:
                # 重试用尽仍被限流：照常抛出去，`status_code` 留着，调用方能认出这是限流
                # 而不是「这条请求有问题」（三条核验与裁决据此把它算 skip 而不是 fail）
                self._note_request(model, statuses, exhausted=True, gated=gated)
                return response
            # 流式请求即使被限流也占着一条连接，不放掉会把连接池耗光
            response.close()
            self._sleep(self._retry_after(response) or self._backoff(attempt))

    def _note_request(self, model, statuses, exhausted, gated=True):
        """把这一次请求的尝试序列交给观测账本。没装账本时什么都不做。"""
        if self.retry_ledger is None:
            return
        self.retry_ledger.note(model, statuses, exhausted=exhausted, gated=gated)

    def _note_stream_rate_limit(self, payload, error, retried):
        """流式限流也记一笔（任务 #77）。没装账本时什么都不做。

        **为什么非得单独有这一个入口**：流式限流的 HTTP 状态是 **200**，所以
        `_send_with_retry` 那一层如实记下的就是一次成功请求；重试由
        `openai_compatible._stream_with_retry` **重发整条 POST** 来做，于是账本里落成的是
        「4 次请求全部 200、0 次重试」——一批被限流限了三次的流量看起来完美干净。这比没有观测
        更糟：它是一句**看起来是观测值的推断**（不变量 I3）。

        本项目**所有**智能体都走流式（`common/agent/runtime.py` 的 `AgentSpec.stream` 默认
        True），也就是写手 / 裁决 / 设计 / persona 四条付费链全在这个盲区里。

        `retried=False` 表示这一次没能重试（已经吐过 chunk，或退避次数用尽）——那意味着调用方
        真的拿到了一个错误，与「退避一下就过去了」在含义上不是一件事，所以分开记。

        计数**不进任何产物**，理由同 `_note_request`（I4）。
        """
        if self.retry_ledger is None:
            return
        self.retry_ledger.note_stream_rate_limit(
            # 流式只有 POST 一条路，`model` 必在 body 里；仍走同一个取键口径，免得日后多一条
            # 协议时这里成为唯一一处旧口径
            self._request_model(payload, None), rate_limit_code(error), retried=retried
        )

    def _acquire_quota(self, model, gated=True):
        """按这条请求的模型取一次令牌。没装限速器、不带模型名、或这条请求不过桶时直接放行。

        配额是 (工作空间, 模型) 这一对的属性，所以键取模型名而不是 URL。`GET /models` 之类
        不带模型名的请求拿到 None——那种请求不消耗模型配额，不该被任何一个桶挡着。

        `gated=False` 是**另一回事**，见 `_quota_applies`：那种请求带着模型名（所以观测侧记得
        清清楚楚），只是我们还不知道它算不算消耗该模型的配额，于是暂不取令牌。两者过去混成
        同一个「取不到键」路径，导致「不带模型名」这个桶里装着一半明明带模型名的请求（#90）。
        """
        if self.rate_limiter is None or not gated:
            return 0.0
        return self.rate_limiter.acquire(model)

    @staticmethod
    def _request_model(payload, params=None):
        """这条请求打的是哪个模型：先看 JSON body，再看 query 参数。没有就 None。

        **限速与重试观测共用同一个取键口径**。只看 body 不够：本地音频协议第一步
        `GET /uploads?action=getPolicy&model=...` 把模型名放在 `params` 里，只看 body 的话
        这类请求既进不了自己模型那一行、也过不了限速桶。
        """
        if isinstance(payload, dict) and payload.get("model"):
            return payload["model"]
        if isinstance(params, dict) and params.get("model"):
            return params["model"]
        return None

    @staticmethod
    def _quota_applies(params):
        """这条请求要不要过限速桶。资源管理类的 action 请求**暂不过桶**（#90 的第 ② 半）。

        `GET /uploads?action=getPolicy` 是取一张 OSS 上传凭证，不做推理。它是否消耗该模型的
        配额我们**不知道**——它按 1:1 随付费流量增长、自己带模型名，说它不消耗只是猜测。所以
        这里保持现状（不取令牌），但把理由从「取不到键所以漏过去了」变成一个写下来的决定：
        把取证请求也纳入桶会让音频理解侧的有效 QPM 直接腰斩，这个取舍需要用户定夺（④ 队列）。

        判据取 `params` 里有没有 `action` 而不是「是不是 GET」：音色克隆那组也是 action 请求，
        但它把 `action` 放在 POST body 的 `input` 里、`model` 在 body 顶层，仍按原样过桶。
        """
        return not (isinstance(params, dict) and params.get("action"))

    def _backoff(self, attempt):
        return self.retry_backoff_seconds * (2 ** (attempt - 1))

    @staticmethod
    def _retry_after(response):
        """服务端说的「等这么久」比我们的退避准。夹上限：它给个荒唐的大数会把整批卡死。"""
        raw = (response.headers or {}).get("Retry-After")
        if not raw:
            return None
        try:
            seconds = float(str(raw).strip())
        except (TypeError, ValueError):
            # `Retry-After` 也允许是 HTTP 日期。解析日期要引依赖，这里退回指数退避
            return None
        if seconds <= 0:
            return None
        return min(seconds, MAX_RETRY_AFTER_SECONDS)

    def post(self, path, json=None, params=None, headers=None, stream=False):
        return self._request("POST", path, json=json, params=params, headers=headers, stream=stream)

    def get(self, path, params=None, headers=None):
        return self._request("GET", path, params=params, headers=headers)
