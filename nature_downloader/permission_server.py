"""Loopback-only control panel. No external content, account details or cookie API."""
import csv
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import webbrowser

from .permissions import Permissions, BATCH_PUBLISHERS, SHAREABLE, public_sample
from .paths import ROOT
from .ustc import SHARED_BROWSER
from .resolver import browser_publisher

HOST = "127.0.0.1"
PORT = 18743
BASE = f"http://{HOST}:{PORT}"
log = logging.getLogger(__name__)


def probe(center, sample, profile, interactive):
    from .multi import run_multi
    pub = sample["pub"]
    dest = center.home / "checks" / secrets.token_hex(10)
    dest.mkdir(parents=True)
    manifest = dest / "entry.csv"
    with manifest.open("w", newline="", encoding="utf8") as f:
        writer = csv.writer(f)
        writer.writerow(["url","journal"])
        writer.writerow([sample["url"],sample["journal"]])
    return run_multi(manifest, dest, 900 if interactive else None, platform_auth=True,
                     preflight_only=True, center=center, force=True,
                     individual=profile=="individual" and pub in SHARED_BROWSER, extend_sso=profile=="shared")


class Panel(ThreadingHTTPServer):
    def __init__(self, center, port=PORT):
        self.center = center
        self.key = secrets.token_hex(24)
        self.busy = threading.Lock()
        self.notice = ""
        super().__init__((HOST,port), Handler)
        self.origin = f"http://{HOST}:{self.server_port}"

    def start_check(self, body):
        pub, profile = body.get("pub"), body.get("profile")
        journal = body.get("journal")
        if (pub not in BATCH_PUBLISHERS or profile not in ("individual","shared")
                or profile=="shared" and pub not in SHAREABLE
                or journal is not None and not isinstance(journal,str)):
            return False
        sample = self.center.sample(pub, journal)
        if body.get("url"):
            url = body["url"].strip()
            if url.startswith("10."):
                url = "https://doi.org/" + url
            if len(url) > 500 or not public_sample(url) or browser_publisher(url) != pub:
                return False
            sample = dict(url=url, pub=pub, journal="")
        if not sample or self.center.snapshot()["task"] or not self.busy.acquire(False):
            return False
        self.notice = "正在打开 " + pub
        def worker():
            try:
                code = probe(self.center, sample, profile, body["action"] == "login")
                self.notice = pub + {0:" · 已完成确认", 2:" · 待认证或本次跳过"}.get(code," · 未完成确认")
            except Exception:
                self.notice = pub + " · 无法启动检查，请查看本地日志"
                log.exception("权限检查失败")
            finally:
                self.busy.release()
        threading.Thread(target=worker, daemon=False).start()
        return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, data, status=200):
        html = isinstance(data, str)
        raw = (data if html else json.dumps(data)).encode()
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json")+"; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                         "script-src 'nonce-"+self.server.key+"'; style-src 'unsafe-inline'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionError, BrokenPipeError):
            pass

    def local(self):
        return self.headers.get("Host") == self.server.origin.split("//")[1]

    def do_GET(self):
        if not self.local():
            return self.send_data({},403)
        if self.path == "/":
            template = Path(__file__).with_name("permissions.html").read_text(encoding="utf8")
            return self.send_data(template.replace("PAGE_NONCE",self.server.key))
        if self.path == "/health":
            return self.send_data({"name":"paper-permissions-v1"})
        if self.path == "/state":
            return self.send_data(dict(self.server.center.snapshot(), notice=self.server.notice,
                                       busy=self.server.busy.locked()))
        self.send_data({},404)

    def do_POST(self):
        if (not self.local() or self.path != "/action" or self.headers.get("Origin") != self.server.origin
                or self.headers.get("X-Panel-Key") != self.server.key):
            return self.send_data({},403)
        try:
            length = int(self.headers.get("Content-Length","0"))
            if not 0 < length < 4096:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if data["action"] in ("skip","resume"):
                ok = self.server.center.command(data.get("token"), data["action"])
            elif data["action"] in ("login","check"):
                ok = self.server.start_check(data)
            else:
                ok = False
        except (KeyError, TypeError, ValueError, AttributeError):
            ok = False
        self.send_data(dict(ok=ok),200 if ok else 409)


def serve():
    center = Permissions()
    with Panel(center) as panel:
        center.seed_catalog(center.downloads)
        panel.serve_forever()


def running():
    conn = HTTPConnection(HOST,PORT,timeout=0.5)
    try:
        conn.request("GET","/health")
        return json.loads(conn.getresponse().read(128)).get("name") == "paper-permissions-v1"
    except (OSError, ValueError, AttributeError):
        return False
    finally:
        conn.close()


def open_panel(show=True):
    if not running():
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name=="nt" else 0
        subprocess.Popen([sys.executable,"-X","utf8","-m","nature_downloader.permission_server"],
                         cwd=ROOT, creationflags=flags, start_new_session=os.name!="nt",
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            time.sleep(.1)
            if running():
                break
        else:
            log.warning("权限中心未启动，请检查本机端口 %d。", PORT)
            return False
    log.info("期刊与平台权限中心｜%s",BASE)
    if show:
        webbrowser.open_new_tab(BASE)
    return True


if __name__ == "__main__":
    serve()
