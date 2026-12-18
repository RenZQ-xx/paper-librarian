"""Identity-checked public routes for the additional batch publishers."""
import json
import logging
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from .resolver import (
    ADDITIONAL_PROFILES, ROYAL, BELL_LABS_DOI, DOI_HOSTS, NAIST, PHYSICS_TODAY, UVA, WILEY_BOOK_PATH, TaskError, additional_page,
    browser_publisher, identify_article, iop_doi, springer_doi, wiley_doi, wiley_path,
)

log=logging.getLogger(__name__)
BATCH_PUBLISHERS={'APS','Optica Publishing Group','ScienceDirect','Springer Nature Link','Nature',
                  'IEEE Xplore','IOPscience','Oxford Academic','Quantum','Science','Wiley Online Library','AIP Publishing','PNAS',
                  'Quantum Information & Computation','中国光学期刊网','ACM Digital Library','arXiv'}
BATCH_PUBLISHERS.update(ADDITIONAL_PROFILES)
EXTENDED_PUBLISHERS=BATCH_PUBLISHERS-{'APS','Optica Publishing Group','ScienceDirect'}


def input_doi(url):
    parts=urlsplit(url)
    return unquote(parts.path).strip('/').casefold() if parts.netloc in DOI_HOSTS else None


def _ieee_doi(page, metadata):
    # IEEE back issues may print the DOI only in a labelled article header.
    # Ignore citation lists, unlabelled links and hidden copies. The complete
    # label, visible DOI, link target and any metadata must agree.
    candidates = {v for v in metadata if v.startswith('10.') and '/' in v}
    links = page.locator(
        'a[href^="https://doi.org/10.1002/bltj." i], a[href^="https://doi.org/10.1109/" i]'
    ).filter(visible=True)
    rows = links.evaluate_all("""anchors => anchors
        .filter(a => !a.closest('xpl-references, [id="references" i], [role="doc-bibliography"], [class~="references" i]'))
        .map(a => [a.href, a.parentElement.innerText])""")
    for href, label in rows:
        doi = input_doi(href)
        if doi and (BELL_LABS_DOI.fullmatch(doi) or doi.startswith('10.1109/')):
            if ''.join(label.casefold().split()) == 'doi:' + doi:
                candidates.add(doi)
    return candidates.pop() if len(candidates) == 1 else None


def article_doi(page,article):
    if article.publisher == "MDPI":
        from .mdpi import metadata
        return metadata(page)[0]
    if article.publisher == ROYAL:
        from .royal import page_doi
        return page_doi(page)
    if WILEY_BOOK_PATH.fullmatch(wiley_path(article.url) or ""):
        return wiley_doi(article.url)
    if article.publisher in ADDITIONAL_PROFILES and article.publisher not in {UVA, PHYSICS_TODAY, NAIST}:
        return additional_page(article.url)[1]
    selector = 'meta[name="citation_doi"],meta[name="DC.Identifier"],meta[name="dc.identifier"]'
    if article.publisher == "ACM Digital Library":
        selector = 'meta[name="citation_doi"],meta[name="publication_doi"]'
    values=page.locator(selector).evaluate_all(
        '(nodes)=>nodes.map(n=>n.content || "")')
    values = [v.strip().casefold().removeprefix('https://doi.org/').removeprefix('doi:').strip() for v in values]
    if article.publisher == "IEEE Xplore":
        return _ieee_doi(page, values)
    for value in values:
        # The journal's migrated page reports issue 2 in this DOI, but both the
        # registered legacy landing page and its canonical page show issue 3.
        if article.publisher == "中国光学期刊网" and article.id == "oj79741b11c1516193":
            if value == "10.3788/asqo20131902.0239":
                return "10.3788/asqo20131903.0239"
        if value.startswith('10.') and '/' in value:return value
    if article.publisher=='Springer Nature Link':return springer_doi(article.url)
    if article.publisher=='IOPscience':return iop_doi(article.url)
    if article.publisher=='Nature':return '10.1038/'+article.id.casefold()
    if article.publisher=='Quantum':return '10.22331/'+article.id.casefold()
    if article.publisher=='Science':return '10.1126/'+article.id.casefold()
    if article.publisher=='PNAS':return '10.1073/'+article.id.casefold()
    return None


class ArticleRoutes:
    @staticmethod
    def _key(source):
        parts=urlsplit(source)
        return urlunsplit((parts.scheme,parts.netloc,parts.path,'','')).casefold()

    def __init__(self,path:Path):
        self.path=path
        self.routes={}
        try:
            value=json.loads(path.read_text(encoding='utf-8'))
            if isinstance(value,dict):
                for source,entry in value.items():
                    if not isinstance(entry,dict):continue
                    clean=self._verified(source,entry.get('url'),entry.get('doi'))
                    if clean:self.routes[self._key(source)]={'url':clean,'doi':entry.get('doi')}
        except (OSError,ValueError):pass

    def _verified(self,source,target,doi):
        if not isinstance(target,str):return None
        try:
            parts=urlsplit(target);clean=urlunsplit((parts.scheme,parts.netloc,parts.path,'',''))
            article=identify_article(clean)
            if article.publisher not in EXTENDED_PUBLISHERS or browser_publisher(source)!=article.publisher:return None
            expected=input_doi(source)
            if expected:
                if expected!=doi:return None
            elif not article.matches(source):return None
            return clean
        except (TaskError,ValueError):return None

    def destination(self,source):
        entry=self.routes.get(self._key(source))
        if not isinstance(entry,dict):return source
        return self._verified(source,entry.get('url'),entry.get('doi')) or source

    def remember(self,source,destination,*,doi=None):
        clean=self._verified(source,destination,doi)
        if clean is None:return
        self.routes[self._key(source)]={'url':clean,'doi':doi}
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            pending=self.path.with_suffix('.json.part')
            pending.write_text(json.dumps(self.routes,ensure_ascii=False,indent=2),encoding='utf-8');pending.replace(self.path)
        except OSError:log.warning('路由缓存｜无法保存公开论文页，已下载文件不受影响。')
