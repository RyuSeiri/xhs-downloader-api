"""统一的业务异常定义，便于 API 层返回清晰的错误码和 HTTP 状态码。"""
from __future__ import annotations

from typing import Any, Dict, Optional


class XHSError(Exception):
    """所有小红书业务异常的基类。"""

    code: str = "XHS_ERROR"
    status_code: int = 502

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        status_code: Optional[int] = None,
        retry_after: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.retry_after = retry_after

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after:
            data["retry_after"] = self.retry_after
        return data


class InvalidLinkError(XHSError):
    """链接格式不正确或短链接解析失败。"""

    code = "INVALID_LINK"
    status_code = 400


class NoteNotFoundError(XHSError):
    """作品不存在、已删除或不可见。"""

    code = "NOTE_NOT_FOUND"
    status_code = 404


class TokenExpiredError(NoteNotFoundError):
    """分享链接中的 xsec_token 缺失、过期或与作品不匹配。"""

    code = "XSEC_TOKEN_INVALID"
    status_code = 404


class LoginRequiredError(XHSError):
    """没有可用 Cookie，或 Cookie 未登录 / 已失效。"""

    code = "LOGIN_REQUIRED"
    status_code = 502


class RiskControlError(XHSError):
    """触发平台风控（HTTP 429 / 461 等）。"""

    code = "RISK_CONTROL"
    status_code = 503


class UpstreamError(XHSError):
    """上游网络错误或 5xx。"""

    code = "UPSTREAM_ERROR"
    status_code = 502


class ParseError(XHSError):
    """页面内容无法解析出作品数据。"""

    code = "PARSE_ERROR"
    status_code = 502
