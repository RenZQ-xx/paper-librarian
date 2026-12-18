"""Keep Qt and the publisher browser in separate processes."""
import csv
from importlib.util import find_spec
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys

from .paths import ROOT


def open_panel():
    if not find_spec("PySide6"):
        logging.error("桌面权限中心需要 PySide6-Essentials，请安装 requirements.txt 中的依赖。")
        return False
    exe = Path(sys.executable)
    if os.name == "nt":
        exe = exe.with_name("pythonw.exe")
    try:
        subprocess.Popen([str(exe), "-X", "utf8", "-m", "nature_downloader.permission_app"],
                         cwd=ROOT, stdin=subprocess.DEVNULL)
    except OSError:
        logging.exception("无法启动桌面权限中心")
        return False
    return True


def start_job(root, source=None, *, lookup=False, lookup_titles=True, finish=False, workers=14, quantum_arxiv=False, tail_parallel=True, ieee_tail_pages=14, aps_pages=14):
    """Import in a child process, or execute exactly the previously reviewed plan."""
    exe = Path(sys.executable)
    if os.name == "nt":
        exe = exe.with_name("python.exe")
    args = [str(exe), "-X", "utf8", "download_paper.py", "--multi",
            "--output-dir", str(root), "--no-open-auth-list",
            "--input-file", str(source or root / "task-plan.json")]
    if source is not None:
        args.append("--plan-only")
        if lookup:
            args.append("--lookup-index")
        args.append("--lookup-titles" if lookup_titles else "--no-lookup-titles")
    else:
        args.extend(["--resume", "--wait-for-auth", "--auth-workers", "14"])
        if quantum_arxiv:
            args.append("--quantum-arxiv")
        if finish:
            args.append("--finish-auth")
        else:
            args.extend(["--download-workers", str(workers)])
            if not tail_parallel:
                args.append("--no-tail-parallel")
            else:
                if ieee_tail_pages != 14:
                    args.extend(["--ieee-tail-pages", str(ieee_tail_pages)])
                if aps_pages != 14:
                    args.extend(["--aps-pages", str(aps_pages)])
    with (root / "task.log").open("ab") as log:
        return subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def start_check(center, samples, mode, workers=14, sso_workers=1):
    """Run the standard preflight in its own process, even if the window closes."""
    if mode not in {"check", "smart", "reauth"}:
        raise ValueError(mode)
    dest = center.home / "checks" / secrets.token_hex(10)
    dest.mkdir(parents=True)
    manifest = dest / "entry.csv"
    with manifest.open("w", newline="", encoding="utf8") as f:
        writer = csv.writer(f)
        writer.writerow(["url", "journal"])
        writer.writerows((sample["url"], sample["journal"]) for sample in samples)
    exe = Path(sys.executable)
    if os.name == "nt":
        exe = exe.with_name("python.exe")
    args = [str(exe), "-X", "utf8", "download_paper.py", "--multi", "--input-file", str(manifest),
            "--output-dir", str(dest), "--preflight-only", "--no-open-auth-list",
            "--auth-workers", str(workers)]
    if mode == "check":
        args.append("--refresh-auth")
    else:
        args.append("--wait-for-auth")
    if mode == "reauth":
        args.extend(["--reauthenticate", "--sso-workers", str(min(workers, sso_workers))])
    with (dest / "check.log").open("wb") as log:
        return subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
