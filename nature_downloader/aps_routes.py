"""Cache only validated public APS article addresses, never authentication URLs."""
import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .resolver import TaskError, browser_publisher, identify_article

log = logging.getLogger(__name__)


def article_id(url: str) -> str | None:
    if browser_publisher(url) != "APS":
        return None
    try:
        return identify_article(url).id
    except TaskError:
        match = re.search(r"/10\.1103/([a-z0-9][a-z0-9.-]*)/?$", urlsplit(url).path, re.I)
        return f"aps-{match[1].lower()}" if match else None


class APSRoutes:
    def __init__(self, path: Path):
        self.path = path
        try:
            routes = json.loads(path.read_text(encoding="utf-8"))
            self.routes = routes if isinstance(routes, dict) else {}
        except (OSError, ValueError):
            self.routes = {}

    @staticmethod
    def verified_destination(source: str, destination: str) -> str | None:
        if not isinstance(destination, str):
            return None
        try:
            parts = urlsplit(destination)
            if parts.scheme != "https" or parts.netloc != "journals.aps.org":
                return None
            clean = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            article = identify_article(clean)
            if article.publisher == "APS" and article.id == article_id(source):
                return clean
        except (TaskError, ValueError):
            pass
        return None

    def destination(self, source: str) -> str:
        cached = self.routes.get(article_id(source))
        return self.verified_destination(source, cached) or source

    def remember(self, source: str, destination: str) -> None:
        clean = self.verified_destination(source, destination)
        if clean is None:
            return
        self.routes[article_id(source)] = clean
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            pending = self.path.with_suffix(".json.part")
            pending.write_text(json.dumps(self.routes, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.replace(self.path)
        except OSError:
            log.warning("路由缓存｜无法写入正式地址缓存，已下载文件不受影响。")
