from contextlib import contextmanager
from time import perf_counter


@contextmanager
def measure(metrics: dict | None, name: str):
    started = perf_counter()
    try:
        yield
    finally:
        if metrics is not None:
            metrics[name] = round(metrics.get(name, 0) + perf_counter() - started, 6)
