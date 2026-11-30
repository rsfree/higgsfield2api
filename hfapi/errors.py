"""方舟（Seedance）错误信封。客户端只按 error.code 分支，type 仅用于日志聚合。"""
from __future__ import annotations

from typing import Any

# 方舟官方码（本项目只用到其中一小部分，其余按需补）
CODE_INVALID = "InvalidParameter"
CODE_MISSING = "MissingParameter"
CODE_UNSUPPORTED = "InvalidParameter.UnsupportedParameter"
CODE_TASK_TYPE = "InvalidParameter.TaskTypeConstraint"
CODE_AUTH = "AuthenticationError"
CODE_BILLING_OFF = "Forbidden.BillingDisabled"
CODE_RATE_LIMIT = "RateLimitExceeded.EndpointRPMExceeded"
CODE_INTERNAL = "InternalServiceError"
CODE_UNAVAILABLE = "NoAvailableService"
CODE_SENSITIVE = "OutputVideoSensitiveContentDetected"
CODE_ARTIFACT_MISSING = "ArtifactMissing"
# 免费额度耗尽不是调用方参数错，别塞进 InvalidParameter：客户端会去改 prompt，
# 而真正该做的是「换付费额度」或「等额度重置」。
CODE_QUOTA = "QuotaExhausted.FreeGenerationNotAvailable"
# 账号没有 Basic 及以上订阅：免费额度用完后，付费额度也打不开。
# 这是账号级门槛，跟请求参数、跟我们的代码都无关。
CODE_PLAN = "Forbidden.MinimumBasicPlanRequired"


class ApiError(Exception):
    """带 HTTP 状态与方舟码的异常。upstream 只做取证，不是稳定契约。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int,
        *,
        param: str | None = None,
        err_type: str | None = None,
        upstream: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.param = param or ""
        self.err_type = err_type or _type_of(http_status)
        self.upstream = upstream

    def to_body(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "type": self.err_type,
        }
        if self.param:
            err["param"] = self.param
        if self.upstream:
            err["upstream"] = self.upstream
        return {"error": err}


def _type_of(status: int) -> str:
    return {
        400: "BadRequest",
        401: "Unauthorized",
        403: "Forbidden",
        404: "NotFound",
        409: "Conflict",
        429: "TooManyRequests",
        500: "InternalServerError",
        501: "NotImplemented",
        502: "BadGateway",
        503: "ServiceUnavailable",
        504: "GatewayTimeout",
    }.get(status, "InternalServerError")


def is_upstream_401(exc: "ApiError") -> bool:
    """上游明确说「这个 cookie 失效」，而不是网关自己连不上上游。

    两者都会抛 CODE_AUTH：前者是我们该换号，后者换号没用（全都不通），
    混为一谈会让一次网络抖动把所有号一起判死。
    """
    return exc.code == CODE_AUTH and int((exc.upstream or {}).get("http") or 0) == 401


def is_free_quota_exhausted(exc: "ApiError") -> bool:
    """上游说「这个号的 magi_2 免费次数用完了」。

    与 429 限流区分：限流换个号还有机会，免费额度耗尽只对当前 (号, 型号) 成立，
    换号可能还有额度，但更常见的是同一个号降级到付费额度继续用。
    判据看 upstream.body 的 error_type —— 上游把这件事放在 detail 里，HTTP 都是 422。
    """
    body = str((exc.upstream or {}).get("body") or "")
    return "free_generation_not_available" in body or "No free generations left" in body
