"""Shared batch admission limits, checked before resolution or browser startup."""
from urllib.parse import urlsplit, urlunsplit

from .resolver import TaskError, browser_publisher


MAX_NON_APS_BATCH_SIZE = 10


class BatchSizeExceeded(TaskError):
    code = 'batch_size_exceeded'

    def __init__(self, submitted_count: int):
        self.submitted_count = submitted_count
        self.max_batch_size = MAX_NON_APS_BATCH_SIZE
        super().__init__(
            f'除 APS 外，单批最多 {self.max_batch_size} 篇；'
            f'当前清单包含 {submitted_count} 个非空条目。请将清单缩减到上限以内。'
        )


def _is_aps_input(value: str) -> bool:
    # Match resolve_input's HTTP -> HTTPS normalization without DOI lookups.
    try:
        parts = urlsplit(value.strip())
        if parts.scheme not in {'http', 'https'}:
            return False
        normalized = urlunsplit(('https', parts.netloc, parts.path, parts.query, ''))
        return browser_publisher(normalized) == 'APS'
    except ValueError:
        return False


def check_batch_size(values: list[str], *, publisher: str | None = None) -> None:
    # Count submitted entries, including duplicates and previously saved files.
    if len(values) <= MAX_NON_APS_BATCH_SIZE or publisher == 'APS':
        return
    if publisher is None and all(_is_aps_input(value) for value in values):
        return
    raise BatchSizeExceeded(len(values))
