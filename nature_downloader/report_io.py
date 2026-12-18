"""Publish JSON snapshots while other processes read progress on Windows."""
import json
import logging
from pathlib import Path
from time import sleep


def write_report(path: Path, report: dict) -> None:
    pending = path.with_suffix(".json.part")
    pending.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    # A reader can temporarily deny replacement. Never truncate the last snapshot
    # or repeat any browser operation when only the rename needs retrying.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            pending.replace(path)
            return
        except PermissionError:
            if delay is None:
                logging.getLogger(__name__).error("报告｜无法替换 %s，最新记录已保留在 %s。", path, pending)
                raise
            sleep(delay)
