from playwright.sync_api import Error, TimeoutError

from .resolver import TaskError

PDF_TIMEOUTS = (15000, 30000, 60000)


class ReaderTimeout(TaskError):
    """No PDF appeared in the reader. Reopen the article once at batch end."""
    code = "pdf_response_timeout"
    retryable = True


class GatewayError(TaskError):
    code = "gateway_error"
    retryable = True

    def __init__(self, status):
        self.http_status = status
        super().__init__(f"打开论文网页失败，服务器返回 HTTP {status}。")


class ExpiredPDFLink(TaskError):
    code = "pdf_link_expired"
    retryable = True
    reason = "expired_pdf_link"

    def __init__(self):
        super().__init__("Optica 签名 PDF 链接已过期，需要从原论文页重新取得链接。")


class PDFNetworkError(TaskError):
    def __init__(self, code: str, retryable: bool, reason: str):
        self.code, self.retryable, self.reason = code, retryable, reason
        super().__init__({
            "network_timeout": "当前浏览器会话的 PDF 请求超时。",
            "network_connection_error": "当前浏览器会话的 PDF 连接中断或暂时不可用。",
            "network_error": "当前浏览器会话的 PDF 请求失败。",
        }[code])


def network_error(exc: Error) -> PDFNetworkError:
    message = str(exc).lower()
    if isinstance(exc, TimeoutError) or "etimedout" in message or "err_timed_out" in message:
        return PDFNetworkError("network_timeout", True, "timeout")
    for marker in (
        "econnreset", "econnrefused", "eai_again", "socket hang up", "err_connection_reset",
        "err_connection_closed", "err_connection_timed_out", "err_network_changed",
        "err_empty_response", "err_http2_protocol_error", "temporary failure in name resolution",
    ):
        if marker in message:
            return PDFNetworkError("network_connection_error", True, marker)
    return PDFNetworkError("network_error", False, "unclassified")
