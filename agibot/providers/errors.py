"""provider 层的通用错误类型。

**为什么另立一个类而不是复用 `AliyunAPIError`**：那个名字说的是「阿里云接口返回了错误」，
而 `gpt_oss` 服务与它没有关系。两者在调用方眼里是同一件事——「这次模型调用
失败了，带回了状态码与原始响应」——所以 `probe_model_access` 之类的通用逻辑要能同时接住
它们；但把 `gpt_oss` 的错误冒充成阿里云错误，会让日志与告警指向一个根本没被调用的服务。

`status_code` / `response_body` 与 `AliyunAPIError` 同名同义：探针与重试判定都按这两个
字段分流，换一层包装就等于让它们各自再写一遍。
"""


class ProviderError(Exception):
    """通用模型服务返回的错误（或传输层失败）。

    传输层失败（连不上、超时）的 `status_code` 为 `None`——那不是服务端的回答，不该伪造成
    某个 HTTP 状态码。
    """

    def __init__(self, message, status_code=None, response_body=None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
