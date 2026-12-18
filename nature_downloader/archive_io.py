"""Keep cookie-free archive I/O off the shared Playwright dispatcher."""
from concurrent.futures import ThreadPoolExecutor

from .parallel_auth import current_lane


def archive_request(page, fn, value):
    # Only immutable identifiers or document records may cross this boundary.
    if current_lane.get() is None and getattr(page.context, "_parallel_delivery", False) is not True:
        return fn(value)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="archive") as worker:
        result = worker.submit(fn, value)
        while not result.done():
            page.wait_for_timeout(50)
        return result.result()
