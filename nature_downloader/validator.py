from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .resolver import TaskError


def validate_pdf(data: bytes) -> int:
    if not data.startswith(b"%PDF-"):
        raise TaskError("下载响应不是 PDF，可能是登录页或订阅预览。")
    try:
        reader = PdfReader(BytesIO(data), strict=True)
        pages = len(reader.pages)
        if pages < 1:
            raise ValueError
        for page in reader.pages:
            _ = page.mediabox
    except (PyPdfError, ValueError, TypeError, KeyError, IndexError, OSError, RecursionError):
        raise TaskError("下载响应的 PDF 无法打开或文件已损坏。") from None
    return pages
