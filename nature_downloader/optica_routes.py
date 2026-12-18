import json
import logging
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .resolver import DOI_HOSTS, TaskError, optica_abstract_url, optica_article_id

log = logging.getLogger(__name__)


def input_doi(url: str) -> str | None:
    parts = urlsplit(url)
    value = unquote(parts.path).strip("/").casefold()
    return value if parts.netloc.casefold() in DOI_HOSTS and value.startswith("10.1364/") else None


def public_url(url: str) -> str | None:
    return optica_abstract_url(url) if optica_article_id(url) is not None else None


class OpticaRoutes:
    def __init__(self, path: Path):
        self.path = path
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            self.routes = value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            self.routes = {}

    def destination(self, source: str) -> str:
        doi = input_doi(source)
        identifier = optica_article_id(source)
        item = self.routes.get("doi:"+doi if doi else "uri:"+str(identifier))
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            return source
        try:
            target = public_url(item["url"])
            if target is None:
                return source
            if doi:
                return target if item.get("doi") == doi else source
            return target if optica_article_id(target) == identifier else source
        except (ValueError, TaskError):
            return source

    def remember(self, source: str, destination: str, *, doi: str | None = None) -> None:
        target = public_url(destination)
        if target is None:
            return
        expected = input_doi(source)
        source_id = optica_article_id(source)
        target_id = optica_article_id(target)
        if (expected and expected != doi) or (source_id and source_id != target_id):
            return
        entry = dict(url=target, doi=doi, verified_page_doi=doi is not None)
        self.routes["uri:"+target_id] = entry
        if doi:
            self.routes["doi:"+doi] = entry
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            pending = self.path.with_suffix(".json.part")
            pending.write_text(json.dumps(self.routes,ensure_ascii=False,indent=2),encoding="utf-8")
            pending.replace(self.path)
        except OSError:
            log.warning("路由缓存｜无法保存 Optica 正式地址缓存，已下载文件不受影响。")
